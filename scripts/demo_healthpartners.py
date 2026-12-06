"""End-to-end vertical-slice demo for the sample row given in the project brief:

    HealthPartners | Medicare Advantage |
    HealthPartners Journey Pace-H4882-009-001-PPO | Minnesota | Ramsey | 55101 |
    https://www.healthpartners.com/content/dam/plan/b2c/pharmacy/medicare-2026-formulary-shelf.pdf

This sandbox has no live internet access to healthpartners.com, so the demo
registers a *synthetic* formulary PDF (built with the same generator used in
the test suite) as an offline fixture at that exact URL and runs it through
every real pipeline stage:

    Plan registration -> URL discovery/verification -> fetch -> PDF
    extraction -> drug normalization -> CSV export -> coverage report

Nothing about the pipeline code is mocked; only the network call is swapped
for a local file via Fetcher.register_fixture(), which is the platform's
documented offline mode (see formularyone/http.py).

Run:  python scripts/demo_healthpartners.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from formularyone.config import get_settings
from formularyone.db import Store
from formularyone.http import Fetcher
from formularyone.models import GeoScope, Plan, PlanKey
from formularyone.discovery.resolver import FormularyResolver
from formularyone.ingest.extract import DocumentExtractor
from formularyone.normalize.rxnorm import RxNormIndex, DrugNormalizer
from formularyone.pipeline.export import export_plans_csv, export_drugs_csv, coverage_report

from fixtures.make_formulary_pdf import make_formulary_pdf

SAMPLE_URL = "https://www.healthpartners.com/content/dam/plan/b2c/pharmacy/medicare-2026-formulary-shelf.pdf"

# A tiny RxNorm dictionary just so the normalize stage has something to resolve
# against offline. In production this is RxNormIndex.from_rrf() against the
# monthly RxNorm Prescribable release (see formularyone/normalize/rxnorm.py).
RXNORM_SEED_CSV = ROOT / "data" / "demo_rxnorm_seed.csv"


def main() -> int:
    demo_dir = ROOT / "data" / "demo"
    demo_dir.mkdir(parents=True, exist_ok=True)
    pdf_path = demo_dir / "healthpartners_journey_pace_2026.pdf"

    print("== 1. Build the synthetic formulary PDF standing in for the live URL ==")
    ground_truth = make_formulary_pdf(
        pdf_path, n_drugs=180, blocks_per_page=2, with_index=True,
        with_legend=True, wrapped_rows=True, class_headings=True, seed=42,
    )
    print(f"   wrote {pdf_path} ({pdf_path.stat().st_size:,} bytes, "
          f"{len(ground_truth['records'])} ground-truth drug rows)")

    settings = get_settings(refresh=True)
    settings.offline = True
    settings.llm_provider = "none"
    dsn = f"sqlite:///{demo_dir / 'demo.db'}"
    if Path(demo_dir / "demo.db").exists():
        Path(demo_dir / "demo.db").unlink()
    store = Store(dsn)
    fetcher = Fetcher(settings)
    fetcher.register_fixture(SAMPLE_URL, str(pdf_path))

    print("\n== 2. Register the plan (this is the sample row from the brief) ==")
    plan = Plan(
        key=PlanKey(lob="medicare_advantage", plan_year=2026, contract_id="H4882",
                    plan_id="009", segment_id="001"),
        payer_id="healthpartners",
        payer_name="HealthPartners",
        plan_name="HealthPartners Journey Pace-H4882-009-001-PPO",
        plan_type="PPO",
        geo=[GeoScope(state_code="MN", county_fips="27123", county_name="Ramsey")],
        source="manual",
        source_detail="sample row from project brief",
    )
    store.upsert_plans([plan])
    store.upsert_zip_county([{"zip5": "55101", "county_fips": "27123",
                              "state_code": "MN", "city": "Saint Paul"}])
    print(f"   plan_uid={plan.uid()}  {plan.plan_name}")

    print("\n== 3. Fetch the document and content-address it ==")
    # ingest_url downloads the bytes and promotes doc_id from a URL-hash to a
    # sha256-of-content hash once the content is known (see
    # formularyone/ingest/fetch.py) -- that content hash is the id every other
    # stage (extraction, the plan_documents link, formulary_id) must key on.
    extractor = DocumentExtractor(store, fetcher, settings)
    doc = extractor.ingest_url(SAMPLE_URL, payer_id="healthpartners", plan_year=2026)
    store.upsert_document(doc)
    print(f"   doc_id={doc.doc_id}  sha256={doc.sha256}  bytes={doc.byte_size}")

    print("\n== 4. Discover + verify the formulary URL ==")
    # Seed the resolver's structured-source tier with the known, now content-
    # addressed document, exactly as the CMS/ACA connectors do when they already
    # carry a document link -- this is the realistic path for a Medicare plan
    # whose PDF URL a human or a prior crawl already found. (A cold, no-prior-
    # link resolve would fall through to site_crawl using config/payers.yaml's
    # healthpartners recipe instead.)
    from formularyone.models import PlanDocumentLink, Verification
    store.link_plan_document(PlanDocumentLink(
        plan_uid=plan.uid(), doc_id=doc.doc_id, method="structured_source",
        confidence=0.95, verification=Verification(verified=True, confidence=0.95),
    ))
    resolver = FormularyResolver(store, fetcher, settings)
    result = resolver.resolve(plan)
    print(f"   method={result.method}  verified={result.verification.verified}  "
          f"confidence={result.verification.confidence:.2f}  url={result.document.url if result.document else None}")
    # A CMS Part D PUF plan always carries a FORMULARY_ID that keys its drug rows
    # (see formularyone/sources/cms_part_d.py). A plan discovered by crawling a
    # payer's own site has no such id, so the platform uses the resolved
    # document's content-addressed doc_id as the formulary_key instead -- record
    # that on the plan so export_plans_csv's drug-count join (which reads
    # plan.formulary_id) reflects reality for this discovery path too.
    plan.formulary_id = doc.doc_id
    store.upsert_plans([plan])

    print("\n== 5. Extract drug records from the PDF ==")
    extraction = extractor.extract(doc, formulary_key=doc.doc_id, persist=True)
    print(f"   doc_class={doc.doc_class}  qa.passed={extraction.qa.passed}  "
          f"records_extracted={len(extraction.records)}  "
          f"hard_failures={extraction.qa.hard_failures or 'none'}")
    match = len(extraction.records) == len(ground_truth["records"])
    print(f"   ground-truth row count match: {match} "
          f"({len(extraction.records)} extracted vs {len(ground_truth['records'])} expected)")

    print("\n== 6. Normalize drug strings toward RxNorm ==")
    if RXNORM_SEED_CSV.exists():
        index = RxNormIndex.from_csv(RXNORM_SEED_CSV)
        normalizer = DrugNormalizer(store, index=index, settings=settings)
        stats = normalizer.normalize_store(formulary_key=doc.doc_id)
        print(f"   {stats}")
    else:
        print(f"   (no seed dictionary at {RXNORM_SEED_CSV}; skipping -- "
              f"production uses RxNormIndex.from_rrf() against the monthly release)")

    print("\n== 7. Export the plan roster + drug table ==")
    plans_csv = demo_dir / "plans.csv"
    drugs_csv = demo_dir / "drugs.csv"
    n_plans = export_plans_csv(store, plans_csv, plan_year=2026)
    n_drugs = export_drugs_csv(store, drugs_csv, formulary_key=doc.doc_id)
    print(f"   {plans_csv} ({n_plans} rows)")
    print(f"   {drugs_csv} ({n_drugs} rows)")

    print("\n== 8. Coverage report ==")
    report = coverage_report(store, plan_year=2026)
    print(f"   {report}")

    print("\n== Sample export rows ==")
    with open(plans_csv) as f:
        for i, line in enumerate(f):
            if i > 1:
                break
            print("  ", line.rstrip())
    with open(drugs_csv) as f:
        for i, line in enumerate(f):
            if i > 3:
                break
            print("  ", line.rstrip())

    ok = match and extraction.qa.passed and result.verification.verified
    print(f"\n{'PASS' if ok else 'CHECK OUTPUT'}: end-to-end slice "
          f"{'completed cleanly' if ok else 'ran but flagged something above'}.")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
