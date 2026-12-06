"""Payer + ZIP -> every plan that payer offers there.

This is the question the whole tool exists to answer, so it lives in one
place instead of being spread across the CLI script.

The ground truth is CMS's Medicare Plan *Landscape* file: one row per plan
per county it is sold in (per state for a stand-alone PDP). The payer's own
website is never asked "which plans exist" -- a site's plan finder paginates,
lazy-loads, hides SNPs behind a tab and features one "recommended" plan, so
treating it as the roster is how a 30-plan county came back as one plan. The
site is asked only for each known plan's *document*.

Three failure modes this module is written against, all found in the real
shipped database:

* **Counties collapsed onto one row.** ``plan_geo`` is keyed
  (plan, state, county_fips); the Landscape names counties but codes none, the
  name -> FIPS crosswalk held 4 counties, so every county of a plan wrote ''
  and overwrote the previous one. 5,979 plans ended up with 6,802 geo rows and
  9 distinct counties nationally. :func:`roster_geo_health` detects that and
  :func:`load_roster` re-ingests instead of trusting it.
* **PDPs dropped at county level.** A PDP row says "All Counties"; a
  county-level join on FIPS never matched it, so the moment a county returned
  any MA plan, every stand-alone drug plan in the state vanished.
* **ZIP -> county unresolved.** With a 4-row crosswalk and the fallback APIs
  unreachable, the run silently became state-wide or payer-wide. The bundled
  crosswalk (``formularyone/geodata``) now answers offline.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .geo import STATE_CODE_TO_NAME, get_geo, norm_county

#: Below this many distinct real county FIPS codes a national plan-year's
#: geography is not a Landscape ingest, it is the collapsed-rows bug. A real
#: national Landscape covers ~3,100 counties; even a single-state test load
#: covers dozens.
MIN_HEALTHY_COUNTIES = 40
#: ...and only judged once there are enough plans for the count to mean it.
MIN_PLANS_TO_JUDGE = 300


@dataclass
class AreaGeo:
    """Where a ZIP is, with every county it touches."""
    zip5: Optional[str] = None
    city: Optional[str] = None
    state_code: Optional[str] = None
    counties: List[Tuple[str, str]] = field(default_factory=list)  # (fips, name)
    source: str = "none"

    @property
    def county_fips(self) -> Optional[str]:
        return self.counties[0][0] if self.counties else None

    @property
    def county_name(self) -> Optional[str]:
        return self.counties[0][1] if self.counties else None

    @property
    def state_name(self) -> Optional[str]:
        return STATE_CODE_TO_NAME.get(self.state_code or "")

    def as_dict(self) -> Dict[str, Any]:
        return {
            "zip": self.zip5, "city": self.city, "state_code": self.state_code,
            "state_name": self.state_name,
            "county_fips": self.county_fips, "county_name": self.county_name,
            "county_fips_all": [f for f, _ in self.counties],
            "county_names_all": [n for _, n in self.counties],
            "geo_source": self.source,
        }


def locate_zip(zip5: Optional[str],
               fallback: Optional[Callable[[str], Dict[str, Optional[str]]]] = None
               ) -> AreaGeo:
    """ZIP -> state + every county, offline first; `fallback` only if needed."""
    out = AreaGeo(zip5=zip5)
    if not zip5:
        return out
    geo = get_geo()
    for row in geo.counties_for_zip(zip5):
        fips = row.get("county_fips") or ""
        name = row.get("county_name") or geo.county_name(fips) or ""
        if fips and all(fips != f for f, _ in out.counties):
            out.counties.append((fips, name))
        out.state_code = out.state_code or row.get("state_code") or geo.state_for_fips(fips)
        out.city = out.city or row.get("city") or None
    if out.counties:
        out.source = "crosswalk"
        return out
    if fallback is not None:
        try:
            got = fallback(zip5) or {}
        except Exception:  # noqa: BLE001 - geography is best effort
            got = {}
        out.city = got.get("city") or out.city
        out.state_code = got.get("state_code") or out.state_code
        fips = got.get("county_fips")
        if fips:
            out.counties.append((fips, got.get("county_name") or geo.county_name(fips) or ""))
        if out.state_code or out.counties:
            out.source = "api"
    return out


def roster_geo_health(store: Any, year: int) -> Dict[str, Any]:
    """Is this plan year's county geography real, or the collapsed-rows bug?"""
    try:
        plans = store.query(
            "SELECT COUNT(*) AS n FROM plans WHERE plan_year = ? "
            "AND lob LIKE 'medicare%' AND COALESCE(contract_id, '') <> ''",
            (year,))[0]["n"]
        counties = store.query(
            "SELECT COUNT(DISTINCT g.county_fips) AS n FROM plan_geo g "
            "JOIN plans p ON p.plan_uid = g.plan_uid WHERE p.plan_year = ? "
            "AND length(g.county_fips) = 5", (year,))[0]["n"]
        named = store.query(
            "SELECT COUNT(*) AS n FROM plan_geo g JOIN plans p "
            "ON p.plan_uid = g.plan_uid WHERE p.plan_year = ? "
            "AND g.county_fips LIKE 'name:%'", (year,))[0]["n"]
    except Exception as exc:  # noqa: BLE001
        return {"plans": 0, "counties": 0, "named_only": 0, "degraded": False,
                "error": f"{type(exc).__name__}: {exc}"}
    degraded = plans >= MIN_PLANS_TO_JUDGE and counties < MIN_HEALTHY_COUNTIES
    return {"plans": plans, "counties": counties, "named_only": named,
            "degraded": degraded}


