#!/usr/bin/env python3
"""Run the staged real payer PDFs through the ingest pipeline and report.

These documents are 1-10 MB each and are *not* part of the repository -- the
test suite covers the same layout families with synthetic fixtures (see
``tests/fixtures/make_layout_variants.py``). This script exists so the
behaviour on the real files stays reproducible for anyone who has them: it
prints the row count, the inferred template's key fields and every QA check
per document, and exits cleanly when the files are absent.

Usage::

    python scripts/check_real_pdfs.py                    # default staged dir
    python scripts/check_real_pdfs.py --docs-dir DIR     # another store
    python scripts/check_real_pdfs.py AETNA CIGNA        # a subset
    python scripts/check_real_pdfs.py --pdf my.pdf       # an arbitrary file

Exit status is 0 when every document that was found passed QA (and 0 when
none were found), 1 otherwise, so it can be used as a smoke check.
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from formularyone.ingest.classify import classify_pdf            # noqa: E402
from formularyone.ingest.fingerprint import layout_fingerprint   # noqa: E402
from formularyone.ingest.layout import infer_template            # noqa: E402
from formularyone.ingest.parse_pdf import parse_pdf              # noqa: E402
from formularyone.ingest.qa import drop_empty_name_records, run_qa  # noqa: E402

DEFAULT_DOCS_DIR = Path(
    "/mnt/user-data/uploads/research/formulary_platform/data/documents")

#: label -> content-addressed sha256 filename under ``<docs-dir>/<first two>/``
STAGED: Dict[str, str] = {
    "AETNA":  "2bd8af0bf4bf0489e4a18a4ed2c5d1bbe454b1ae420c856ab79cc8e340058292",
    "CIGNA":  "077a8d3bd8820d00a2106cf0ebcd8cc475c866564a4f73c496ef57d052ec8103",
    "CDPHP":  "3efbe625a4c03b7891456918f4f6000aa729246877cf49956f3846f59d2c3e28",
    "HUMANA": "a9212a80503dbb7b3c0df66fee1319eb91692155e67859a7ce1773fffe33415f",
}


def _staged_path(docs_dir: Path, sha: str) -> Path:
    return docs_dir / sha[:2] / f"{sha}.pdf"


def check_one(label: str, path: Path) -> Tuple[bool, int]:
    """Parse one document and print rows + QA. Returns ``(qa_passed, rows)``."""
    print("=" * 78)
    print(f"{label}  {path}")
    started = time.time()
    cls = classify_pdf(str(path))
    template = infer_template(str(path), layout_fingerprint(str(path)))
    records = parse_pdf(str(path), template, doc_id=label, formulary_key=label)
    qa = run_qa(records, template, doc_meta={})
    kept = drop_empty_name_records(records)
    elapsed = time.time() - started

    print(f"  doc_class      : {cls['doc_class']} ({cls['page_count']} pages)")
    print(f"  layout_mode    : {template.layout_mode}  "
          f"block_detection={template.block_detection}  "
          f"blocks/page={template.n_blocks_per_page}")
    if template.layout_mode == "list":
        print(f"  column grid    : {template.list_column_starts}  "
              f"case_convention_declared={template.case_convention_declared}")
    else:
        print("  columns        : "
              + ", ".join(f"{c.name}[{c.x0_rel:.3f},{c.x1_rel:.3f}]"
                          for c in template.columns))
        print(f"  tier_domain    : {template.tier_domain}")
    print(f"  data pages     : {template.first_data_page}-{template.last_data_page}"
          f"  index={template.index_page_range}")
    print(f"  rows           : {len(records)} parsed, {len(kept)} after dropping "
          f"nameless rows   ({elapsed:.1f}s)")
    print(f"  QA             : passed={qa.passed}  hard={qa.hard_failures}  "
          f"soft={qa.soft_warnings}")
    for name, check in qa.checks.items():
        state = {True: "PASS", False: "FAIL", None: "skip"}[check.get("passed")]
        print(f"    [{state}] {name}: {check.get('detail')}")
    for rec in kept[:3]:
        print(f"    sample: {rec.drug_name_raw[:58]!r} | tier={rec.tier_raw} | "
              f"req={rec.requirements_raw!r} | class={rec.therapeutic_class!r}")
    return qa.passed, len(records)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("labels", nargs="*", help=f"subset of {sorted(STAGED)}")
    ap.add_argument("--docs-dir", type=Path, default=DEFAULT_DOCS_DIR,
                    help="content-addressed document store (default: the staged dir)")
    ap.add_argument("--pdf", type=Path, action="append", default=[],
                    help="an explicit PDF path to check as well (repeatable)")
    args = ap.parse_args(argv)

    targets: List[Tuple[str, Path]] = []
    labels = [label.upper() for label in args.labels] or sorted(STAGED)
    for label in labels:
        sha = STAGED.get(label)
        if sha is None:
            print(f"unknown document label {label!r}; known: {sorted(STAGED)}")
            return 2
        targets.append((label, _staged_path(args.docs_dir, sha)))
    targets += [(p.stem[:12], p) for p in args.pdf]

    present = [(label, path) for label, path in targets if path.is_file()]
    missing = [label for label, path in targets if not path.is_file()]
    if missing:
        print(f"skipping (not present under {args.docs_dir}): {', '.join(missing)}")
    if not present:
        print("no real PDFs available; nothing to check.")
        return 0

    failures = []
    for label, path in present:
        try:
            passed, _ = check_one(label, path)
        except Exception as exc:  # a bad document must not hide the good ones
            print(f"  ERROR: {type(exc).__name__}: {exc}")
            passed = False
        if not passed:
            failures.append(label)

    print("=" * 78)
    if failures:
        print(f"QA FAILED for: {', '.join(failures)}")
        return 1
    print(f"QA passed for all {len(present)} document(s) checked.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
