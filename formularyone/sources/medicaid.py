"""State Medicaid PDL / formulary ingestion.

There is no national aggregation of Medicaid drug coverage. CMS publishes
utilization and rebate-program product files, but nothing that says "is this drug
covered in this state". Coverage lives in 51 separately-maintained artifacts, most
of them PDFs, published on 51 unrelated schedules at 51 unrelated URL patterns.

So the design here is a *registry*, not a scraper: ``config/medicaid_states.yaml``
describes each state declaratively, and this module turns that description into
plans and documents. Adding a state is pure YAML.

Three source shapes cover essentially every state observed:

``static``
    a URL that does not move (``.../MD-Preferred-Drug-List.pdf``).
``dated``
    a URL template carrying the effective date (``{YYYYMMDD}_UPDL_FINAL.pdf``,
    ``...?{MMDDYYYY}`` cache-busters, ``...-{YYYY}-{MM}-{DD}...``). Probed
    newest-first over a lookback window; the first URL that resolves wins.
``page``
    an index page whose outgoing links are scored for PDL/formulary intent.

**Semantics warning, encoded in :func:`interpret_pdl_status`:** on a PDL,
"preferred" is not "covered". A non-preferred drug is normally still covered,
with prior authorization. Coverage and preference are modelled separately.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import urljoin, urlparse

from ..config import Settings, get_settings, load_yaml
from ..db import Store
from ..geo import state_code_from_any
from ..http import Fetcher, OfflineError
from ..models import (
    FormularyDocument, GeoScope, Plan, PlanDocumentLink, PlanKey, Verification,
    slugify,
)

UTC = timezone.utc

STATIC_CONFIDENCE = 0.90
DATED_CONFIDENCE = 0.88
PAGE_CONFIDENCE_FLOOR = 0.45
PAGE_CONFIDENCE_CEIL = 0.80

# Link-intent scoring for `page` sources. Weights are the strongest single phrase
# match, then adjusted by file-type and plan-year evidence, then penalised for the
# lookalikes that dominate state pharmacy pages (PA forms, criteria, archives).
_POSITIVE = (
    ("preferred drug list", 1.00),
    ("unified pdl", 1.00),
    ("common formulary", 0.95),
    ("contract drugs list", 0.95),
    ("statewide pdl", 0.95),
    ("universal pdl", 0.95),
    ("formulary", 0.85),
    ("drug list", 0.80),
    ("covered drugs", 0.75),
    ("approved ndc", 0.72),
    ("reimbursable drugs", 0.72),
    ("updl", 0.70),
    ("pdl", 0.65),
    ("drug search", 0.40),
)
_NEGATIVE = (
    ("prior authorization form", 0.60),
    ("pa form", 0.50),
    ("request form", 0.50),
    ("criteria", 0.30),
    ("archive", 0.60),
    ("archived", 0.60),
    ("news", 0.35),
    ("provider manual", 0.30),
    ("fee schedule", 0.50),
    ("appeal", 0.40),
    ("faq", 0.30),
)
_EXT_BONUS = {".pdf": 0.20, ".xlsx": 0.25, ".xls": 0.20, ".csv": 0.25, ".zip": 0.10}

_DATE_TOKENS = ("{YYYYMMDD}", "{MMDDYYYY}", "{YYYY}", "{YY}", "{MM}", "{DD}", "{MMDD}")


# ===========================================================================
# PDL semantics
# ===========================================================================
def interpret_pdl_status(label: Optional[str]) -> Dict[str, Optional[bool]]:
    """Translate a PDL status token into coverage vs preference.

    The single most common modelling error in Medicaid formulary work is treating
    a PDL's "non-preferred" as "not covered". It is not: non-preferred drugs are
    normally covered subject to prior authorization. Only an explicit exclusion
    ("not covered", "carve-out", "excluded") means no coverage.

    Returns ``{'preferred', 'covered', 'prior_auth'}`` with ``None`` for unknown.
    """
    token = re.sub(r"\s+", " ", str(label or "").strip().lower())
    if not token:
        return {"preferred": None, "covered": None, "prior_auth": None}
    if any(k in token for k in ("not covered", "non-covered", "noncovered",
                                "excluded", "carve-out", "carve out")):
        return {"preferred": False, "covered": False, "prior_auth": None}
    if any(k in token for k in ("non-preferred", "nonpreferred", "non preferred")):
        # Covered, but gated. This is the case the naive reading gets wrong.
        return {"preferred": False, "covered": True, "prior_auth": True}
    if "preferred" in token or token in {"p", "y", "yes"}:
        return {"preferred": True, "covered": True, "prior_auth": False}
    if any(k in token for k in ("pa required", "prior authorization", "pa)", " pa")):
        return {"preferred": None, "covered": True, "prior_auth": True}
    return {"preferred": None, "covered": None, "prior_auth": None}


# ===========================================================================
# Dated-URL probing
# ===========================================================================
def _quarter_start(value: date) -> date:
    return date(value.year, ((value.month - 1) // 3) * 3 + 1, 1)


def _add_months(value: date, delta: int) -> date:
    month_index = value.year * 12 + (value.month - 1) + delta
    return date(month_index // 12, month_index % 12 + 1, 1)


def candidate_dates(as_of: date, cadence: str, lookback: int) -> List[date]:
    """Newest-first candidate effective dates for a ``dated`` source."""
    cadence = (cadence or "monthly").strip().lower()
    lookback = max(1, int(lookback or 1))
    if cadence == "daily":
        return [as_of - timedelta(days=i) for i in range(lookback)]
    if cadence == "weekly":
        return [as_of - timedelta(days=7 * i) for i in range(lookback)]
    if cadence == "monthly":
        start = date(as_of.year, as_of.month, 1)
        return [_add_months(start, -i) for i in range(lookback)]
    if cadence == "quarterly":
        start = _quarter_start(as_of)
        return [_add_months(start, -3 * i) for i in range(lookback)]
    if cadence == "semiannual":
        start = date(as_of.year, 7 if as_of.month >= 7 else 1, 1)
        return [_add_months(start, -6 * i) for i in range(lookback)]
    if cadence == "annual":
        return [date(as_of.year - i, 1, 1) for i in range(lookback)]
    start = date(as_of.year, as_of.month, 1)
    return [_add_months(start, -i) for i in range(lookback)]


def render_dated_url(template: str, when: date) -> str:
    """Substitute the supported date tokens into a ``dated`` URL template."""
    return (template
            .replace("{YYYYMMDD}", when.strftime("%Y%m%d"))
            .replace("{MMDDYYYY}", when.strftime("%m%d%Y"))
            .replace("{MMDD}", when.strftime("%m%d"))
            .replace("{YYYY}", when.strftime("%Y"))
            .replace("{YY}", when.strftime("%y"))
            .replace("{MM}", when.strftime("%m"))
            .replace("{DD}", when.strftime("%d")))


# ===========================================================================
# Link scoring for `page` sources
# ===========================================================================
def score_link(url: str, anchor_text: str = "", plan_year: Optional[int] = None) -> float:
    """Score a link's PDL/formulary intent in ``0..1``.

    The anchor text carries the intent; the URL carries corroboration. A bare
    ``.pdf`` with no intent words scores near zero, which is what keeps a state
    pharmacy page from dumping fifty prior-auth forms into the document table.
    """
    haystack = f"{anchor_text or ''} {url or ''}".lower()
    path = urlparse(url or "").path.lower()

    base = 0.0
    for phrase, weight in _POSITIVE:
        if phrase in haystack:
            base = max(base, weight)
    if base <= 0.0:
        return 0.0

    score = base
    for ext, bonus in _EXT_BONUS.items():
        if path.endswith(ext):
            score += bonus
            break
    if plan_year and (str(plan_year) in haystack or str(plan_year - 1) in haystack):
        score += 0.08
    for phrase, penalty in _NEGATIVE:
        if phrase in haystack:
            score -= penalty
    return max(0.0, min(1.0, score))


def extract_links(html: str, base_url: str) -> List[Tuple[str, str]]:
    """``[(absolute_url, anchor_text)]`` from an index page. bs4, lxml, then regex."""
    pairs: List[Tuple[str, str]] = []
    try:
        from bs4 import BeautifulSoup  # type: ignore
        try:
            soup = BeautifulSoup(html, "lxml")
        except Exception:
            soup = BeautifulSoup(html, "html.parser")
        for anchor in soup.find_all("a"):
            href = (anchor.get("href") or "").strip()
            if not href or href.startswith(("#", "javascript:", "mailto:")):
                continue
            text = " ".join((anchor.get_text(" ") or "").split())
            pairs.append((urljoin(base_url, href), text))
    except Exception:
        for match in re.finditer(r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>',
                                 html, re.I | re.S):
            href = match.group(1).strip()
            if not href or href.startswith(("#", "javascript:", "mailto:")):
                continue
            text = " ".join(re.sub(r"<[^>]+>", " ", match.group(2)).split())
            pairs.append((urljoin(base_url, href), text))
    return pairs


def guess_kind_from_url(url: str) -> str:
    path = (url or "").split("?", 1)[0].split("#", 1)[0].lower()
    for ext, kind in ((".pdf", "pdf"), (".xlsx", "xlsx"), (".xls", "xlsx"),
                      (".csv", "csv"), (".json", "json"), (".zip", "unknown"),
                      (".htm", "html"), (".html", "html")):
        if path.endswith(ext):
            return kind
    return "html" if path.endswith("/") else "unknown"


# ===========================================================================
# MedicaidSource
# ===========================================================================
class MedicaidSource:
    """Turns ``config/medicaid_states.yaml`` into Medicaid plans and documents."""

    source_system = "medicaid_registry"
    registry_file = "medicaid_states.yaml"

    def __init__(self, store: Store, fetcher: Fetcher,
                 settings: Optional[Settings] = None) -> None:
        self.store = store
        self.fetcher = fetcher
        self.s = settings or getattr(fetcher, "s", None) or get_settings()
        # Overridable so `dated` probing is deterministic in tests and reproducible
        # in backfills ("what would we have resolved on 2026-04-15?").
        self.as_of: date = date.today()
        self._registry: Optional[Dict[str, Any]] = None

    # -- registry -----------------------------------------------------------
    def _load_registry(self) -> Dict[str, Any]:
        if self._registry is None:
            self._registry = load_yaml(self.registry_file) or {}
        return self._registry

    def states(self) -> List[Dict[str, Any]]:
        """Parsed ``config/medicaid_states.yaml`` with defaults folded in."""
        registry = self._load_registry()
        defaults = registry.get("defaults") or {}
        out: List[Dict[str, Any]] = []
        for raw in (registry.get("states") or []):
            if not isinstance(raw, dict):
                continue
            entry = dict(raw)
            code = state_code_from_any(entry.get("state"))
            if not code:
                continue
            entry["state"] = code
            entry.setdefault("program", "Medicaid Pharmacy Program")
            entry.setdefault("program_code",
                             slugify(entry["program"]).replace("-", "_").upper() or "FFS")
            entry.setdefault("pdl_scope", "statewide")
            entry.setdefault("payer_name", f"{code} Medicaid")
            entry.setdefault("plan_name", f"{code} {entry['program']}")
            entry.setdefault("format", defaults.get("format", ["pdf"]))
            entry.setdefault("notes", None)
            sources = []
            for src in (entry.get("sources") or []):
                if not isinstance(src, dict) or not src.get("type"):
                    continue
                src = dict(src)
                src["type"] = str(src["type"]).strip().lower()
                src.setdefault("role", "pdl")
                src.setdefault("lookback", defaults.get("lookback", 8))
                src.setdefault("max_links", defaults.get("page_max_links", 6))
                src.setdefault("min_score", defaults.get("min_link_score", 0.35))
                sources.append(src)
            entry["sources"] = sources
            out.append(entry)
        return out

    def _select(self, states: Optional[Sequence[str]]) -> List[Dict[str, Any]]:
        entries = self.states()
        if not states:
            return entries
        wanted = {state_code_from_any(s) for s in states} - {None}
        return [e for e in entries if e["state"] in wanted]

    # -- plans --------------------------------------------------------------
    def _plan_for(self, entry: Dict[str, Any], plan_year: int) -> Plan:
        state = entry["state"]
        key = PlanKey(
            lob="medicaid",
            plan_year=plan_year,
            state_code=state,
            medicaid_program=entry["program_code"],
            mco_id=entry.get("mco_id"),
        )
        payer_id = entry.get("payer_id") or slugify(
            entry.get("mco_id") or f"{state}-medicaid") or f"{state.lower()}-medicaid"
        return Plan(
            key=key,
            payer_id=payer_id,
            payer_name=entry["payer_name"],
            plan_name=entry["plan_name"],
            plan_type=entry["pdl_scope"].upper(),
            geo=[GeoScope(state_code=state)],
            source="medicaid_registry",
            source_detail=f"medicaid_states.yaml:{state}:{entry['program_code']}",
            attrs={
                "program": entry["program"],
                "program_code": entry["program_code"],
                "pdl_scope": entry["pdl_scope"],
                "mco_id": entry.get("mco_id"),
                "formats": entry.get("format"),
                "notes": entry.get("notes"),
                "source_count": len(entry.get("sources") or []),
                "preferred_is_not_covered": True,
            },
        )

    def build_plans(self, plan_year: int,
                    states: Optional[List[str]] = None) -> Dict[str, Any]:
        """Create one :class:`Plan` per ``(state, program[, mco])`` with ``lob='medicaid'``."""
        entries = self._select(states)
        plans = [self._plan_for(entry, plan_year) for entry in entries]
        if plans:
            self.store.upsert_plans(plans)
        return {
            "plans": len(plans),
            "states": sorted({p.key.state_code for p in plans if p.key.state_code}),
            "plan_uids": [p.uid() for p in plans],
            "by_scope": {
                scope: sum(1 for e in entries if e["pdl_scope"] == scope)
                for scope in sorted({e["pdl_scope"] for e in entries})
            },
        }

    def plan_uids_for_state(self, state: str, plan_year: int) -> List[str]:
        rows = self.store.query(
            "SELECT plan_uid FROM plans WHERE lob=? AND state_code=? AND plan_year=?",
            ("medicaid", state, plan_year))
        return [r["plan_uid"] for r in rows]

    # -- documents ----------------------------------------------------------
    def _probe(self, url: str) -> Tuple[bool, Optional[int], Optional[str]]:
        """Cheap existence check. Offline with no fixture is a miss, not an error."""
        try:
            resp = self.fetcher.get(url, max_bytes=1 << 20)
        except OfflineError:
            return False, None, "offline_no_fixture"
        except Exception as exc:  # pragma: no cover - defensive
            return False, None, f"{type(exc).__name__}: {exc}"
        if resp.error:
            return False, resp.status or None, resp.error
        return bool(resp.ok), resp.status, None

    def _register(self, url: str, plan_year: int, entry: Dict[str, Any],
                  src: Dict[str, Any], effective: Optional[date] = None,
                  title: Optional[str] = None) -> Optional[str]:
        url = (url or "").strip()
        if not url.lower().startswith(("http://", "https://")):
            return None
        payer_id = entry.get("payer_id") or slugify(
            entry.get("mco_id") or f"{entry['state']}-medicaid")
        role = str(src.get("role") or "pdl")
        doc = FormularyDocument(
            doc_id=FormularyDocument.id_for_url(url),
            url=url,
            kind=guess_kind_from_url(url),  # type: ignore[arg-type]
            payer_id=payer_id,
            plan_year=plan_year,
            title=title or f"{entry['state']} {entry['program']} {role}",
            effective_date=effective,
        )
        self.store.upsert_document(doc)
        return doc.doc_id

    def _link_all(self, plan_uids: Sequence[str], doc_id: str, method: str,
                  confidence: float, reasons: Sequence[str]) -> int:
        for uid in plan_uids:
            self.store.link_plan_document(PlanDocumentLink(
                plan_uid=uid,
                doc_id=doc_id,
                method=method,  # type: ignore[arg-type]
                confidence=confidence,
                verification=Verification(
                    verified=confidence >= 0.7,
                    confidence=confidence,
                    signals={"registry": 1.0},
                    reasons=list(reasons),
                ),
                is_primary=True,
                discovered_at=datetime.now(UTC),
            ))
        return len(plan_uids)

    def resolve_documents(self, plan_year: int,
                          states: Optional[List[str]] = None) -> Dict[str, Any]:
        """Turn each state's configured sources into linked :class:`FormularyDocument` rows.

        ``static`` and ``dated`` hits are ``method='structured_source'`` (the URL came
        out of a curated registry); ``page`` hits are ``method='site_crawl'`` with a
        confidence scaled from the link score, because a scored link is a guess.
        """
        entries = self._select(states)
        stats: Dict[str, Any] = {
            "states": len(entries), "documents": 0, "links": 0,
            "resolved": {}, "misses": [], "warnings": [],
            "by_type": {"static": 0, "dated": 0, "page": 0},
        }
        for entry in entries:
            state = entry["state"]
            plan_uids = self.plan_uids_for_state(state, plan_year)
            if not plan_uids:
                self.build_plans(plan_year, [state])
                plan_uids = self.plan_uids_for_state(state, plan_year)
            resolved: List[Dict[str, Any]] = []

            for src in entry.get("sources") or []:
                stype = src["type"]
                if stype == "static":
                    resolved.extend(self._resolve_static(entry, src, plan_year, plan_uids, stats))
                elif stype == "dated":
                    resolved.extend(self._resolve_dated(entry, src, plan_year, plan_uids, stats))
                elif stype == "page":
                    resolved.extend(self._resolve_page(entry, src, plan_year, plan_uids, stats))
                else:
                    stats["warnings"].append(f"{state}: unknown source type {stype!r}")
            stats["resolved"][state] = resolved
        return stats

    # -- per-type resolvers -------------------------------------------------
    def _resolve_static(self, entry, src, plan_year, plan_uids, stats) -> List[Dict[str, Any]]:
        url = src.get("url")
        if not url:
            stats["warnings"].append(f"{entry['state']}: static source without url")
            return []
        doc_id = self._register(url, plan_year, entry, src)
        if not doc_id:
            return []
        stats["documents"] += 1
        stats["by_type"]["static"] += 1
        stats["links"] += self._link_all(
            plan_uids, doc_id, "structured_source", STATIC_CONFIDENCE,
            [f"registry static source {src.get('name')}"])
        return [{"url": url, "type": "static", "doc_id": doc_id,
                 "role": src.get("role"), "name": src.get("name"),
                 "confidence": STATIC_CONFIDENCE}]

    def _resolve_dated(self, entry, src, plan_year, plan_uids, stats) -> List[Dict[str, Any]]:
        template = src.get("url_template") or src.get("url")
        if not template:
            stats["warnings"].append(f"{entry['state']}: dated source without url_template")
            return []
        if not any(token in template for token in _DATE_TOKENS):
            stats["warnings"].append(
                f"{entry['state']}: dated source {src.get('name')} has no date token")
        tried: List[str] = []
        for when in candidate_dates(self.as_of, src.get("cadence", "monthly"),
                                    src.get("lookback", 8)):
            url = render_dated_url(template, when)
            if url in tried:
                continue
            tried.append(url)
            hit, status, err = self._probe(url)
            if not hit:
                continue
            doc_id = self._register(url, plan_year, entry, src, effective=when)
            if not doc_id:
                continue
            stats["documents"] += 1
            stats["by_type"]["dated"] += 1
            stats["links"] += self._link_all(
                plan_uids, doc_id, "structured_source", DATED_CONFIDENCE,
                [f"registry dated source {src.get('name')} @ {when.isoformat()}"])
            return [{"url": url, "type": "dated", "doc_id": doc_id,
                     "role": src.get("role"), "name": src.get("name"),
                     "effective_date": when.isoformat(), "attempts": len(tried),
                     "confidence": DATED_CONFIDENCE}]
        stats["misses"].append({
            "state": entry["state"], "type": "dated", "name": src.get("name"),
            "template": template, "attempts": len(tried),
            "reason": "no candidate date resolved within lookback",
        })
        return []

    def _resolve_page(self, entry, src, plan_year, plan_uids, stats) -> List[Dict[str, Any]]:
        url = src.get("url")
        if not url:
            stats["warnings"].append(f"{entry['state']}: page source without url")
            return []
        try:
            resp = self.fetcher.get(url)
        except OfflineError:
            stats["misses"].append({"state": entry["state"], "type": "page",
                                    "name": src.get("name"), "url": url,
                                    "reason": "offline_no_fixture"})
            return []
        except Exception as exc:  # pragma: no cover - defensive
            stats["misses"].append({"state": entry["state"], "type": "page",
                                    "name": src.get("name"), "url": url,
                                    "reason": f"{type(exc).__name__}: {exc}"})
            return []
        if not resp.ok:
            stats["misses"].append({"state": entry["state"], "type": "page",
                                    "name": src.get("name"), "url": url,
                                    "reason": f"http_{resp.status}"})
            return []

        min_score = float(src.get("min_score", 0.35))
        max_links = int(src.get("max_links", 6))
        scored = []
        for link_url, anchor in extract_links(resp.text, resp.final_url or url):
            score = score_link(link_url, anchor, plan_year)
            if score >= min_score:
                scored.append((score, link_url, anchor))
        scored.sort(key=lambda t: (-t[0], t[1]))

        out: List[Dict[str, Any]] = []
        seen: set = set()
        for score, link_url, anchor in scored:
            if link_url in seen:
                continue
            seen.add(link_url)
            if len(out) >= max_links:
                break
            doc_id = self._register(link_url, plan_year, entry, src,
                                    title=f"{entry['state']} {entry['program']}: "
                                          f"{anchor or src.get('role')}")
            if not doc_id:
                continue
            confidence = min(PAGE_CONFIDENCE_CEIL,
                             PAGE_CONFIDENCE_FLOOR + score * 0.35)
            stats["documents"] += 1
            stats["by_type"]["page"] += 1
            stats["links"] += self._link_all(
                plan_uids, doc_id, "site_crawl", confidence,
                [f"index page {url}", f"anchor={anchor[:80]}", f"score={score:.2f}"])
            out.append({"url": link_url, "type": "page", "doc_id": doc_id,
                        "role": src.get("role"), "name": src.get("name"),
                        "anchor_text": anchor, "score": round(score, 3),
                        "confidence": round(confidence, 3)})
        if not out:
            stats["misses"].append({"state": entry["state"], "type": "page",
                                    "name": src.get("name"), "url": url,
                                    "reason": "no link scored above threshold"})
        return out

    # -- reporting ----------------------------------------------------------
    def coverage_report(self, plan_year: int) -> Dict[str, Any]:
        """What the registry covers, and how - the honest version of "we have Medicaid"."""
        entries = self.states()
        return {
            "plan_year": plan_year,
            "states_in_registry": sorted({e["state"] for e in entries}),
            "states_missing": sorted(set(_ALL_STATES) - {e["state"] for e in entries}),
            "by_scope": {
                scope: sorted(e["state"] for e in entries if e["pdl_scope"] == scope)
                for scope in sorted({e["pdl_scope"] for e in entries})
            },
            "formats": sorted({fmt for e in entries for fmt in (e.get("format") or [])}),
            "caveats": [
                "No national aggregation of Medicaid coverage status exists.",
                "'Preferred' is not 'covered': non-preferred drugs are normally "
                "covered with prior authorization.",
                "MCO-scoped entries bind only that MCO; the state's FFS PDL may differ.",
            ],
        }


_ALL_STATES = (
    "AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS "
    "MO MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY"
).split()