def forget_landscape_geography(store: Any, year: int) -> int:
    """Drop the Landscape-sourced county rows for a year before re-ingesting.

    Only rows of plans the Landscape itself owns (``source='cms_landscape'``)
    are touched; PUF and manual plans keep theirs.
    """
    # Only the collapsed rows are removed: '' (or name-keyed) counties of
    # Landscape plans. Real FIPS rows -- whoever wrote them -- are kept.
    where = ("plan_uid IN (SELECT plan_uid FROM plans WHERE plan_year = ? AND "
             "source = 'cms_landscape') AND (county_fips = '' OR county_fips LIKE 'name:%') "
             "AND LOWER(COALESCE(county_name, '')) NOT IN ('', 'all counties')")
    rows = store.query(f"SELECT COUNT(*) AS n FROM plan_geo WHERE {where}", (year,))
    n = rows[0]["n"] if rows else 0
    store.execute(f"DELETE FROM plan_geo WHERE {where}", (year,))
    return n


def _statewide_clause(alias: str = "g") -> str:
    return (f"({alias}.county_fips = '' AND (COALESCE({alias}.county_name, '') = '' "
            f"OR LOWER({alias}.county_name) IN ('all counties', 'all', 'statewide', "
            f"'entire state', 'nationwide')))")


def query_area_plans(store: Any, year: int, payer_clause: str,
                     payer_params: Sequence[Any], geo_info: Dict[str, Any],
                     limit: int = 5000) -> Tuple[List[Dict[str, Any]], str]:
    """Plans matching `payer_clause` sold in this ZIP's area. ``(rows, scope)``.

    Scope ladder, most specific first -- and the first rung with any rows
    wins, so a county answer is never diluted with the rest of the state:

    1. ``county``   -- a plan listed for one of the ZIP's counties (by FIPS, or
       by name for rows whose FIPS could not be resolved), PLUS every plan
       sold state-wide in that state (stand-alone PDPs, "All Counties" MA
       plans) and every national plan. A PDP *is* available in the county.
    2. ``state``    -- the county is unknown or had no rows at all.
    3. ``national`` -- no geography known.
    """
    base = "SELECT DISTINCT p.* FROM plans p JOIN plan_geo g ON g.plan_uid = p.plan_uid"
    fips_all = [f for f in (geo_info.get("county_fips_all") or
                            ([geo_info["county_fips"]] if geo_info.get("county_fips") else []))
                if f]
    names_all = [n for n in (geo_info.get("county_names_all") or
                             ([geo_info["county_name"]] if geo_info.get("county_name") else []))
                 if n]
    state = geo_info.get("state_code")

    def run(where: List[str], params: List[Any]) -> List[Dict[str, Any]]:
        # A Medicare plan without a contract id is not a CMS plan: it is the
        # placeholder an earlier document-only run stored ("Humana 2026
        # formulary"), and it must never be listed as a plan sold in a ZIP.
        sql = (f"{base} WHERE p.plan_year = ? AND ({payer_clause}) AND "
               f"NOT (p.lob LIKE 'medicare%' AND COALESCE(p.contract_id, '') = '') AND "
               + " AND ".join(where)
               + " ORDER BY p.lob, p.plan_type, p.plan_name, p.contract_id, p.plan_id"
               + f" LIMIT {int(limit)}")
        try:
            return store.query(sql, [year, *payer_params, *params])
        except Exception:  # noqa: BLE001
            return []

    if fips_all and state:
        keys = list(fips_all) + [f"name:{norm_county(n)}" for n in names_all if norm_county(n)]
        marks = ",".join("?" for _ in keys)
        rows = run([f"((g.county_fips IN ({marks})) OR (g.state_code = ? AND "
                    f"{_statewide_clause()}) OR g.nationwide = 1)"],
                   [*keys, state])
        # A county answer that is ONLY state-wide plans means the county
        # itself had nothing -- which, for a payer that sells MA plans in this
        # state, is more likely a geography gap than a real answer. Still
        # correct to return (a PDP is sold in every county), but say so.
        if rows:
            local = [r for r in rows if _is_local(store, r["plan_uid"], keys)]
            return rows, ("county" if local else "county(statewide-only)")
        # The county is known and the payer sells nothing in it. Falling back
        # to the whole state here is how "Capital Blue Cross in Philadelphia"
        # came back as 30 central-Pennsylvania plans, none of them sold in
        # the ZIP. The honest answer is "none here" -- unless the geography
        # itself is too thin to trust (a database that has not been repaired).
        if _county_data_is_real(store, year, state):
            return [], "not_in_county"
    if state:
        rows = run(["(g.state_code = ? OR g.nationwide = 1)"], [state])
        if rows:
            return rows, "state"
    if not fips_all and not state:
        return run(["1 = 1"], []), "national"
    return [], "none"


