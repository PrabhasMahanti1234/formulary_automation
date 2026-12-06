"""RxNorm normalization: a local dictionary with ingredient blocking, plus a
rate-limited RxNav REST fallback for the names the local dictionary misses.

Two complementary resolution paths:

* :class:`RxNormIndex` -- a purely local, in-memory dictionary built from
  either the no-license "Current Prescribable Content" RRF release
  (:meth:`RxNormIndex.from_rrf`) or a simple three-column CSV
  (:meth:`RxNormIndex.from_csv`). Exact matches are O(1) hash lookups; fuzzy
  matches are blocked on the first ingredient token (see
  :func:`formularyone.normalize.drug_strings.blocking_key`) before
  ``rapidfuzz`` ever runs. Never scan the whole dictionary -- a full scan is
  measured at ~58 ms/query over 48k candidates (17 q/s); blocking first is
  ~0.07 ms/query (14,807 q/s), roughly a 7,700x speedup, because a formulary
  drug and its RxNorm concept always share the same leading ingredient word.
* :class:`RxNavClient` -- the public REST API at ``rxnav.nlm.nih.gov``. No API
  key, but the terms cap callers at 20 requests/second/IP and ask for 12-24h
  caching, so this is a fallback for the names the local dictionary cannot
  resolve, never the bulk path (5,000,000 lookups at 20 rps would take ~69
  hours).

:class:`DrugNormalizer` ties both to the store: every distinct raw drug
string is resolved exactly once (cache -> local index -> RxNav) and the
result is written back to ``drug_string_cache`` so a second formulary that
spells the same drug the same way never pays for resolution again.
"""
from __future__ import annotations

import csv
import json
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Union

from rapidfuzz import fuzz, process

from ..config import Settings, get_settings
from ..models import DrugRecord, sha256_text
from .drug_strings import blocking_key, blocking_keys, normalize_drug_string

__all__ = [
    "RXNCONSO_COLUMNS", "RXNSAT_COLUMNS", "RxNormIndex", "RxNavClient",
    "DrugNormalizer",
]

# ---------------------------------------------------------------------------
# RRF column layout (UMLS Rich Release Format), documented so the positional
# indexing below is auditable rather than magic numbers scattered through the
# parser. This is the standard RXNCONSO.RRF layout used by every UMLS/RxNorm
# release, including the no-license "Current Prescribable Content" subset.
# ---------------------------------------------------------------------------
RXNCONSO_COLUMNS: List[str] = [
    "RXCUI", "LAT", "TS", "LUI", "STT", "SUI", "ISPREF", "RXAUI", "SAUI",
    "SCUI", "SDUI", "SAB", "TTY", "CODE", "STR", "SRL", "SUPPRESS", "CVF",
]

#: RXNSAT.RRF carries per-concept attributes (AVAILABLE_STRENGTH and friends).
RXNSAT_COLUMNS: List[str] = [
    "RXCUI", "LUI", "SUI", "RXAUI", "STYPE", "CODE", "ATUI", "SATUI", "ATN",
    "SAB", "ATV", "SUPPRESS", "CVF",
]

# Lower number = a stronger claim about what was actually matched. An SCD/SBD
# (a full drug: ingredient + strength + form) beats a bare ingredient (IN).
_TTY_PRIORITY: Dict[str, int] = {
    "SCD": 0, "SBD": 0, "SCDG": 1, "SBDG": 1, "BN": 2, "IN": 3,
}


def _tty_rank(tty: Optional[str]) -> int:
    return _TTY_PRIORITY.get((tty or "").upper(), 9)


