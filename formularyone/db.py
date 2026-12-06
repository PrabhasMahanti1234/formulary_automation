"""Storage layer. SQLite by default (zero setup); Postgres for production.

The same DDL/DML is used for both; only the placeholder style and the
queue-lease statement differ. Everything is content-addressed and idempotent,
so any stage can be re-run without creating duplicates.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .models import (
    DrugRecord, FormularyDocument, LayoutTemplate, Plan, PlanDocumentLink,
)

UTC = timezone.utc


def _now() -> str:
    return datetime.now(UTC).isoformat()


def geo_county_key(g: Any) -> str:
    """The ``plan_geo.county_fips`` value a GeoScope is stored under.

    A real FIPS code when the source gave (or we resolved) one. When it did
    not, the county *name* is kept as ``name:<token>`` rather than ``''``:
    ``plan_geo``'s key is (plan_uid, state_code, county_fips), so writing ''
    for every unresolved county collapsed all of a plan's counties in a state
    onto one row -- the last county the file happened to list won, and a ZIP
    lookup for any other county found nothing. ``''`` is kept only for rows
    that genuinely name no county (a state-wide PDP row, "All Counties").
    """
    fips = (getattr(g, "county_fips", None) or "").strip()
    if fips:
        return fips
    name = (getattr(g, "county_name", None) or "").strip()
    if not name or name.lower() in ("all counties", "all", "statewide",
                                   "entire state", "nationwide"):
        return ""
    from .geo import norm_county
    token = norm_county(name)
    return f"name:{token}" if token else ""


def _j(value: Any) -> str:
    return json.dumps(value, default=str)


SCHEMA = [
    """CREATE TABLE IF NOT EXISTS payers (
        payer_id TEXT PRIMARY KEY, name TEXT, parent_org TEXT,
        domains TEXT, lobs TEXT, attrs TEXT, updated_at TEXT)""",
    """CREATE TABLE IF NOT EXISTS plans (
        plan_uid TEXT PRIMARY KEY, lob TEXT, plan_year INTEGER,
        contract_id TEXT, plan_id TEXT, segment_id TEXT, hios_plan_id TEXT,
        state_code TEXT, medicaid_program TEXT, mco_id TEXT, external_plan_id TEXT,
        payer_id TEXT, payer_name TEXT, parent_org TEXT, plan_name TEXT,
        plan_type TEXT, snp_type TEXT, formulary_id TEXT, formulary_version TEXT,
        monthly_premium TEXT, deductible TEXT, source TEXT, source_detail TEXT,
        attrs TEXT, updated_at TEXT)""",
    "CREATE INDEX IF NOT EXISTS ix_plans_contract ON plans(contract_id, plan_id, segment_id, plan_year)",
    "CREATE INDEX IF NOT EXISTS ix_plans_formulary ON plans(formulary_id)",
    "CREATE INDEX IF NOT EXISTS ix_plans_payer ON plans(payer_id, plan_year)",
    """CREATE TABLE IF NOT EXISTS plan_geo (
        plan_uid TEXT, state_code TEXT, county_fips TEXT, ssa_county_code TEXT,
        county_name TEXT, region_code TEXT, nationwide INTEGER,
        PRIMARY KEY (plan_uid, state_code, county_fips))""",
    "CREATE INDEX IF NOT EXISTS ix_geo_fips ON plan_geo(county_fips)",
    """CREATE TABLE IF NOT EXISTS zip_county (
        zip5 TEXT, county_fips TEXT, state_code TEXT, city TEXT,
        county_name TEXT, ssa_county_code TEXT, res_ratio REAL,
        PRIMARY KEY (zip5, county_fips))""",
    """CREATE TABLE IF NOT EXISTS documents (
        doc_id TEXT PRIMARY KEY, url TEXT, final_url TEXT, kind TEXT,
        doc_class TEXT, payer_id TEXT, plan_year INTEGER, title TEXT,
        byte_size INTEGER, page_count INTEGER, sha256 TEXT, local_path TEXT,
        layout_fp TEXT, effective_date TEXT, fetched_at TEXT,
        http_status INTEGER, error TEXT, updated_at TEXT)""",
    "CREATE INDEX IF NOT EXISTS ix_docs_sha ON documents(sha256)",
    "CREATE INDEX IF NOT EXISTS ix_docs_fp ON documents(layout_fp)",
    """CREATE TABLE IF NOT EXISTS plan_documents (
        plan_uid TEXT, doc_id TEXT, method TEXT, confidence REAL,
        verification TEXT, is_primary INTEGER, discovered_at TEXT,
        PRIMARY KEY (plan_uid, doc_id))""",
    "CREATE INDEX IF NOT EXISTS ix_plandoc_doc ON plan_documents(doc_id)",
    """CREATE TABLE IF NOT EXISTS drug_records (
        rec_id INTEGER PRIMARY KEY AUTOINCREMENT,
        formulary_key TEXT, source TEXT, doc_id TEXT,
        drug_name_raw TEXT, drug_name_norm TEXT, rxcui TEXT, rxnorm_tty TEXT,
        rxnorm_name TEXT, match_method TEXT, match_score REAL, ndc TEXT,
        tier_raw TEXT, tier INTEGER, tier_label TEXT,
        prior_auth INTEGER, step_therapy INTEGER, quantity_limit INTEGER,
        quantity_limit_amount TEXT, quantity_limit_days TEXT,
        part_b_vs_d INTEGER, limited_access INTEGER, specialty INTEGER,
        requirements_raw TEXT, therapeutic_class TEXT, indication TEXT,
        page_no INTEGER, attrs TEXT, updated_at TEXT)""",
    "CREATE INDEX IF NOT EXISTS ix_drugs_form ON drug_records(formulary_key)",
    "CREATE INDEX IF NOT EXISTS ix_drugs_rxcui ON drug_records(rxcui)",
    "CREATE INDEX IF NOT EXISTS ix_drugs_doc ON drug_records(doc_id)",
    """CREATE TABLE IF NOT EXISTS layout_templates (
        layout_fp TEXT PRIMARY KEY, template TEXT, inferred_by TEXT,
        hit_count INTEGER DEFAULT 0, created_at TEXT, updated_at TEXT)""",
    """CREATE TABLE IF NOT EXISTS drug_string_cache (
        name_hash TEXT PRIMARY KEY, drug_name_raw TEXT, drug_name_norm TEXT,
        rxcui TEXT, rxnorm_tty TEXT, rxnorm_name TEXT, method TEXT,
        score REAL, updated_at TEXT)""",
    """CREATE TABLE IF NOT EXISTS jobs (
        job_id TEXT PRIMARY KEY, stage TEXT, ref TEXT, payload TEXT,
        state TEXT, attempts INTEGER DEFAULT 0, lease_until TEXT,
        last_error TEXT, qa TEXT, priority INTEGER DEFAULT 100,
        created_at TEXT, updated_at TEXT)""",
    "CREATE INDEX IF NOT EXISTS ix_jobs_stage ON jobs(stage, state, priority)",
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_jobs_stage_ref ON jobs(stage, ref)",
    """CREATE TABLE IF NOT EXISTS run_log (
        log_id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, ts TEXT,
        level TEXT, stage TEXT, ref TEXT, message TEXT, data TEXT)""",
    """CREATE TABLE IF NOT EXISTS qa_findings (
        finding_id INTEGER PRIMARY KEY AUTOINCREMENT, doc_id TEXT,
        check_name TEXT, severity TEXT, detail TEXT, created_at TEXT)""",
]


class Store:
    """Thin, dependency-free persistence layer."""

    def __init__(self, dsn: str = "sqlite:///formularyone.db"):
        self.dsn = dsn
        self.dialect = "postgres" if dsn.startswith("postgres") else "sqlite"
        self._local = threading.local()
        if self.dialect == "sqlite":
            self.path = dsn.replace("sqlite:///", "") or ":memory:"
            if self.path != ":memory:":
                parent = os.path.dirname(os.path.abspath(self.path))
                os.makedirs(parent, exist_ok=True)
            self._shared_memory_conn = None
        else:  # pragma: no cover - exercised only with a live Postgres
            import psycopg  # noqa: F401
        self.init_schema()

    # -- connection handling -------------------------------------------------
    @property
    def conn(self):
        if self.dialect == "sqlite":
            if self.path == ":memory:":
                if self._shared_memory_conn is None:
                    self._shared_memory_conn = sqlite3.connect(
                        ":memory:", check_same_thread=False)
                    self._shared_memory_conn.row_factory = sqlite3.Row
                return self._shared_memory_conn
            conn = getattr(self._local, "conn", None)
            if conn is None:
                conn = sqlite3.connect(self.path, timeout=60, check_same_thread=False)
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                self._local.conn = conn
            return conn
        conn = getattr(self._local, "conn", None)  # pragma: no cover
        if conn is None:
            import psycopg
            conn = psycopg.connect(self.dsn, autocommit=False)
            self._local.conn = conn
        return conn

    def _q(self, sql: str) -> str:
        return sql if self.dialect == "sqlite" else sql.replace("?", "%s")

    @contextmanager
    def cursor(self):
        conn = self.conn
        cur = conn.cursor()
        try:
            yield cur
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            cur.close()

    def execute(self, sql: str, params: Sequence = ()) -> None:
        with self.cursor() as cur:
            cur.execute(self._q(sql), tuple(params))

    def executemany(self, sql: str, rows: Iterable[Sequence]) -> None:
        rows = [tuple(r) for r in rows]
        if not rows:
            return
        with self.cursor() as cur:
            cur.executemany(self._q(sql), rows)

    def query(self, sql: str, params: Sequence = ()) -> List[Dict[str, Any]]:
        with self.cursor() as cur:
            cur.execute(self._q(sql), tuple(params))
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, row)) for row in cur.fetchall()]

    def one(self, sql: str, params: Sequence = ()) -> Optional[Dict[str, Any]]:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def init_schema(self) -> None:
        ddl = SCHEMA
        if self.dialect == "postgres":  # pragma: no cover
            ddl = [s.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "BIGSERIAL PRIMARY KEY")
                   for s in ddl]
        with self.cursor() as cur:
            for stmt in ddl:
                cur.execute(stmt)

    # -- plans ---------------------------------------------------------------
    def upsert_plans(self, plans: Sequence[Plan]) -> int:
        rows, geo_rows = [], []
        for p in plans:
            k = p.key
            rows.append((
                p.uid(), k.lob, k.plan_year, k.contract_id, k.plan_id, k.segment_id,
                k.hios_plan_id, k.state_code, k.medicaid_program, k.mco_id,
                k.external_plan_id, p.payer_id, p.payer_name, p.parent_org,
                p.plan_name, p.plan_type, p.snp_type, p.formulary_id,
                p.formulary_version, p.monthly_premium, p.deductible, p.source,
                p.source_detail, _j(p.attrs), _now(),
            ))
            for g in p.geo:
                geo_rows.append((
                    p.uid(), g.state_code, geo_county_key(g), g.ssa_county_code,
                    g.county_name, g.region_code, 1 if g.nationwide else 0,
                ))
        self.executemany(
            """INSERT INTO plans (plan_uid, lob, plan_year, contract_id, plan_id,
                segment_id, hios_plan_id, state_code, medicaid_program, mco_id,
                external_plan_id, payer_id, payer_name, parent_org, plan_name,
                plan_type, snp_type, formulary_id, formulary_version,
                monthly_premium, deductible, source, source_detail, attrs, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(plan_uid) DO UPDATE SET
                 payer_id=excluded.payer_id, payer_name=excluded.payer_name,
                 parent_org=excluded.parent_org, plan_name=excluded.plan_name,
                 plan_type=excluded.plan_type, snp_type=excluded.snp_type,
                 formulary_id=COALESCE(excluded.formulary_id, plans.formulary_id),
                 formulary_version=COALESCE(excluded.formulary_version, plans.formulary_version),
                 monthly_premium=COALESCE(excluded.monthly_premium, plans.monthly_premium),
                 deductible=COALESCE(excluded.deductible, plans.deductible),
                 source=excluded.source, source_detail=excluded.source_detail,
                 attrs=excluded.attrs, updated_at=excluded.updated_at""",
            rows,
        )
        self.executemany(
            """INSERT INTO plan_geo (plan_uid, state_code, county_fips,
                ssa_county_code, county_name, region_code, nationwide)
               VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(plan_uid, state_code, county_fips) DO UPDATE SET
                 ssa_county_code=excluded.ssa_county_code,
                 county_name=excluded.county_name,
                 region_code=excluded.region_code""",
            geo_rows,
        )
        return len(rows)

    def plans_for_zip(self, zip5: str, plan_year: Optional[int] = None,
                      lob: Optional[str] = None) -> List[Dict[str, Any]]:
        sql = """SELECT DISTINCT p.* FROM plans p
                 JOIN plan_geo g ON g.plan_uid = p.plan_uid
                 JOIN zip_county z ON z.county_fips = g.county_fips
                 WHERE z.zip5 = ?"""
        params: List[Any] = [zip5]
        if plan_year:
            sql += " AND p.plan_year = ?"
            params.append(plan_year)
        if lob:
            sql += " AND p.lob = ?"
            params.append(lob)
        return self.query(sql, params)

    # -- documents -----------------------------------------------------------
    def upsert_document(self, doc: FormularyDocument) -> str:
        self.execute(
            """INSERT INTO documents (doc_id, url, final_url, kind, doc_class,
                payer_id, plan_year, title, byte_size, page_count, sha256,
                local_path, layout_fp, effective_date, fetched_at, http_status,
                error, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(doc_id) DO UPDATE SET
                 final_url=COALESCE(excluded.final_url, documents.final_url),
                 kind=excluded.kind, doc_class=excluded.doc_class,
                 payer_id=COALESCE(excluded.payer_id, documents.payer_id),
                 plan_year=COALESCE(excluded.plan_year, documents.plan_year),
                 title=COALESCE(excluded.title, documents.title),
                 byte_size=COALESCE(excluded.byte_size, documents.byte_size),
                 page_count=COALESCE(excluded.page_count, documents.page_count),
                 sha256=COALESCE(excluded.sha256, documents.sha256),
                 local_path=COALESCE(excluded.local_path, documents.local_path),
                 layout_fp=COALESCE(excluded.layout_fp, documents.layout_fp),
                 effective_date=COALESCE(excluded.effective_date, documents.effective_date),
                 fetched_at=COALESCE(excluded.fetched_at, documents.fetched_at),
                 http_status=excluded.http_status, error=excluded.error,
                 updated_at=excluded.updated_at""",
            (doc.doc_id, doc.url, doc.final_url, doc.kind, doc.doc_class,
             doc.payer_id, doc.plan_year, doc.title, doc.byte_size, doc.page_count,
             doc.sha256, doc.local_path, doc.layout_fp,
             doc.effective_date.isoformat() if doc.effective_date else None,
             doc.fetched_at.isoformat() if doc.fetched_at else None,
             doc.http_status, doc.error, _now()),
        )
        return doc.doc_id

    def get_document(self, doc_id: str) -> Optional[Dict[str, Any]]:
        return self.one("SELECT * FROM documents WHERE doc_id = ?", (doc_id,))

    def link_plan_document(self, link: PlanDocumentLink) -> None:
        self.execute(
            """INSERT INTO plan_documents (plan_uid, doc_id, method, confidence,
                verification, is_primary, discovered_at)
               VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(plan_uid, doc_id) DO UPDATE SET
                 method=excluded.method, confidence=excluded.confidence,
                 verification=excluded.verification, is_primary=excluded.is_primary""",
            (link.plan_uid, link.doc_id, link.method, link.confidence,
             _j(link.verification.model_dump()), 1 if link.is_primary else 0,
             (link.discovered_at or datetime.now(UTC)).isoformat()),
        )

    # -- drug records --------------------------------------------------------
    def insert_drug_records(self, records: Sequence[DrugRecord]) -> int:
        rows = [(
            r.formulary_key, r.source, r.doc_id, r.drug_name_raw, r.drug_name_norm,
            r.rxcui, r.rxnorm_tty, r.rxnorm_name, r.match_method, r.match_score,
            r.ndc, r.tier_raw, r.tier, r.tier_label,
            _b(r.prior_auth), _b(r.step_therapy), _b(r.quantity_limit),
            r.quantity_limit_amount, r.quantity_limit_days,
            _b(r.part_b_vs_d), _b(r.limited_access), _b(r.specialty),
            r.requirements_raw, r.therapeutic_class, r.indication, r.page_no,
            _j(r.attrs), _now(),
        ) for r in records]
        self.executemany(
            """INSERT INTO drug_records (formulary_key, source, doc_id,
                drug_name_raw, drug_name_norm, rxcui, rxnorm_tty, rxnorm_name,
                match_method, match_score, ndc, tier_raw, tier, tier_label,
                prior_auth, step_therapy, quantity_limit, quantity_limit_amount,
                quantity_limit_days, part_b_vs_d, limited_access, specialty,
                requirements_raw, therapeutic_class, indication, page_no, attrs,
                updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            rows,
        )
        return len(rows)

    def delete_drug_records(self, formulary_key: str, source: Optional[str] = None) -> None:
        if source:
            self.execute("DELETE FROM drug_records WHERE formulary_key=? AND source=?",
                         (formulary_key, source))
        else:
            self.execute("DELETE FROM drug_records WHERE formulary_key=?", (formulary_key,))

    def drug_record_counts(self, formulary_keys: Sequence[str],
                           sources: Optional[Sequence[str]] = None) -> Dict[str, int]:
        """How many drug rows already exist per formulary key, one query.

        This is what lets a run check -- before ever touching a payer's
        website -- whether the government's own Part D (or marketplace)
        filing already carries a plan's drug-level formulary data: the same
        rows the payer's PDF would contain, free, with nothing to scrape and
        no bot wall to run into. Restricting to ``sources`` (e.g.
        ``("cms_part_d_puf",)``) matters: without it, a plan that this tool
        itself already scraped in an earlier run would look "already
        covered" by its own prior scrape, which defeats the point.
        """
        keys = [k for k in dict.fromkeys(formulary_keys) if k]
        if not keys:
            return {}
        placeholders = ",".join("?" for _ in keys)
        sql = (f"SELECT formulary_key, COUNT(*) AS n FROM drug_records "
              f"WHERE formulary_key IN ({placeholders})")
        params: List[Any] = list(keys)
        if sources:
            sql += f" AND source IN ({','.join('?' for _ in sources)})"
            params.extend(sources)
        sql += " GROUP BY formulary_key"
        return {r["formulary_key"]: r["n"] for r in self.query(sql, params)}

    def get_drug_records(self, formulary_key: str,
                         sources: Optional[Sequence[str]] = None) -> List[DrugRecord]:
        """Full drug rows already on file for one formulary key.

        Companion to :meth:`drug_record_counts`: once a key is known to have
        government-sourced rows, this is how a caller actually gets them
        back out as :class:`DrugRecord` objects, without re-deriving the
        column list insert_drug_records uses.
        """
        sql = "SELECT * FROM drug_records WHERE formulary_key = ?"
        params: List[Any] = [formulary_key]
        if sources:
            sql += f" AND source IN ({','.join('?' for _ in sources)})"
            params.extend(sources)
        out: List[DrugRecord] = []
        for r in self.query(sql, params):
            attrs: Dict[str, Any] = {}
            if r.get("attrs"):
                try:
                    attrs = json.loads(r["attrs"])
                except Exception:
                    attrs = {}
            out.append(DrugRecord(
                formulary_key=r["formulary_key"], source=r["source"],
                doc_id=r.get("doc_id"), drug_name_raw=r.get("drug_name_raw") or "",
                drug_name_norm=r.get("drug_name_norm"), rxcui=r.get("rxcui"),
                rxnorm_tty=r.get("rxnorm_tty"), rxnorm_name=r.get("rxnorm_name"),
                match_method=r.get("match_method"), match_score=r.get("match_score"),
                ndc=r.get("ndc"), tier_raw=r.get("tier_raw"), tier=r.get("tier"),
                tier_label=r.get("tier_label"),
                prior_auth=_unbool(r.get("prior_auth")),
                step_therapy=_unbool(r.get("step_therapy")),
                quantity_limit=_unbool(r.get("quantity_limit")),
                quantity_limit_amount=r.get("quantity_limit_amount"),
                quantity_limit_days=r.get("quantity_limit_days"),
                part_b_vs_d=_unbool(r.get("part_b_vs_d")),
                limited_access=_unbool(r.get("limited_access")),
                specialty=_unbool(r.get("specialty")),
                requirements_raw=r.get("requirements_raw"),
                therapeutic_class=r.get("therapeutic_class"),
                indication=r.get("indication"), page_no=r.get("page_no"),
                attrs=attrs,
            ))
        return out

    # -- layout templates ----------------------------------------------------
    def get_template(self, layout_fp: str) -> Optional[LayoutTemplate]:
        row = self.one("SELECT template FROM layout_templates WHERE layout_fp=?", (layout_fp,))
        if not row:
            return None
        self.execute("UPDATE layout_templates SET hit_count = hit_count + 1 WHERE layout_fp=?",
                     (layout_fp,))
        return LayoutTemplate.model_validate(json.loads(row["template"]))

    def put_template(self, template: LayoutTemplate) -> None:
        self.execute(
            """INSERT INTO layout_templates (layout_fp, template, inferred_by,
                hit_count, created_at, updated_at) VALUES (?,?,?,0,?,?)
               ON CONFLICT(layout_fp) DO UPDATE SET template=excluded.template,
                 inferred_by=excluded.inferred_by, updated_at=excluded.updated_at""",
            (template.layout_fp, template.model_dump_json(), template.inferred_by,
             _now(), _now()),
        )

    # -- drug string cache ---------------------------------------------------
    def get_cached_drug_strings(self, hashes: Sequence[str]) -> Dict[str, Dict[str, Any]]:
        if not hashes:
            return {}
        out: Dict[str, Dict[str, Any]] = {}
        for i in range(0, len(hashes), 500):
            chunk = list(hashes[i:i + 500])
            marks = ",".join("?" for _ in chunk)
            for row in self.query(
                    f"SELECT * FROM drug_string_cache WHERE name_hash IN ({marks})", chunk):
                out[row["name_hash"]] = row
        return out

    def put_cached_drug_strings(self, rows: Sequence[Dict[str, Any]]) -> None:
        self.executemany(
            """INSERT INTO drug_string_cache (name_hash, drug_name_raw,
                drug_name_norm, rxcui, rxnorm_tty, rxnorm_name, method, score, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?)
               ON CONFLICT(name_hash) DO UPDATE SET rxcui=excluded.rxcui,
                 rxnorm_tty=excluded.rxnorm_tty, rxnorm_name=excluded.rxnorm_name,
                 method=excluded.method, score=excluded.score,
                 updated_at=excluded.updated_at""",
            [(r["name_hash"], r.get("drug_name_raw"), r.get("drug_name_norm"),
              r.get("rxcui"), r.get("rxnorm_tty"), r.get("rxnorm_name"),
              r.get("method"), r.get("score"), _now()) for r in rows],
        )

    # -- ZIP crosswalk -------------------------------------------------------
    def upsert_zip_county(self, rows: Sequence[Dict[str, Any]]) -> int:
        payload = [(r["zip5"], r["county_fips"], r.get("state_code"), r.get("city"),
                    r.get("county_name"), r.get("ssa_county_code"), r.get("res_ratio", 1.0))
                   for r in rows]
        self.executemany(
            """INSERT INTO zip_county (zip5, county_fips, state_code, city,
                county_name, ssa_county_code, res_ratio) VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(zip5, county_fips) DO UPDATE SET
                 state_code=excluded.state_code, city=excluded.city,
                 county_name=excluded.county_name,
                 ssa_county_code=excluded.ssa_county_code,
                 res_ratio=excluded.res_ratio""",
            payload,
        )
        return len(payload)

    # -- job queue -----------------------------------------------------------
    def enqueue(self, stage: str, ref: str, payload: Optional[Dict[str, Any]] = None,
                priority: int = 100) -> str:
        job_id = uuid.uuid4().hex
        self.execute(
            """INSERT INTO jobs (job_id, stage, ref, payload, state, attempts,
                priority, created_at, updated_at)
               VALUES (?,?,?,?, 'pending', 0, ?, ?, ?)
               ON CONFLICT(stage, ref) DO UPDATE SET
                 payload=excluded.payload, updated_at=excluded.updated_at""",
            (job_id, stage, ref, _j(payload or {}), priority, _now(), _now()),
        )
        row = self.one("SELECT job_id FROM jobs WHERE stage=? AND ref=?", (stage, ref))
        return row["job_id"] if row else job_id

    def enqueue_many(self, stage: str, refs: Iterable[str],
                     payload: Optional[Dict[str, Any]] = None) -> int:
        rows = [(uuid.uuid4().hex, stage, ref, _j(payload or {}), "pending", 0, 100,
                 _now(), _now()) for ref in refs]
        self.executemany(
            """INSERT INTO jobs (job_id, stage, ref, payload, state, attempts,
                priority, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)
               ON CONFLICT(stage, ref) DO NOTHING""", rows)
        return len(rows)

    def lease(self, stage: str, limit: int = 16, ttl_seconds: int = 1800) -> List[Dict[str, Any]]:
        until = (datetime.now(UTC) + timedelta(seconds=ttl_seconds)).isoformat()
        now = _now()
        if self.dialect == "postgres":  # pragma: no cover
            return self.query(
                """UPDATE jobs SET state='running', lease_until=%s,
                       attempts=attempts+1, updated_at=%s
                   WHERE job_id IN (SELECT job_id FROM jobs
                       WHERE stage=%s AND (state='pending' OR
                             (state='running' AND lease_until < %s))
                       ORDER BY priority, created_at LIMIT %s FOR UPDATE SKIP LOCKED)
                   RETURNING *""", (until, now, stage, now, limit))
        rows = self.query(
            """SELECT * FROM jobs WHERE stage=? AND (state='pending'
                 OR (state='running' AND lease_until < ?))
               ORDER BY priority, created_at LIMIT ?""", (stage, now, limit))
        for r in rows:
            self.execute(
                """UPDATE jobs SET state='running', lease_until=?, attempts=attempts+1,
                   updated_at=? WHERE job_id=?""", (until, now, r["job_id"]))
        return rows

    def complete(self, job_id: str, qa: Optional[Dict[str, Any]] = None) -> None:
        self.execute("UPDATE jobs SET state='done', qa=?, updated_at=? WHERE job_id=?",
                     (_j(qa or {}), _now(), job_id))

    def fail(self, job_id: str, error: str, retry: bool = True,
             max_attempts: int = 3) -> None:
        row = self.one("SELECT attempts FROM jobs WHERE job_id=?", (job_id,))
        attempts = (row or {}).get("attempts", 0)
        state = "pending" if retry and attempts < max_attempts else "failed"
        self.execute(
            "UPDATE jobs SET state=?, last_error=?, lease_until=NULL, updated_at=? WHERE job_id=?",
            (state, error[:2000], _now(), job_id))

    def stage_counts(self) -> List[Dict[str, Any]]:
        return self.query(
            "SELECT stage, state, COUNT(*) AS n FROM jobs GROUP BY stage, state ORDER BY stage, state")

    # -- logging -------------------------------------------------------------
    def log(self, run_id: str, level: str, stage: str, ref: str, message: str,
            data: Optional[Dict[str, Any]] = None) -> None:
        self.execute(
            """INSERT INTO run_log (run_id, ts, level, stage, ref, message, data)
               VALUES (?,?,?,?,?,?,?)""",
            (run_id, _now(), level, stage, ref, message[:4000], _j(data or {})))

    def add_qa_finding(self, doc_id: str, check_name: str, severity: str, detail: str) -> None:
        self.execute(
            """INSERT INTO qa_findings (doc_id, check_name, severity, detail, created_at)
               VALUES (?,?,?,?,?)""", (doc_id, check_name, severity, detail[:4000], _now()))


def _b(value: Optional[bool]) -> Optional[int]:
    return None if value is None else (1 if value else 0)


def _unbool(value: Optional[int]) -> Optional[bool]:
    return None if value is None else bool(value)