def _county_data_is_real(store: Any, year: int, state: str) -> bool:
    """Does this state's geography in the DB name real counties? (Not collapsed.)"""
    try:
        n = store.query(
            "SELECT COUNT(DISTINCT g.county_fips) AS n FROM plan_geo g JOIN plans p "
            "ON p.plan_uid = g.plan_uid WHERE p.plan_year = ? AND g.state_code = ? "
            "AND length(g.county_fips) = 5", (year, state))[0]["n"]
    except Exception:  # noqa: BLE001
        return False
    return n >= 2


def state_plans_elsewhere(store: Any, year: int, payer_clause: str,
                          payer_params: Sequence[Any], state: str) -> int:
    """How many plans this payer sells elsewhere in the state (for the note)."""
    try:
        return store.query(
            f"SELECT COUNT(DISTINCT p.plan_uid) AS n FROM plans p JOIN plan_geo g "
            f"ON g.plan_uid = p.plan_uid WHERE p.plan_year = ? AND ({payer_clause}) "
            f"AND COALESCE(p.contract_id, '') <> '' "
            f"AND g.state_code = ?", [year, *payer_params, state])[0]["n"]
    except Exception:  # noqa: BLE001
        return 0


def _is_local(store: Any, plan_uid: str, keys: Sequence[str]) -> bool:
    marks = ",".join("?" for _ in keys)
    try:
        return bool(store.query(
            f"SELECT 1 FROM plan_geo WHERE plan_uid = ? AND county_fips IN ({marks}) LIMIT 1",
            [plan_uid, *keys]))
    except Exception:  # noqa: BLE001
        return False