# ---------------------------------------------------------------------------
# RxNormIndex
# ---------------------------------------------------------------------------
class RxNormIndex:
    """Local drug-name dictionary with ingredient-blocked fuzzy matching.

    Two lookups are supported: an O(1) exact match on the canonical
    normalized string (:meth:`lookup_exact`), and a blocked fuzzy match
    (:meth:`lookup_fuzzy`) that only ever scores the candidates sharing the
    query's leading ingredient token. :meth:`resolve` cascades from raw
    string, through both lookups, to giving up.
    """

    def __init__(self) -> None:
        self._exact: Dict[str, Dict[str, Any]] = {}
        self._blocks: Dict[str, List[Dict[str, Any]]] = {}
        self._entries: List[Dict[str, Any]] = []
        self.attrs_by_rxcui: Dict[str, Dict[str, str]] = {}
        #: candidates actually scored by the most recent lookup_fuzzy() call --
        #: the number a test asserts is small, proving blocking happened.
        self.last_candidate_count: int = 0

    # -- construction ---------------------------------------------------
    @classmethod
    def from_csv(cls, path: Union[str, Path]) -> "RxNormIndex":
        """Build from a simple ``rxcui,tty,name`` CSV (a header row is
        expected; any extra columns are ignored)."""
        idx = cls()
        with open(path, "r", newline="", encoding="utf-8-sig") as fh:
            reader = csv.DictReader(fh)
            for row in reader:
                rxcui = (row.get("rxcui") or "").strip()
                tty = (row.get("tty") or "").strip().upper()
                name = (row.get("name") or "").strip()
                if not rxcui or not name:
                    continue
                idx._add(rxcui, tty, name)
        return idx

    @classmethod
    def from_rrf(cls, rxnconso_path: Union[str, Path],
                 rxnsat_path: Optional[Union[str, Path]] = None,
                 ttys: Sequence[str] = ("SBD", "SCD", "BN", "IN", "SCDG", "SBDG")
                 ) -> "RxNormIndex":
        """Build from a header-less, pipe-delimited RXNCONSO.RRF, filtered to
        ``SAB='RXNORM'`` and the given TTYs. ``rxnsat_path`` optionally loads
        ``AVAILABLE_STRENGTH`` (and other) attributes keyed by RXCUI."""
        idx = cls()
        wanted = {t.upper() for t in ttys}
        rxcui_i = RXNCONSO_COLUMNS.index("RXCUI")
        sab_i = RXNCONSO_COLUMNS.index("SAB")
        tty_i = RXNCONSO_COLUMNS.index("TTY")
        str_i = RXNCONSO_COLUMNS.index("STR")
        needed = max(rxcui_i, sab_i, tty_i, str_i)
        with open(rxnconso_path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if not line.strip():
                    continue
                parts = line.rstrip("\n").split("|")
                if len(parts) <= needed or parts[sab_i] != "RXNORM":
                    continue
                tty = parts[tty_i].strip().upper()
                if tty not in wanted:
                    continue
                rxcui = parts[rxcui_i].strip()
                name = parts[str_i].strip()
                if not rxcui or not name:
                    continue
                idx._add(rxcui, tty, name)
        if rxnsat_path:
            idx._load_attrs(rxnsat_path)
        return idx

    def _load_attrs(self, rxnsat_path: Union[str, Path]) -> None:
        try:
            rxcui_i = RXNSAT_COLUMNS.index("RXCUI")
            atn_i = RXNSAT_COLUMNS.index("ATN")
            atv_i = RXNSAT_COLUMNS.index("ATV")
        except ValueError:  # pragma: no cover - defensive
            return
        needed = max(rxcui_i, atn_i, atv_i)
        attrs: Dict[str, Dict[str, str]] = {}
        try:
            with open(rxnsat_path, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    parts = line.rstrip("\n").split("|")
                    if len(parts) <= needed:
                        continue
                    if parts[atn_i] != "AVAILABLE_STRENGTH":
                        continue
                    attrs.setdefault(parts[rxcui_i], {})["AVAILABLE_STRENGTH"] = parts[atv_i]
        except OSError:  # pragma: no cover - optional file
            return
        self.attrs_by_rxcui = attrs

    def _add(self, rxcui: str, tty: str, name: str) -> None:
        normalized = normalize_drug_string(name)
        if not normalized:
            return
        entry = {"rxcui": rxcui, "tty": tty, "name": name, "normalized": normalized}
        self._entries.append(entry)
        existing = self._exact.get(normalized)
        if existing is None or _tty_rank(tty) < _tty_rank(existing["tty"]):
            self._exact[normalized] = entry
        for key in (blocking_keys(normalized) or [""]):
            self._blocks.setdefault(key, []).append(entry)

    # -- lookups ----------------------------------------------------------
    def lookup_exact(self, normalized: str) -> Optional[Dict[str, Any]]:
        entry = self._exact.get(normalized)
        if not entry:
            return None
        return {"rxcui": entry["rxcui"], "rxnorm_tty": entry["tty"],
                "rxnorm_name": entry["name"], "score": 100.0}

    def lookup_fuzzy(self, normalized: str, min_score: float = 90.0
                      ) -> Optional[Dict[str, Any]]:
        key = blocking_key(normalized)
        candidates = self._blocks.get(key, [])
        self.last_candidate_count = len(candidates)
        if not candidates:
            return None
        choices = [c["normalized"] for c in candidates]
        match = process.extractOne(normalized, choices, scorer=fuzz.token_sort_ratio)
        if not match:
            return None
        _, score, choice_idx = match
        if score < min_score:
            return None
        entry = candidates[choice_idx]
        return {"rxcui": entry["rxcui"], "rxnorm_tty": entry["tty"],
                "rxnorm_name": entry["name"], "score": float(score)}

    def resolve(self, raw: str) -> Dict[str, Any]:
        """Cascade: exact normalized string -> blocked fuzzy -> give up."""
        normalized = normalize_drug_string(raw)
        hit = self.lookup_exact(normalized)
        if hit:
            return {"rxcui": hit["rxcui"], "rxnorm_tty": hit["rxnorm_tty"],
                    "rxnorm_name": hit["rxnorm_name"], "method": "exact",
                    "score": hit["score"]}
        hit = self.lookup_fuzzy(normalized, min_score=90.0)
        if hit:
            return {"rxcui": hit["rxcui"], "rxnorm_tty": hit["rxnorm_tty"],
                    "rxnorm_name": hit["rxnorm_name"], "method": "fuzzy",
                    "score": hit["score"]}
        return {"rxcui": None, "rxnorm_tty": None, "rxnorm_name": None,
                "method": "none", "score": None}

    def __len__(self) -> int:
        return len(self._entries)


# ---------------------------------------------------------------------------
# RxNavClient
# ---------------------------------------------------------------------------
class _RateLimiter:
    """Simple blocking rate limiter: at most ``rps`` calls/second."""

    def __init__(self, rps: float) -> None:
        self.min_interval = 1.0 / rps if rps > 0 else 0.0
        self._lock = threading.Lock()
        self._last = 0.0

    def wait(self) -> None:
        if self.min_interval <= 0:
            return
        with self._lock:
            now = time.monotonic()
            delay = self._last + self.min_interval - now
            if delay > 0:
                time.sleep(delay)
                now = time.monotonic()
            self._last = now


class RxNavClient:
    """Rate-limited RxNav REST fallback with an on-disk JSON cache.

    Stays comfortably under the published 20 requests/second/IP cap
    (``settings.rxnorm_api_rps``, default 15) and caches every response under
    ``settings.data_dir/rxnav_cache`` so a re-run never re-issues a request
    for a term already looked up.
    """

    def __init__(self, fetcher: Any = None, settings: Optional[Settings] = None) -> None:
        self.s = settings or get_settings()
        if fetcher is None:
            from ..http import Fetcher
            fetcher = Fetcher(self.s)
        self.fetcher = fetcher
        self.base = self.s.rxnorm_api_base.rstrip("/")
        self._limiter = _RateLimiter(self.s.rxnorm_api_rps)
        self.cache_dir = Path(self.s.data_dir) / "rxnav_cache"
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    # -- plumbing -----------------------------------------------------------
    def _cache_path(self, url: str) -> Path:
        return self.cache_dir / f"{sha256_text(url)}.json"

    def _get_json(self, url: str) -> Optional[Dict[str, Any]]:
        cache_file = self._cache_path(url)
        if cache_file.exists():
            try:
                return json.loads(cache_file.read_text(encoding="utf-8"))
            except Exception:
                pass
        self._limiter.wait()
        resp = self.fetcher.get(url)
        if not resp.ok:
            return None
        try:
            payload = json.loads(resp.text)
        except Exception:
            return None
        try:
            cache_file.write_text(json.dumps(payload), encoding="utf-8")
        except OSError:  # pragma: no cover - best effort
            pass
        return payload

    # -- endpoints ------------------------------------------------------
    def find_rxcui(self, term: str) -> Optional[Dict[str, Any]]:
        """``/rxcui?name=<term>&search=2`` -- exact/normalized lookup."""
        url = f"{self.base}/rxcui?name={_urlenc(term)}&search=2"
        payload = self._get_json(url)
        if not payload:
            return None
        ids = ((payload.get("idGroup") or {}).get("rxnormId")) or []
        if not ids:
            return None
        return {"rxcui": ids[0], "name": term, "tty": None}

    def approximate(self, term: str, max_entries: int = 5) -> List[Dict[str, Any]]:
        """``/approximateTerm.json`` -- fuzzy, active concepts only.

        ``rank=1`` is the best-match group; multiple candidates routinely
        share it, so every candidate is returned in ranked order rather than
        assuming a single winner.
        """
        url = (f"{self.base}/approximateTerm.json?term={_urlenc(term)}"
               f"&maxEntries={int(max_entries)}&option=1")
        payload = self._get_json(url)
        if not payload:
            return []
        candidates = ((payload.get("approximateGroup") or {}).get("candidate")) or []
        out = []
        for c in candidates:
            rxcui = c.get("rxcui")
            if not rxcui:
                continue
            out.append({
                "rxcui": rxcui,
                "score": float(c.get("score") or 0.0),
                "rank": int(c.get("rank") or 0),
                "name": c.get("name"),
                "tty": None,
            })
        return out

    def history_status(self, rxcui: str) -> Optional[Dict[str, Any]]:
        """``/rxcui/{rxcui}/historystatus.json`` -- retired/remapped status."""
        url = f"{self.base}/rxcui/{rxcui}/historystatus.json"
        payload = self._get_json(url)
        if not payload:
            return None
        return (payload.get("rxcuiStatusHistory") or {}) or None


def _urlenc(term: str) -> str:
    from urllib.parse import quote
    return quote(str(term or ""))


# ---------------------------------------------------------------------------
# DrugNormalizer
# ---------------------------------------------------------------------------
def _name_hash(raw: str) -> str:
    return sha256_text(raw or "")


class DrugNormalizer:
    """Ties :class:`RxNormIndex` / :class:`RxNavClient` to the store's
    ``drug_string_cache`` so every distinct raw drug string is resolved
    exactly once, no matter how many formulary rows spell it the same way.
    """

    def __init__(self, store: Any, index: Optional[RxNormIndex] = None,
                 rxnav: Optional[RxNavClient] = None,
                 settings: Optional[Settings] = None) -> None:
        self.store = store
        self.index = index
        self.rxnav = rxnav
        self.settings = settings or get_settings()

    # -- shared resolution --------------------------------------------------
    def _resolve_one(self, raw: str, cached: Optional[Dict[str, Any]],
                      use_api: bool) -> Dict[str, Any]:
        normalized = normalize_drug_string(raw)
        if cached is not None:
            return {
                "drug_name_norm": cached.get("drug_name_norm") or normalized,
                "rxcui": cached.get("rxcui"),
                "rxnorm_tty": cached.get("rxnorm_tty"),
                "rxnorm_name": cached.get("rxnorm_name"),
                "match_method": cached.get("method"),
                "match_score": cached.get("score"),
            }

        outcome: Dict[str, Any] = {"rxcui": None, "rxnorm_tty": None,
                                   "rxnorm_name": None, "method": "none",
                                   "score": None}
        if self.index is not None:
            outcome = self.index.resolve(raw)

        if not outcome.get("rxcui") and use_api and self.rxnav is not None:
            hit = self.rxnav.find_rxcui(normalized)
            if hit and hit.get("rxcui"):
                outcome = {"rxcui": hit["rxcui"], "rxnorm_tty": hit.get("tty"),
                          "rxnorm_name": hit.get("name") or normalized,
                          "method": "api_exact", "score": 100.0}
            else:
                candidates = self.rxnav.approximate(normalized, max_entries=5)
                best = candidates[0] if candidates else None
                if best and best.get("rxcui"):
                    outcome = {"rxcui": best["rxcui"], "rxnorm_tty": best.get("tty"),
                              "rxnorm_name": best.get("name") or normalized,
                              "method": "api_fuzzy",
                              "score": float(best.get("score") or 0.0)}

        return {
            "drug_name_norm": normalized,
            "rxcui": outcome.get("rxcui"),
            "rxnorm_tty": outcome.get("rxnorm_tty"),
            "rxnorm_name": outcome.get("rxnorm_name"),
            "match_method": outcome.get("method"),
            "match_score": outcome.get("score"),
        }

    # -- in-memory path -------------------------------------------------
    def normalize_records(self, records: List[DrugRecord]) -> List[DrugRecord]:
        """Normalize a list of :class:`DrugRecord` without touching the DB
        beyond the shared string cache. Returns a *new* list; records are
        never mutated in place."""
        raws = [r.drug_name_raw or "" for r in records]
        hashes = [_name_hash(r) for r in raws]
        cached_map: Dict[str, Dict[str, Any]] = {}
        if self.store is not None:
            cached_map = self.store.get_cached_drug_strings(list(set(hashes)))

        use_api = self.rxnav is not None
        resolved: Dict[str, Dict[str, Any]] = {}
        cache_writes: List[Dict[str, Any]] = []
        for raw, h in zip(raws, hashes):
            if h in resolved:
                continue
            cached = cached_map.get(h)
            res = self._resolve_one(raw, cached, use_api)
            resolved[h] = res
            if cached is None:
                cache_writes.append({
                    "name_hash": h, "drug_name_raw": raw,
                    "drug_name_norm": res["drug_name_norm"], "rxcui": res["rxcui"],
                    "rxnorm_tty": res["rxnorm_tty"], "rxnorm_name": res["rxnorm_name"],
                    "method": res["match_method"], "score": res["match_score"],
                })

        if cache_writes and self.store is not None:
            self.store.put_cached_drug_strings(cache_writes)

        return [rec.model_copy(update=resolved[h]) for rec, h in zip(records, hashes)]

    # -- store-driven path -----------------------------------------------
    def normalize_store(self, formulary_key: Optional[str] = None,
                         limit: Optional[int] = None,
                         use_api: bool = False) -> Dict[str, Any]:
        """Resolve every distinct unresolved ``drug_name_raw`` in
        ``drug_records`` (optionally scoped to one formulary), dedupe through
        ``drug_string_cache``, and write the result back to both."""
        where = "rxcui IS NULL AND drug_name_raw IS NOT NULL AND drug_name_raw != ''"
        params: List[Any] = []
        if formulary_key:
            where += " AND formulary_key = ?"
            params.append(formulary_key)
        sql = f"SELECT DISTINCT drug_name_raw FROM drug_records WHERE {where}"
        if limit:
            sql += " LIMIT ?"
            params.append(int(limit))
        rows = self.store.query(sql, params)
        raw_names = [r["drug_name_raw"] for r in rows if r.get("drug_name_raw")]

        stats = {"distinct_names": len(raw_names), "resolved_exact": 0,
                 "resolved_fuzzy": 0, "unresolved": 0, "records_updated": 0}
        if not raw_names:
            return stats

        hashes = {name: _name_hash(name) for name in raw_names}
        cached_map = self.store.get_cached_drug_strings(list(set(hashes.values())))

        use_api_effective = bool(use_api and self.rxnav is not None)
        resolved_by_name: Dict[str, Dict[str, Any]] = {}
        cache_writes: List[Dict[str, Any]] = []
        for name in raw_names:
            h = hashes[name]
            cached = cached_map.get(h)
            res = self._resolve_one(name, cached, use_api_effective)
            resolved_by_name[name] = res
            if cached is None:
                cache_writes.append({
                    "name_hash": h, "drug_name_raw": name,
                    "drug_name_norm": res["drug_name_norm"], "rxcui": res["rxcui"],
                    "rxnorm_tty": res["rxnorm_tty"], "rxnorm_name": res["rxnorm_name"],
                    "method": res["match_method"], "score": res["match_score"],
                })
            method = res["match_method"]
            if method in ("exact", "api_exact"):
                stats["resolved_exact"] += 1
            elif method in ("fuzzy", "api_fuzzy"):
                stats["resolved_fuzzy"] += 1
            else:
                stats["unresolved"] += 1

        if cache_writes:
            self.store.put_cached_drug_strings(cache_writes)

        count_where = "rxcui IS NULL"
        count_params: List[Any] = []
        if formulary_key:
            count_where += " AND formulary_key = ?"
            count_params.append(formulary_key)
        marks = ",".join("?" for _ in raw_names)
        count_rows = self.store.query(
            f"SELECT COUNT(*) AS n FROM drug_records WHERE {count_where} "
            f"AND drug_name_raw IN ({marks})",
            count_params + raw_names)
        stats["records_updated"] = count_rows[0]["n"] if count_rows else 0

        update_sql = ("UPDATE drug_records SET drug_name_norm=?, rxcui=?, "
                      "rxnorm_tty=?, rxnorm_name=?, match_method=?, match_score=? "
                      "WHERE drug_name_raw=? AND rxcui IS NULL")
        if formulary_key:
            update_sql += " AND formulary_key=?"
        update_rows = []
        for name in raw_names:
            res = resolved_by_name[name]
            row = [res["drug_name_norm"], res["rxcui"], res["rxnorm_tty"],
                   res["rxnorm_name"], res["match_method"], res["match_score"], name]
            if formulary_key:
                row.append(formulary_key)
            update_rows.append(row)
        self.store.executemany(update_sql, update_rows)

        return stats
