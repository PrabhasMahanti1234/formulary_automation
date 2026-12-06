#!/usr/bin/env python3
"""Triage a raw list of payer/carrier names before running any discovery.

This is the "look before you leap" step for a real claims-clearinghouse payer
master list: most such lists are overwhelmingly NOT Medicare Part D/MA health
plans (dental, vision, Medicare Supplement, TPA/ASO, workers' comp, internal
EDI back-office aliases, ...). Running the formulary crawler against every
name in a list like that would spend real time and real requests hunting for
documents that structurally cannot exist for most of them.

This script only classifies -- it makes zero network calls and touches no
live site. It is meant to be read by a person before anything is crawled, not
run unattended as a first step in a bulk sweep.

Usage:
    python scripts/classify_payer_list.py config/payer_master_list_raw.txt \
        --out output/payer_triage.csv

Output columns:
    name, category, confidence, reasons

`category` is one of lob_classifier.CATEGORIES:
    medicare_part_d  -- pursue with the normal discovery pipeline
    medicaid_mco     -- has a Medicaid PDL, not a Part D formulary; different
                        data source (see formularyone/sources/medicaid.py)
    no_formulary     -- structurally has no drug formulary; do not crawl
    ambiguous        -- no name that gives it away; needs a live domain guess
                        (formularyone.domain_resolver) and a real discovery
                        run before it is known either way
"""
from __future__ import annotations

import argparse
import csv
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from formularyone.lob_classifier import classify_payer_name  # noqa: E402


def read_names(path: Path) -> list:
    names = []
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip().strip('"')
            if line:
                names.append(line)
    return names


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("input", type=Path, help="text file, one payer name per line")
    ap.add_argument("--out", type=Path, default=None,
                    help="CSV output path (default: stdout)")
    ap.add_argument("--only", choices=["medicare_part_d", "medicaid_mco",
                                       "no_formulary", "ambiguous"],
                    default=None, help="print/write only this category")
    args = ap.parse_args(argv)

    names = read_names(args.input)
    rows = []
    counts = Counter()
    for name in names:
        result = classify_payer_name(name)
        counts[result.category] += 1
        if args.only and result.category != args.only:
            continue
        rows.append({
            "name": name,
            "category": result.category,
            "confidence": f"{result.confidence:.2f}",
            "reasons": "; ".join(result.reasons),
        })

    out_fh = args.out.open("w", newline="", encoding="utf-8") if args.out else sys.stdout
    try:
        writer = csv.DictWriter(out_fh, fieldnames=["name", "category", "confidence", "reasons"])
        writer.writeheader()
        writer.writerows(rows)
    finally:
        if args.out:
            out_fh.close()

    total = len(names)
    summary = sys.stderr
    print(f"\n{total} name(s) classified:", file=summary)
    for cat in ("medicare_part_d", "medicaid_mco", "ambiguous", "no_formulary"):
        n = counts.get(cat, 0)
        pct = (100.0 * n / total) if total else 0.0
        print(f"  {cat:16s} {n:5d}  ({pct:5.1f}%)", file=summary)
    if args.out:
        print(f"\nwrote {len(rows)} row(s) to {args.out}", file=summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
