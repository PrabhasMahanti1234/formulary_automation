"""Export and coverage reporting -- the pipeline's headline deliverables.

``export_plans_csv`` is the single artifact everything else exists to
produce: one row per plan x county, with the verified formulary URL and a
drug-record count, so a downstream consumer can answer "does this plan have
a formulary we can show a member" without touching the database.
"""
from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

PLAN_CSV_COLUMNS: List[str] = [
    "payer_name", "line_of_business", "plan_name", "plan_type", "contract_id",
    "plan_id", "segment_id", "plan_year", "state", "county", "zip_code",
    "formulary_id", "formulary_url", "url_confidence", "url_method",
    "drug_record_count", "document_sha256", "last_verified",
]

DRUG_CSV_COLUMNS: List[str] = [
    "formulary_key", "source", "drug_name_raw", "drug_name_norm", "rxcui",
    "rxnorm_tty", "rxnorm_name", "match_method", "match_score", "ndc",
    "tier_raw", "tier", "tier_label", "prior_auth", "step_therapy",
    "quantity_limit", "quantity_limit_amount", "quantity_limit_days",
    "part_b_vs_d", "limited_access", "specialty", "requirements_raw",
    "therapeutic_class", "indication", "page_no", "doc_id",
]

PathLike = Union[str, Path]


# ---------------------------------------------------------------------------
# shared lookups
# ---------------------------------------------------------------------------
def _best_doc_links(store) -> Dict[str, Dict[str, Any]]:
    """One "best" formulary link per plan_uid: primary wins, else the
    highest-confidence link."""
    rows = store.query(
        """SELECT pd.plan_uid, pd.doc_id, pd.method, pd.confidence, pd.is_primary,
                  pd.discovered_at, pd.verification, d.url, d.sha256
           FROM plan_documents pd JOIN documents d ON d.doc_id = pd.doc_id""")
    best: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        cur = best.get(row["plan_uid"])
        if cur is None:
            best[row["plan_uid"]] = row
            continue
        cur_primary = bool(cur.get("is_primary"))
        row_primary = bool(row.get("is_primary"))
        if row_primary and not cur_primary:
            best[row["plan_uid"]] = row
        elif row_primary == cur_primary and (row.get("confidence") or 0) > (cur.get("confidence") or 0):
            best[row["plan_uid"]] = row
    return best


def _drug_counts(store) -> Dict[str, int]:
    rows = store.query(
        "SELECT formulary_key, COUNT(*) AS n FROM drug_records GROUP BY formulary_key")
    return {r["formulary_key"]: r["n"] for r in rows if r.get("formulary_key")}


def _plan_geo_rows(store, plan_year: Optional[int] = None,
                    lob: Optional[str] = None) -> List[Dict[str, Any]]:
    """One row per (plan x plan_geo county), left-joined to zip_county to
    expand a ZIP when the crosswalk has one. A plan with no plan_geo row (or
    a nationwide county with no FIPS) still yields exactly one row, with
    county/zip blank."""
    sql = """SELECT p.*, g.state_code AS g_state, g.county_fips AS g_fips,
                    g.county_name AS g_county, g.nationwide AS g_nationwide,
                    z.zip5 AS z_zip5, z.county_name AS z_county
             FROM plans p
             LEFT JOIN plan_geo g ON g.plan_uid = p.plan_uid
             LEFT JOIN zip_county z ON z.county_fips = g.county_fips
             WHERE 1=1"""
    params: List[Any] = []
    if plan_year:
        sql += " AND p.plan_year = ?"
        params.append(plan_year)
    if lob:
        sql += " AND p.lob = ?"
        params.append(lob)
    sql += " ORDER BY p.plan_uid"
    return store.query(sql, params)


def _row_common(row: Dict[str, Any], link: Optional[Dict[str, Any]],
                 drug_counts: Dict[str, int]) -> Dict[str, Any]:
    formulary_id = row.get("formulary_id")
    link = link or {}
    return {
        "payer_name": row.get("payer_name") or "",
        "line_of_business": row.get("lob") or "",
        "plan_name": row.get("plan_name") or "",
        "plan_type": row.get("plan_type") or "",
        "contract_id": row.get("contract_id") or "",
        "plan_id": row.get("plan_id") or "",
        "segment_id": row.get("segment_id") or "",
        "plan_year": row.get("plan_year") or "",
        "state": row.get("g_state") or "",
        "county": row.get("g_county") or row.get("z_county") or "",
        "zip_code": row.get("z_zip5") or "",
        "formulary_id": formulary_id or "",
        "formulary_url": link.get("url") or "",
        "url_confidence": link.get("confidence") if link.get("confidence") is not None else "",
        "url_method": link.get("method") or "",
        "drug_record_count": drug_counts.get(formulary_id, 0) if formulary_id else 0,
        "document_sha256": link.get("sha256") or "",
        "last_verified": link.get("discovered_at") or "",
        "payer_id": row.get("payer_id") or "",
    }


# ---------------------------------------------------------------------------
# CSV exports
# ---------------------------------------------------------------------------
def export_plans_csv(store, path: PathLike, plan_year: Optional[int] = None,
                      lob: Optional[str] = None) -> int:
    rows = _plan_geo_rows(store, plan_year=plan_year, lob=lob)
    doc_links = _best_doc_links(store)
    drug_counts = _drug_counts(store)

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(PLAN_CSV_COLUMNS)
        for row in rows:
            common = _row_common(row, doc_links.get(row["plan_uid"]), drug_counts)
            writer.writerow([common[col] for col in PLAN_CSV_COLUMNS])
            n += 1
    return n


