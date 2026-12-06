"""Job-queue-driven pipeline stages: plan_sync -> discover -> fetch -> extract
-> normalize -> export.

Every stage is a plain function ``(store, settings, **kw) -> dict`` so that
``run_stage``/``run_all`` can drive them uniformly and a CLI command can call
one directly. Stages that depend on a sibling subsystem written by another
agent (``sources.*``, ``discovery.resolver``, ``ingest.extract``) import it
lazily, *inside the function body*, and degrade to a ``{'skipped': True, ...}``
result on ``ImportError`` rather than raising -- a subsystem that is not
finished yet must not take down stages that do not need it.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..models import Plan, PlanKey

STAGES: List[str] = ["plan_sync", "discover", "fetch", "extract", "normalize", "export"]


def _err(exc: Exception) -> str:
    return f"{type(exc).__name__}: {exc}"


def plan_from_row(row: Dict[str, Any]) -> Plan:
    """Reconstruct a :class:`Plan` from a ``plans`` table row."""
    attrs = {}
    if row.get("attrs"):
        try:
            attrs = json.loads(row["attrs"])
        except Exception:
            attrs = {}
    key = PlanKey(
        lob=row.get("lob") or "other",
        plan_year=row.get("plan_year"),
        contract_id=row.get("contract_id"),
        plan_id=row.get("plan_id"),
        segment_id=row.get("segment_id"),
        hios_plan_id=row.get("hios_plan_id"),
        state_code=row.get("state_code"),
        medicaid_program=row.get("medicaid_program"),
        mco_id=row.get("mco_id"),
        external_plan_id=row.get("external_plan_id"),
        payer_id=row.get("payer_id"),
    )
    return Plan(
        key=key,
        payer_id=row.get("payer_id") or "",
        payer_name=row.get("payer_name") or "",
        parent_org=row.get("parent_org"),
        plan_name=row.get("plan_name") or "",
        plan_type=row.get("plan_type"),
        snp_type=row.get("snp_type"),
        formulary_id=row.get("formulary_id"),
        formulary_version=row.get("formulary_version"),
        monthly_premium=row.get("monthly_premium"),
        deductible=row.get("deductible"),
        source=row.get("source") or "manual",
        source_detail=row.get("source_detail"),
        attrs=attrs,
    )


def _is_verified(verification_json: Optional[str]) -> bool:
    if not verification_json:
        return False
    try:
        return bool(json.loads(verification_json).get("verified"))
    except Exception:
        return False


# ---------------------------------------------------------------------------
# plan_sync
# ---------------------------------------------------------------------------
def stage_plan_sync(store, settings, contract_year: Optional[int] = None,
                     plan_year: Optional[int] = None, **kw) -> Dict[str, Any]:
    from ..http import Fetcher
    fetcher = Fetcher(settings)
    year = plan_year or contract_year or getattr(settings, "plan_year", None)
    out: Dict[str, Any] = {}

    try:
        from ..sources.cms_part_d import CmsPartDSource
    except ImportError as exc:
        out["cms_part_d"] = {"skipped": True, "reason": str(exc)}
    else:
        try:
            src = CmsPartDSource(store, fetcher, settings=settings)
            out["cms_part_d"] = src.sync(kind="monthly", contract_year=contract_year or year)
        except Exception as exc:
            out["cms_part_d"] = {"error": _err(exc)}

    try:
        from ..sources.cms_landscape import CmsLandscapeSource
    except ImportError as exc:
        out["cms_landscape"] = {"skipped": True, "reason": str(exc)}
    else:
        try:
            src = CmsLandscapeSource(store, fetcher, settings=settings)
            release = src.latest_release(contract_year=contract_year or year)
            if release is None:
                out["cms_landscape"] = {"skipped": True, "reason": "no release discoverable"}
            else:
                resp, path = fetcher.download(release.url, Path(settings.docs_dir) / "landscape")
                if path is None:
                    out["cms_landscape"] = {"error": resp.error or f"HTTP {resp.status}"}
                else:
                    out["cms_landscape"] = src.ingest(path, contract_year=contract_year or year)
        except Exception as exc:
            out["cms_landscape"] = {"error": _err(exc)}

    try:
        from ..sources.marketplace import MarketplaceSource
    except ImportError as exc:
        out["marketplace"] = {"skipped": True, "reason": str(exc)}
    else:
        try:
            src = MarketplaceSource(store, fetcher, settings=settings)
            aca_year = year or getattr(settings, "plan_year", None)
            url = src.puf_url("plan_attributes_puf", aca_year)
            resp = fetcher.get(url)
            if not resp.ok:
                out["marketplace"] = {"skipped": True,
                                      "reason": resp.error or f"HTTP {resp.status}"}
            else:
                out["marketplace"] = src.ingest_plan_attributes(resp.content, aca_year)
        except Exception as exc:
            out["marketplace"] = {"error": _err(exc)}

    try:
        from ..sources.medicaid import MedicaidSource
    except ImportError as exc:
        out["medicaid"] = {"skipped": True, "reason": str(exc)}
    else:
        try:
            src = MedicaidSource(store, fetcher, settings=settings)
            mcd_year = year or getattr(settings, "plan_year", None)
            built = src.build_plans(mcd_year)
            resolved = src.resolve_documents(mcd_year)
            out["medicaid"] = {"build": built, "resolve": resolved}
        except Exception as exc:
            out["medicaid"] = {"error": _err(exc)}

    return out


# ---------------------------------------------------------------------------
# discover
# ---------------------------------------------------------------------------
def stage_discover(store, settings, limit: Optional[int] = None, workers: int = 8,
                    plan_year: Optional[int] = None, **kw) -> Dict[str, Any]:
    sql = "SELECT * FROM plans"
    params: List[Any] = []
    if plan_year:
        sql += " WHERE plan_year = ?"
        params.append(plan_year)
    plans_rows = store.query(sql, params)

    pending_rows = []
    for row in plans_rows:
        links = store.query(
            "SELECT verification FROM plan_documents WHERE plan_uid = ?",
            (row["plan_uid"],))
        if not any(_is_verified(l.get("verification")) for l in links):
            pending_rows.append(row)
    if limit:
        pending_rows = pending_rows[:limit]

    if not pending_rows:
        return {"candidates": 0, "resolved": 0, "verified": 0}

    try:
        from ..discovery.resolver import FormularyResolver
    except ImportError as exc:
        return {"skipped": True, "reason": str(exc), "candidates": len(pending_rows)}

    from ..http import Fetcher
    fetcher = Fetcher(settings)
    plans = [plan_from_row(r) for r in pending_rows]
    resolver = FormularyResolver(store, fetcher, settings=settings)
    results = resolver.resolve_many(plans, workers=workers)
    verified_n = sum(1 for r in results if r.ok)
    return {"candidates": len(pending_rows), "resolved": len(results), "verified": verified_n}


# ---------------------------------------------------------------------------
# fetch
# ---------------------------------------------------------------------------
def stage_fetch(store, settings, limit: Optional[int] = None, **kw) -> Dict[str, Any]:
    rows = store.query("SELECT * FROM documents WHERE local_path IS NULL OR local_path = ''")
    if limit:
        rows = rows[:limit]
    if not rows:
        return {"candidates": 0, "fetched": 0}

    extractor_cls = None
    import_reason = None
    try:
        from ..ingest.extract import DocumentExtractor
        extractor_cls = DocumentExtractor
    except ImportError as exc:
        import_reason = str(exc)

    if extractor_cls is None:
        return {"skipped": True, "reason": import_reason or "no fetch/extract module importable",
                "candidates": len(rows)}

    from ..http import Fetcher
    fetcher = Fetcher(settings)
    extractor = extractor_cls(store, fetcher, settings=settings)

    fetched, errors = 0, []
    for row in rows:
        try:
            extractor.ingest_url(row["url"], payer_id=row.get("payer_id"),
                                 plan_year=row.get("plan_year"))
            fetched += 1
        except Exception as exc:
            errors.append(f"{row.get('doc_id')}: {_err(exc)}")
    return {"candidates": len(rows), "fetched": fetched, "errors": errors}


# ---------------------------------------------------------------------------
# extract
# ---------------------------------------------------------------------------
def stage_extract(store, settings, limit: Optional[int] = None, **kw) -> Dict[str, Any]:
    rows = store.query(
        "SELECT * FROM documents WHERE local_path IS NOT NULL AND local_path != '' "
        "AND (layout_fp IS NULL OR layout_fp = '')")
    if limit:
        rows = rows[:limit]
    if not rows:
        return {"candidates": 0, "extracted": 0}

    try:
        from ..ingest.extract import DocumentExtractor
    except ImportError as exc:
        return {"skipped": True, "reason": str(exc), "candidates": len(rows)}

    from ..http import Fetcher
    from ..models import FormularyDocument
    fetcher = Fetcher(settings)
    extractor = DocumentExtractor(store, fetcher, settings=settings)

    extracted, records_total, errors = 0, 0, []
    doc_fields = set(FormularyDocument.model_fields)
    for row in rows:
        try:
            payload = {k: v for k, v in row.items() if k in doc_fields}
            doc = FormularyDocument.model_validate(payload)
            result = extractor.extract(doc)
            extracted += 1
            records_total += len(result.records or [])
        except Exception as exc:
            errors.append(f"{row.get('doc_id')}: {_err(exc)}")
    return {"candidates": len(rows), "extracted": extracted, "records": records_total,
            "errors": errors}


# ---------------------------------------------------------------------------
# normalize
# ---------------------------------------------------------------------------
def stage_normalize(store, settings, limit: Optional[int] = None,
                     formulary_key: Optional[str] = None,
                     use_api: bool = False, **kw) -> Dict[str, Any]:
    from ..normalize.rxnorm import DrugNormalizer, RxNormIndex

    index = None
    rxnorm_dir = Path(getattr(settings, "rxnorm_dir", Path(settings.data_dir) / "rxnorm"))
    csv_path = rxnorm_dir / "rxnorm.csv"
    rrf_path = rxnorm_dir / "RXNCONSO.RRF"
    try:
        if csv_path.exists():
            index = RxNormIndex.from_csv(csv_path)
        elif rrf_path.exists():
            index = RxNormIndex.from_rrf(rrf_path)
    except Exception:
        index = None

    normalizer = DrugNormalizer(store, index=index, settings=settings)
    return normalizer.normalize_store(formulary_key=formulary_key, limit=limit, use_api=use_api)


# ---------------------------------------------------------------------------
# export
# ---------------------------------------------------------------------------
def stage_export(store, settings, plan_year: Optional[int] = None, **kw) -> Dict[str, Any]:
    from .export import export_drugs_csv, export_plans_csv

    export_dir = Path(settings.export_dir)
    export_dir.mkdir(parents=True, exist_ok=True)
    plans_path = export_dir / "plans.csv"
    drugs_path = export_dir / "drugs.csv"
    n_plans = export_plans_csv(store, plans_path, plan_year=plan_year)
    n_drugs = export_drugs_csv(store, drugs_path, plan_year=plan_year)
    return {"plans_csv": str(plans_path), "plan_rows": n_plans,
            "drugs_csv": str(drugs_path), "drug_rows": n_drugs}


# ---------------------------------------------------------------------------
# orchestration
# ---------------------------------------------------------------------------
_STAGE_FUNCS = {
    "plan_sync": stage_plan_sync,
    "discover": stage_discover,
    "fetch": stage_fetch,
    "extract": stage_extract,
    "normalize": stage_normalize,
    "export": stage_export,
}


def run_stage(name: str, store, settings, **kw) -> Dict[str, Any]:
    fn = _STAGE_FUNCS.get(name)
    if fn is None:
        raise ValueError(f"unknown stage {name!r}; expected one of {STAGES}")
    return fn(store, settings, **kw)


def run_all(store, settings, **kw) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for stage in STAGES:
        try:
            result = run_stage(stage, store, settings, **kw)
        except Exception as exc:
            result = {"error": _err(exc), "fatal": True}
        out[stage] = result
        if isinstance(result, dict) and result.get("fatal"):
            break
    return out
