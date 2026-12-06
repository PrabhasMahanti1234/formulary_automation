"""FormularyOne command-line interface.

Dependency-free (argparse, not click) so that ``--help``, ``init-db``,
``status`` and ``export`` always work, even in a checkout where a sibling
subsystem (``sources.*``, ``discovery.resolver``, ``ingest.extract``) is
mid-flight or broken. Every command that touches one of those imports it
*inside its handler function*, never at module import time, and turns an
``ImportError`` into a printed, non-crashing ``skipped`` result.
"""
from __future__ import annotations

import argparse
import sys
import traceback
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from ..config import Settings, get_settings
from ..db import Store

__all__ = ["main", "build_parser"]


# ---------------------------------------------------------------------------
# settings / output plumbing
# ---------------------------------------------------------------------------
def _build_settings(args: argparse.Namespace) -> Settings:
    settings = get_settings(refresh=True)
    overrides: Dict[str, Any] = {}
    if getattr(args, "dsn", None):
        overrides["dsn"] = args.dsn
    if getattr(args, "year", None):
        overrides["plan_year"] = args.year
    if overrides:
        settings = replace(settings, **overrides)
    settings.ensure_dirs()
    return settings


def _flatten(d: Dict[str, Any], prefix: str = ""):
    for k, v in d.items():
        key = f"{prefix}{k}"
        if isinstance(v, dict):
            if not v:
                yield key, "{}"
            else:
                yield from _flatten(v, key + ".")
        elif isinstance(v, (list, tuple)):
            yield key, f"[{len(v)} items]"
        else:
            yield key, v


def _print_summary(result: Dict[str, Any], indent: str = "  ") -> None:
    for key, value in _flatten(result):
        print(f"{indent}{key}: {value}")


# ---------------------------------------------------------------------------
# command handlers -- each returns a plain dict describing what happened.
# Any import of a not-yet-finished sibling subsystem happens INSIDE the
# handler, never at module scope.
# ---------------------------------------------------------------------------
def cmd_init_db(args, settings, store) -> Dict[str, Any]:
    return {"dsn": settings.dsn, "status": "initialized"}


def cmd_status(args, settings, store) -> Dict[str, Any]:
    def count(sql: str) -> int:
        row = store.one(sql)
        return int(row["n"]) if row else 0

    return {
        "dsn": settings.dsn,
        "plans": count("SELECT COUNT(*) AS n FROM plans"),
        "documents": count("SELECT COUNT(*) AS n FROM documents"),
        "plan_documents": count("SELECT COUNT(*) AS n FROM plan_documents"),
        "drug_records": count("SELECT COUNT(*) AS n FROM drug_records"),
        "drug_records_with_rxcui": count(
            "SELECT COUNT(*) AS n FROM drug_records WHERE rxcui IS NOT NULL"),
        "jobs": {f"{r['stage']}/{r['state']}": r["n"] for r in store.stage_counts()},
    }


def cmd_sync_medicare(args, settings, store) -> Dict[str, Any]:
    try:
        from ..sources.cms_part_d import CmsPartDSource
    except ImportError as exc:
        return {"skipped": True, "reason": str(exc)}
    from ..http import Fetcher
    fetcher = Fetcher(settings)
    src = CmsPartDSource(store, fetcher, settings=settings)
    return src.sync(kind=args.kind, contract_year=args.contract_year or args.year)


def cmd_sync_landscape(args, settings, store) -> Dict[str, Any]:
    try:
        from ..sources.cms_landscape import CmsLandscapeSource
    except ImportError as exc:
        return {"skipped": True, "reason": str(exc)}
    from ..http import Fetcher
    fetcher = Fetcher(settings)
    src = CmsLandscapeSource(store, fetcher, settings=settings)
    if args.file:
        return src.ingest(args.file, contract_year=args.year)
    release = src.latest_release(contract_year=args.year)
    if release is None:
        return {"skipped": True, "reason": "no landscape release discoverable"}
    resp, path = fetcher.download(release.url, Path(settings.docs_dir) / "landscape")
    if path is None:
        return {"error": resp.error or f"HTTP {resp.status}"}
    return src.ingest(path, contract_year=args.year)