def dedupe_plans(rows: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """One row per contract-plan-segment (a plan sold in 2 states is 2 uids)."""
    seen, out = set(), []
    for row in rows:
        key = (row.get("contract_id"), row.get("plan_id"), row.get("segment_id"),
               row.get("plan_year")) if row.get("contract_id") else row.get("plan_uid")
        if key in seen:
            continue
        seen.add(key)
        out.append(row)
    return out


def plan_token(row: Any) -> Optional[str]:
    """``H1234-001`` for a plan row / Plan / dict, or None."""
    get = row.get if isinstance(row, dict) else (lambda k, d=None: getattr(row, k, d))
    contract = get("contract_id") or getattr(getattr(row, "key", None), "contract_id", None)
    pbp = get("plan_id") or getattr(getattr(row, "key", None), "plan_id", None)
    if not contract or not pbp:
        return None
    return f"{str(contract).upper()}-{str(pbp).zfill(3)}"


def describe_roster(rows: Sequence[Dict[str, Any]]) -> Dict[str, int]:
    """Counts by plan kind, for the one-line roster summary."""
    out: Dict[str, int] = {}
    for row in rows:
        kind = "PDP" if row.get("lob") == "medicare_pdp" else (
            "SNP" if (row.get("snp_type") or "").strip() or _attr(row, "snp_indicator")
            in ("Yes", "yes", "Y") else "MA")
        out[kind] = out.get(kind, 0) + 1
    return out


def _attr(row: Dict[str, Any], key: str) -> Any:
    try:
        return (json.loads(row.get("attrs") or "{}") or {}).get(key)
    except (TypeError, ValueError):
        return None


# -- any payer name -> its CMS organisation -------------------------------------

_GENERIC = {"inc", "llc", "co", "corp", "corporation", "company", "the", "of", "and",
            "health", "healthcare", "plan", "plans", "insurance", "medicare", "group",
            "holdings", "holding", "services", "mutual", "usa", "bo", "hmo", "ppo"}


def _name_tokens(text: Optional[str]) -> List[str]:
    import re
    return [t for t in re.split(r"[^a-z0-9]+", (text or "").lower()) if t]


@dataclass
class CmsOrgMatch:
    payer_name: str
    parent_org: Optional[str]
    payer_id: str
    plans: int
    score: float
    # which CMS column matched: "marketing" (Organization Marketing Name,
    # i.e. payer_name) or "parent" (Parent Organization Name)
    matched_on: str = "marketing"
    coverage: float = 0.0


def match_cms_organization(store: Any, name: str, year: int,
                           min_score: float = 90.0) -> Optional[CmsOrgMatch]:
    """Resolve ANY payer name to the organisation CMS files its plans under.

    The curated registry knows 55 payers; CMS's Landscape knows every
    Medicare Advantage / Part D organisation in the country (several hundred
    marketing names). A name from the 1,000-row payer master list -- "Allina
    Health Aetna Medicare", "Blue Cross and Blue Shield of Minnesota", "Zing
    Health" -- is matched here against those marketing and parent names, so
    its roster comes straight from CMS even when nobody has written a recipe.

    Conservative on purpose: the whole distinctive part of the name has to
    agree (token_sort >= `min_score`, or every non-generic word of one name
    appears in the other). Returns the best match, or None.
    """
    try:
        from rapidfuzz import fuzz
    except Exception:  # noqa: BLE001
        return None
    try:
        rows = store.query(
            "SELECT payer_name, parent_org, payer_id, COUNT(*) AS n FROM plans "
            "WHERE plan_year = ? AND lob LIKE 'medicare%' AND COALESCE(contract_id,'') <> '' "
            "GROUP BY payer_name, parent_org, payer_id", (year,))
    except Exception:  # noqa: BLE001
        return None
    want = [t for t in _name_tokens(name) if t not in _GENERIC]
    if not want:
        return None
    query = " ".join(_name_tokens(name))
    best: Optional[CmsOrgMatch] = None
    def rank(m: CmsOrgMatch) -> tuple:
        # Cover the whole query first ("Allina Health Aetna" is the Allina
        # joint venture, not Aetna at large), then prefer the marketing name
        # over the holding company, then the closer string, then size.
        return (m.coverage, m.matched_on == "marketing", m.score, m.plans)

    for row in rows:
        for column, candidate in (("marketing", row.get("payer_name")),
                                  ("parent", row.get("parent_org"))):
            if not candidate:
                continue
            cand_tokens = _name_tokens(candidate)
            distinctive = [t for t in cand_tokens if t not in _GENERIC]
            score = float(fuzz.token_sort_ratio(query, " ".join(cand_tokens)))
            if distinctive and (set(want) <= set(cand_tokens)
                                or set(distinctive) <= set(_name_tokens(name))):
                score = max(score, 92.0 + min(len(want), 5))
            if score < min_score:
                continue
            coverage = len(set(want) & set(cand_tokens)) / len(set(want))
            match = CmsOrgMatch(payer_name=row["payer_name"], parent_org=row.get("parent_org"),
                                payer_id=row["payer_id"], plans=int(row["n"]), score=score,
                                matched_on=column, coverage=coverage)
            if best is None or rank(match) > rank(best):
                best = match
    return best