def export_drugs_csv(store, path: PathLike, formulary_key: Optional[str] = None,
                      plan_year: Optional[int] = None) -> int:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    where: List[str] = []
    params: List[Any] = []
    if formulary_key:
        where.append("formulary_key = ?")
        params.append(formulary_key)
    elif plan_year:
        fk_rows = store.query(
            "SELECT DISTINCT formulary_id FROM plans WHERE plan_year = ? "
            "AND formulary_id IS NOT NULL AND formulary_id != ''", (plan_year,))
        keys = [r["formulary_id"] for r in fk_rows]
        if not keys:
            with open(path, "w", newline="", encoding="utf-8") as fh:
                csv.writer(fh).writerow(DRUG_CSV_COLUMNS)
            return 0
        marks = ",".join("?" for _ in keys)
        where.append(f"formulary_key IN ({marks})")
        params.extend(keys)

    sql = "SELECT * FROM drug_records"
    if where:
        sql += " WHERE " + " AND ".join(where)
    rows = store.query(sql, params)

    n = 0
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(DRUG_CSV_COLUMNS)
        for row in rows:
            writer.writerow([row.get(c) if row.get(c) is not None else "" for c in DRUG_CSV_COLUMNS])
            n += 1
    return n


# ---------------------------------------------------------------------------
# Parquet export (with a CSV fallback when no parquet engine is importable)
# ---------------------------------------------------------------------------
def export_parquet(store, out_dir: PathLike, plan_year: Optional[int] = None) -> Dict[str, Any]:
    import pandas as pd

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    rows = _plan_geo_rows(store, plan_year=plan_year)
    doc_links = _best_doc_links(store)
    drug_counts = _drug_counts(store)
    records = [_row_common(row, doc_links.get(row["plan_uid"]), drug_counts) for row in rows]

    columns = PLAN_CSV_COLUMNS + ["payer_id"]
    df = pd.DataFrame.from_records(records, columns=columns)

    result: Dict[str, Any] = {"rows": len(df), "partitions": 0, "format": "parquet",
                              "fallback": False, "out_dir": str(out_dir)}
    if df.empty:
        return result

    engine_ok = True
    try:
        import pyarrow  # noqa: F401
    except Exception:
        try:
            import fastparquet  # noqa: F401
        except Exception:
            engine_ok = False

    for (year_val, payer_val), group in df.groupby(["plan_year", "payer_id"], dropna=False):
        part_dir = out_dir / f"plan_year={year_val}" / f"payer_id={payer_val}"
        part_dir.mkdir(parents=True, exist_ok=True)
        if engine_ok:
            group.to_parquet(part_dir / "part.parquet", index=False)
        else:
            group.to_csv(part_dir / "part.csv", index=False)
            result["fallback"] = True
            result["format"] = "csv"
        result["partitions"] += 1
    return result


# ---------------------------------------------------------------------------
# Coverage report -- "are we done?"
# ---------------------------------------------------------------------------
def coverage_report(store, plan_year: Optional[int] = None) -> Dict[str, Any]:
    sql = "SELECT plan_uid, lob, payer_id, formulary_id FROM plans"
    params: List[Any] = []
    if plan_year:
        sql += " WHERE plan_year = ?"
        params.append(plan_year)
    plans = store.query(sql, params)

    link_rows = store.query("SELECT plan_uid, verification FROM plan_documents")
    verified_set = set()
    for r in link_rows:
        try:
            v = json.loads(r.get("verification") or "{}")
        except Exception:
            v = {}
        if v.get("verified"):
            verified_set.add(r["plan_uid"])

    plan_uids_in_scope = {p["plan_uid"] for p in plans}
    verified_set &= plan_uids_in_scope

    drug_counts = _drug_counts(store)
    plans_with_drugs = {
        p["plan_uid"] for p in plans
        if p.get("formulary_id") and drug_counts.get(p["formulary_id"], 0) > 0
    }

    by_lob: Dict[str, Dict[str, int]] = {}
    by_payer: Dict[str, Dict[str, int]] = {}
    payer_unresolved: Dict[str, int] = {}

    for p in plans:
        lob = p.get("lob") or "unknown"
        payer = p.get("payer_id") or "unknown"
        for bucket, key in ((by_lob, lob), (by_payer, payer)):
            d = bucket.setdefault(key, {"total": 0, "with_url": 0, "with_drugs": 0})
            d["total"] += 1
            if p["plan_uid"] in verified_set:
                d["with_url"] += 1
            if p["plan_uid"] in plans_with_drugs:
                d["with_drugs"] += 1
        if p["plan_uid"] not in verified_set:
            payer_unresolved[payer] = payer_unresolved.get(payer, 0) + 1

    top_unresolved = sorted(payer_unresolved.items(), key=lambda kv: kv[1], reverse=True)

    return {
        "plans_total": len(plans),
        "plans_with_verified_url": len(verified_set),
        "plans_with_drug_records": len(plans_with_drugs),
        "by_lob": by_lob,
        "by_payer": by_payer,
        "top_unresolved_payers": [
            {"payer_id": k, "unresolved_plans": v} for k, v in top_unresolved
        ],
    }