def cmd_sync_aca(args, settings, store) -> Dict[str, Any]:
    try:
        from ..sources.marketplace import MarketplaceSource
    except ImportError as exc:
        return {"skipped": True, "reason": str(exc)}
    from ..http import Fetcher
    fetcher = Fetcher(settings)
    src = MarketplaceSource(store, fetcher, settings=settings)
    year = args.year or settings.plan_year

    pa_source = args.plan_attributes_file
    if pa_source is None:
        resp = fetcher.get(src.puf_url("plan_attributes_puf", year))
        if not resp.ok:
            return {"error": f"plan attributes fetch failed: {resp.error or resp.status}"}
        pa_source = resp.content
    result: Dict[str, Any] = {"plan_attributes": src.ingest_plan_attributes(pa_source, year)}

    sa_source = args.service_area_file
    if sa_source is None:
        resp = fetcher.get(src.puf_url("service_area_puf", year))
        sa_source = resp.content if resp.ok else None
    if sa_source is not None:
        try:
            result["service_area"] = src.ingest_service_area(sa_source, year)
        except Exception as exc:
            result["service_area_error"] = f"{type(exc).__name__}: {exc}"
    return result


def cmd_sync_medicaid(args, settings, store) -> Dict[str, Any]:
    try:
        from ..sources.medicaid import MedicaidSource
    except ImportError as exc:
        return {"skipped": True, "reason": str(exc)}
    from ..http import Fetcher
    fetcher = Fetcher(settings)
    src = MedicaidSource(store, fetcher, settings=settings)
    year = args.year or settings.plan_year
    states = [s.strip().upper() for s in args.states.split(",") if s.strip()] if args.states else None
    built = src.build_plans(year, states)
    resolved = src.resolve_documents(year, states)
    return {"build": built, "resolve": resolved}


def cmd_load_geo(args, settings, store) -> Dict[str, Any]:
    from ..geo import GeoIndex
    geo_idx = GeoIndex(geo_dir=Path(settings.data_dir) / "geo")
    stats: Dict[str, Any] = {"zip_rows_loaded": 0, "ssa_rows_loaded": 0, "zip_rows_persisted": 0}

    if args.ssa_csv:
        text = Path(args.ssa_csv).read_text(encoding="utf-8-sig")
        stats["ssa_rows_loaded"] = geo_idx.load_ssa_fips(text)
    if args.zip_csv:
        text = Path(args.zip_csv).read_text(encoding="utf-8-sig")
        stats["zip_rows_loaded"] = geo_idx.load_zip_county(text)

    rows = []
    for zip5, counties in geo_idx.zip_to_counties.items():
        for c in counties:
            fips = c.get("county_fips") or ""
            rows.append({
                "zip5": zip5,
                "county_fips": fips,
                "state_code": c.get("state_code"),
                "city": c.get("city"),
                "county_name": c.get("county_name") or geo_idx.county_name(fips),
                "ssa_county_code": geo_idx.ssa_for_fips(fips) if fips else None,
                "res_ratio": float(c.get("res_ratio") or 1.0),
            })
    if rows:
        stats["zip_rows_persisted"] = store.upsert_zip_county(rows)
    return stats


def cmd_discover(args, settings, store) -> Dict[str, Any]:
    from .stages import stage_discover
    return stage_discover(store, settings, limit=args.limit, plan_year=args.year)


def cmd_fetch(args, settings, store) -> Dict[str, Any]:
    from .stages import stage_fetch
    return stage_fetch(store, settings, limit=args.limit)


def cmd_extract(args, settings, store) -> Dict[str, Any]:
    from .stages import stage_extract
    return stage_extract(store, settings, limit=args.limit)


def cmd_normalize(args, settings, store) -> Dict[str, Any]:
    from .stages import stage_normalize
    return stage_normalize(store, settings, limit=args.limit,
                           formulary_key=args.formulary_key, use_api=args.use_api)


def cmd_export(args, settings, store) -> Dict[str, Any]:
    from .export import export_drugs_csv, export_parquet, export_plans_csv

    kind = args.kind
    result: Dict[str, Any] = {}
    if kind in ("plans", "all"):
        out = Path(args.out) if (args.out and kind == "plans") else Path(settings.export_dir) / "plans.csv"
        n = export_plans_csv(store, out, plan_year=args.year, lob=args.lob)
        result["plans_csv"] = str(out)
        result["plan_rows"] = n
    if kind in ("drugs", "all"):
        out = Path(args.out) if (args.out and kind == "drugs") else Path(settings.export_dir) / "drugs.csv"
        n = export_drugs_csv(store, out, formulary_key=args.formulary_key, plan_year=args.year)
        result["drugs_csv"] = str(out)
        result["drug_rows"] = n
    if kind in ("parquet", "all"):
        out = Path(args.out) if (args.out and kind == "parquet") else Path(settings.export_dir) / "parquet"
        result["parquet"] = export_parquet(store, out, plan_year=args.year)
    return result


def cmd_coverage(args, settings, store) -> Dict[str, Any]:
    from .export import coverage_report
    return coverage_report(store, plan_year=args.year)


def cmd_run(args, settings, store) -> Dict[str, Any]:
    from .stages import run_all
    return run_all(store, settings, plan_year=args.year, limit=args.limit)


def cmd_plan_lookup(args, settings, store) -> Dict[str, Any]:
    rows = store.plans_for_zip(args.zip, plan_year=args.year, lob=args.lob)
    return {
        "zip": args.zip,
        "count": len(rows),
        "plans": [
            f"{r.get('payer_name')} | {r.get('plan_name')} | "
            f"{r.get('contract_id') or r.get('hios_plan_id') or ''}-{r.get('plan_id') or ''}"
            for r in rows[:50]
        ],
    }


def cmd_resolve_url(args, settings, store) -> Dict[str, Any]:
    try:
        from ..discovery.resolver import FormularyResolver
    except ImportError as exc:
        return {"skipped": True, "reason": str(exc)}
    from ..http import Fetcher
    from ..models import Plan, PlanKey
    from .stages import plan_from_row

    year = args.year or settings.plan_year
    contract = (args.contract or "").upper()
    plan_id = str(args.plan or "").zfill(3)
    segment = str(args.segment or "000").zfill(3)

    row = store.one(
        "SELECT * FROM plans WHERE contract_id=? AND plan_id=? AND segment_id=? AND plan_year=?",
        (contract, plan_id, segment, year))
    if row is None:
        plan = Plan(
            key=PlanKey(lob="medicare_advantage", plan_year=year, contract_id=contract,
                       plan_id=plan_id, segment_id=segment),
            payer_id="unknown", payer_name="Unknown", plan_name=f"{contract}-{plan_id}",
        )
    else:
        plan = plan_from_row(row)

    fetcher = Fetcher(settings)
    resolver = FormularyResolver(store, fetcher, settings=settings)
    result = resolver.resolve(plan)
    return {
        "plan_uid": result.plan_uid,
        "ok": result.ok,
        "url": result.document.url if result.document else None,
        "confidence": result.verification.confidence,
        "method": result.method,
        "tiers_tried": result.tiers_tried,
        "error": result.error,
    }


_HANDLERS: Dict[str, Callable[..., Dict[str, Any]]] = {
    "init-db": cmd_init_db,
    "status": cmd_status,
    "sync-medicare": cmd_sync_medicare,
    "sync-landscape": cmd_sync_landscape,
    "sync-aca": cmd_sync_aca,
    "sync-medicaid": cmd_sync_medicaid,
    "load-geo": cmd_load_geo,
    "discover": cmd_discover,
    "fetch": cmd_fetch,
    "extract": cmd_extract,
    "normalize": cmd_normalize,
    "export": cmd_export,
    "coverage": cmd_coverage,
    "run": cmd_run,
    "plan-lookup": cmd_plan_lookup,
    "resolve-url": cmd_resolve_url,
}


# ---------------------------------------------------------------------------
# argument parsing
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="formularyone",
        description="FormularyOne: discover, fetch, extract and normalize "
                    "payer formularies into one exportable dataset.",
    )

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--dsn", default=None,
                        help="Storage DSN, e.g. sqlite:///data/formularyone.db "
                             "(default: from config/settings.yaml or env)")
    common.add_argument("--year", type=int, default=None, help="Plan year")
    common.add_argument("--limit", type=int, default=None,
                        help="Cap the amount of work a stage does")
    common.add_argument("--verbose", action="store_true", help="Print a traceback on error")

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init-db", parents=[common], help="Create/verify the schema")
    sub.add_parser("status", parents=[common], help="Row counts and job-queue state")

    p = sub.add_parser("sync-medicare", parents=[common],
                       help="Ingest the CMS Part D formulary PUF")
    p.add_argument("--kind", choices=["monthly", "quarterly"], default="monthly")
    p.add_argument("--contract-year", type=int, default=None)

    p = sub.add_parser("sync-landscape", parents=[common],
                       help="Ingest the CMS Landscape source file")
    p.add_argument("--file", default=None, help="Local zip/csv path (else auto-discover)")

    p = sub.add_parser("sync-aca", parents=[common],
                       help="Ingest the ACA/QHP marketplace PUFs")
    p.add_argument("--plan-attributes-file", default=None)
    p.add_argument("--service-area-file", default=None)

    p = sub.add_parser("sync-medicaid", parents=[common],
                       help="Build Medicaid plans and resolve PDL documents")
    p.add_argument("--states", default=None, help="Comma-separated state codes")

    p = sub.add_parser("load-geo", parents=[common],
                       help="Load ZIP<->county and SSA<->FIPS crosswalks")
    p.add_argument("--zip-csv", default=None)
    p.add_argument("--ssa-csv", default=None)

    sub.add_parser("discover", parents=[common], help="Resolve plans to formulary documents")
    sub.add_parser("fetch", parents=[common], help="Download resolved documents")
    sub.add_parser("extract", parents=[common], help="Extract drug rows from fetched documents")

    p = sub.add_parser("normalize", parents=[common], help="Resolve drug strings to RxNorm")
    p.add_argument("--formulary-key", default=None)
    p.add_argument("--use-api", action="store_true", help="Fall back to RxNav for index misses")

    p = sub.add_parser("export", parents=[common], help="Write the plans/drugs CSV or Parquet")
    p.add_argument("--kind", choices=["plans", "drugs", "parquet", "all"], default="plans")
    p.add_argument("--out", default=None, help="Output file/dir (default: settings.export_dir)")
    p.add_argument("--lob", default=None)
    p.add_argument("--formulary-key", default=None)

    sub.add_parser("coverage", parents=[common], help="Coverage report: are we done?")
    sub.add_parser("run", parents=[common], help="Run every stage in order")

    p = sub.add_parser("plan-lookup", parents=[common], help="Plans available in a ZIP code")
    p.add_argument("--zip", required=True)
    p.add_argument("--lob", default=None)

    p = sub.add_parser("resolve-url", parents=[common],
                       help="Resolve one Medicare plan's formulary URL")
    p.add_argument("--contract", required=True)
    p.add_argument("--plan", required=True)
    p.add_argument("--segment", default=None)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    settings = _build_settings(args)
    store = Store(settings.dsn)

    handler = _HANDLERS.get(args.command)
    if handler is None:  # pragma: no cover - argparse already enforces choices
        parser.error(f"unknown command {args.command!r}")
        return 2

    try:
        result = handler(args, settings, store)
    except Exception as exc:
        print(f"error: {type(exc).__name__}: {exc}")
        if getattr(args, "verbose", False):
            traceback.print_exc()
        return 1

    print(f"== {args.command} ==")
    _print_summary(result)

    if result.get("error") and not result.get("skipped"):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
