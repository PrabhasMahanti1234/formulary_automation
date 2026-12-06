#!/usr/bin/env python3
"""
FormularyOne - single-file interactive runner.

Ask for a payer (and optionally a ZIP code), then go get that payer's
formulary documents and the drug records inside them, and write the results
to CSV/Excel. One file, one command:

    python formulary_scraper.py

You can also skip the prompts and drive it from flags:

    python formulary_scraper.py --payer HealthPartners --zip 55101
    python formulary_scraper.py --payer "Blue Cross" --website bcbsmn.com --no-drugs
    python formulary_scraper.py --payer Humana --zip 33101 --year 2026 --max-plans 25

What it does, in order:
  1. Resolves the payer against config/payers.yaml (fuzzy match), or builds an
     ad-hoc payer profile from a website you give it.
  2. Builds a plan roster for that payer (+ZIP) from the CMS landscape file,
     which is a small download compared to the 2.3GB full Part D release.
     If that's unavailable it falls back to document-only mode and still works.
  3. Finds and VERIFIES the formulary document URL for each plan (checks the
     contract/plan id, plan year and drug-table structure inside the PDF before
     trusting it), reusing one document across plans that share it.
  4. Extracts every drug row out of those documents (name, tier, PA/QL/ST...).
  5. Writes <output>/<payer>_plans.csv, <payer>_drugs.csv and a combined .xlsx.

Nothing here is a mock: it uses the same tested engine as the rest of the repo.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from formularyone.config import Settings, get_settings
from formularyone.db import Store
from formularyone.deadline import Deadline
from formularyone.outcome import EXIT_CODES, Status, classify
from formularyone.govfallback import government_fallback
from formularyone.discovery.registry import PayerRecipe, PayerRegistry, get_registry
from formularyone.discovery.resolver import FormularyResolver, ResolveResult
from formularyone.discovery.search import get_backend
from formularyone.lob_classifier import LobClassification, classify_payer_name
from formularyone.domain_resolver import DomainResolution, resolve_domain
from formularyone.geo import STATE_FIPS, get_geo, state_code_from_any
from formularyone.roster import roster_geo_health
from formularyone.http import Fetcher
from formularyone.ingest.extract import DocumentExtractor
from formularyone.models import (GeoScope, Plan, PlanKey, Verification as Verification_, slugify)
from formularyone.pipeline.stages import plan_from_row

BANNER = r"""
+--------------------------------------------------------------+
|  FormularyOne - payer formulary & drug list extractor          |
+--------------------------------------------------------------+
"""


# ---------------------------------------------------------------------------
# small console helpers
# ---------------------------------------------------------------------------
def say(message: str = "", indent: int = 0) -> None:
    print(("  " * indent) + message, flush=True)


def step(n: int, total: int, title: str) -> None:
    print(f"\n[{n}/{total}] {title}", flush=True)
    print("-" * (len(title) + 8), flush=True)


def ask(prompt: str, default: Optional[str] = None,
        required: bool = False) -> Optional[str]:
    suffix = f" [{default}]" if default else ""
    while True:
        try:
            raw = input(f"{prompt}{suffix}: ").strip()
        except EOFError:
            return default
        if not raw:
            if default is not None:
                return default
            if not required:
                return None
            say("  (required)")
            continue
        return raw


def ask_yes_no(prompt: str, default: bool = True) -> bool:
    hint = "Y/n" if default else "y/N"
    while True:
        try:
            raw = input(f"{prompt} [{hint}]: ").strip().lower()
        except EOFError:
            return default
        if not raw:
            return default
        if raw in ("y", "yes"):
            return True
        if raw in ("n", "no"):
            return False


# ---------------------------------------------------------------------------
# payer resolution
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# generic payer resolution: any name, not just the curated registry
# ---------------------------------------------------------------------------
#
# The registry (`config/payers.yaml`) is 55 hand-verified Medicare payers.
# Everything else -- the bulk of a real claims-clearinghouse payer list --
# arrives here as a bare name with no domain and no curated recipe. Two
# things have to happen before that name can be crawled at all, and in this
# order, because the first one is free and the second one is not:
#
#   1. Ask whether this line of business could ever have a Medicare Part D/MA
#      formulary in the first place (`lob_classifier.classify_payer_name`,
#      pure string matching, no I/O). Most of a clearinghouse's payer list is
#      dental, vision, Medicare Supplement, workers' comp, or a TPA/EDI alias
#      -- none of which have a drug formulary to find, ever, in any ZIP. That
#      is not a discovery failure any more than "this payer doesn't sell here"
#      is one (see `service_area_note` above) -- it is a different, structural
#      kind of correct answer, and it costs nothing to say so before spending
#      any budget looking.
#   2. Only for a name the classifier did not rule out, guess a live domain
#      (`domain_resolver`) and verify it with a real, but small, pre-run fetch
#      budget of its own -- never the run's own discovery budget, so a bad
#      guess for payer #400 in a sweep never eats into what payer #1 gets.
#
# A resolved domain becomes an ordinary ad-hoc recipe (see `_adhoc_recipe`),
# tagged `attrs["auto_discovered"] = True` plus the classifier/resolver's own
# reasoning, so every downstream artifact (run_status.json, the plans CSV)
# can tell an auto-discovered guess apart from one of the 55 hand-verified
# payers. Nothing here is trusted more than that tag admits.
_DOMAIN_PRECHECK_BUDGET_S = 20.0


def classify_and_resolve_unknown_payer(
    name: str,
    parent_org: Optional[str] = None,
    settings: Optional["Settings"] = None,
) -> Tuple[LobClassification, Optional[DomainResolution]]:
    """Classify a bare payer name, and -- only if worth it -- guess its domain.

    Runs on its own small, separate time budget (`_DOMAIN_PRECHECK_BUDGET_S`),
    never the run's own discovery clock, so this pre-check can never starve
    the actual crawl of the time it needs. Returns
    ``(classification, resolution_or_None)`` -- `resolution` is None whenever
    the classifier already ruled the line of business out, since spending a
    network round-trip guessing a domain for a dental plan answers a question
    nobody asked.
    """
    lob = classify_payer_name(name, parent_org=parent_org)
    if lob.category == "no_formulary" and lob.confidence >= 0.5:
        return lob, None

    settings = settings or get_settings()
    precheck_clock = Deadline(_DOMAIN_PRECHECK_BUDGET_S, name="payer-domain-precheck")
    fetcher = Fetcher(settings, deadline=precheck_clock)
    try:
        search_backend = get_backend(settings, fetcher)
    except Exception:
        search_backend = None

    def verify(domain: str) -> bool:
        if precheck_clock.expired:
            return False
        for scheme in ("https://", "http://"):
            try:
                resp = fetcher.get(f"{scheme}{domain}/", timeout=8.0)
            except Exception:
                continue
            if resp is not None and resp.ok:
                return True
        return False

    def search(query: str) -> Optional[str]:
        if search_backend is None or not getattr(search_backend, "available", False):
            return None
        if precheck_clock.expired:
            return None
        try:
            results = search_backend.search(f"{query} official website", count=5)
        except Exception:
            return None
        for r in results:
            host = re.sub(r"^www\.", "", (r.url or "").split("//", 1)[-1].split("/")[0])
            if host and "." in host:
                return host.lower()
        return None

    resolution = resolve_domain(name, parent_org=parent_org, verify=verify, search=search)
    return lob, resolution


def resolve_payer(registry: PayerRegistry, name: str,
                  website: Optional[str],
                  auto: Optional["DomainResolution"] = None,
                  lob: Optional["LobClassification"] = None
                  ) -> Tuple[PayerRecipe, bool]:
    """Return (recipe, was_known). Builds an ad-hoc recipe when unknown.

    `auto`/`lob` should be passed only when `website` itself came from
    `classify_and_resolve_unknown_payer` (an auto-discovered guess), never
    when the caller or a human typed a `--website` -- that distinction is
    what lets `_adhoc_recipe` stamp `attrs["auto_discovered"]` correctly.
    """
    recipe = registry.find(name)
    if recipe is not None and not website:
        return recipe, True
    if recipe is not None and website:
        # Known payer, but the user supplied a site -- add it as an extra seed
        # so their URL is crawled first without losing the curated recipe.
        merged = recipe.model_copy(deep=True)
        url = normalize_site(website)
        if url not in merged.seeds:
            merged.seeds.insert(0, url)
        host = re.sub(r"^www\.", "", url.split("//", 1)[-1].split("/")[0])
        if host and host not in merged.domains:
            merged.domains.append(host)
        return merged, True

    if not website:
        return _adhoc_recipe(name, None), False
    return _adhoc_recipe(name, website, auto=auto, lob=lob), False


# Exit code for "this payer does not sell here". Deliberately distinct from
# 1 (discovery failed) so a batch runner can count the two separately -- at
# ZIP 10001, 22 of 36 apparent failures were only this.
# Exit codes come from formularyone.outcome so a batch harness can tell
# "no plans here" apart from "blocked" apart from "parser failed".
EXIT_NOT_OFFERED = EXIT_CODES[Status.NOT_IN_AREA]


def service_area_note(payer: PayerRecipe, state_code: Optional[str]) -> Optional[str]:
    """A sentence explaining why this payer has nothing to find here, or None.

    Returns None -- meaning "go ahead and search" -- whenever the payer has no
    curated service area or the ZIP did not resolve to a state. Absence of
    data never blocks a run.
    """
    if not state_code:
        return None
    if payer.serves_state(state_code):
        return None
    area = ", ".join(payer.service_area())
    return (f"{payer.name} does not sell plans in {state_code.upper()}. "
            f"Its service area is {area}.")


def known_payer_count(registry: PayerRegistry) -> int:
    """How many curated payer recipes config/payers.yaml gave us."""
    for attr in ("_by_id", "recipes", "by_id"):
        value = getattr(registry, attr, None)
        if isinstance(value, dict):
            return len(value)
        if isinstance(value, (list, tuple)):
            return len(value)
    return 0


def normalize_site(website: str) -> str:
    site = website.strip()
    if not site.startswith(("http://", "https://")):
        site = "https://" + site.lstrip("/")
    return site.rstrip("/") + "/"


def _adhoc_recipe(name: str, website: Optional[str],
                  auto: Optional["DomainResolution"] = None,
                  lob: Optional["LobClassification"] = None) -> PayerRecipe:
    """A payer we have no YAML recipe for: crawl from the site they gave us.

    `auto`/`lob` are set only when the website came from
    `classify_and_resolve_unknown_payer` rather than a human typing it in --
    that provenance is stamped into `attrs` so nothing downstream can mistake
    an unverified guess for one of the 55 hand-checked payers. A human-typed
    `--website` leaves both None and the recipe carries no such tag.
    """
    payer_id = slugify(name) or "unknown-payer"
    seeds: List[str] = []
    domains: List[str] = []
    if website:
        url = normalize_site(website)
        seeds.append(url)
        host = re.sub(r"^www\.", "", url.split("//", 1)[-1].split("/")[0])
        domains.append(host)
        # Most payers park drug lists under a pharmacy/drug-list path; seeding
        # these costs one cheap request each and often skips a whole crawl.
        for path in ("pharmacy", "drug-list", "drug-guides", "prescription-drugs",
                     "medicare/prescription-drug-coverage", "formulary",
                     "pharmacy/medicare-drug-list"):
            seeds.append(url + path)
    attrs: Dict[str, Any] = {}
    if auto is not None:
        attrs["auto_discovered"] = True
        attrs["domain_method"] = auto.method
        attrs["domain_confidence"] = auto.confidence
        attrs["domain_candidates_tried"] = list(auto.candidates_tried)
    if lob is not None:
        attrs["lob_category"] = lob.category
        attrs["lob_confidence"] = lob.confidence
        attrs["lob_reasons"] = list(lob.reasons)
    return PayerRecipe(
        payer_id=payer_id,
        name=name,
        aliases=[],
        domains=domains,
        seeds=seeds,
        lobs=["medicare_advantage", "medicare_pdp", "aca_individual",
              "medicaid", "commercial_group"],
        attrs=attrs,
    )


# ---------------------------------------------------------------------------
# ZIP -> geography (free, no API key)
# ---------------------------------------------------------------------------
def zip_to_geo(fetcher: Fetcher, zip5: str) -> Dict[str, Optional[str]]:
    """ZIP -> {city, state_code, county_fips, county_name, county_fips_all, ...}.

    Answered offline from the bundled crosswalk (formularyone/geodata, ~41.8k
    ZIPs) for essentially every residential ZIP; the two free public APIs are
    only asked about a ZIP the crosswalk does not know. Any part that fails
    comes back None and the roster degrades to state level -- and says so.
    """
    from formularyone.roster import locate_zip

    def api(zip5: str) -> Dict[str, Optional[str]]:
        out: Dict[str, Optional[str]] = {}
        resp = fetcher.get(f"https://api.zippopotam.us/us/{zip5}", use_cache=True)
        if resp.ok:
            place = json.loads(resp.text)["places"][0]
            out["city"] = place.get("place name")
            out["state_code"] = place.get("state abbreviation")
            lat, lon = place.get("latitude"), place.get("longitude")
            if lat and lon:
                fcc = fetcher.get(
                    f"https://geo.fcc.gov/api/census/area?lat={lat}&lon={lon}&format=json",
                    use_cache=True)
                if fcc.ok:
                    results = json.loads(fcc.text).get("results") or []
                    if results:
                        out["county_fips"] = results[0].get("county_fips")
                        out["county_name"] = results[0].get("county_name")
        return out

    return locate_zip(zip5, fallback=api).as_dict()


# ---------------------------------------------------------------------------
# plan roster
# ---------------------------------------------------------------------------
def load_plan_roster(store: Store, fetcher: Fetcher, settings, payer: PayerRecipe,
                     year: int, geo_info: Dict[str, Optional[str]],
                     allow_download: bool = True,
                     registry: Optional[PayerRegistry] = None
                     ) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Every plan this payer sells in this ZIP, from the CMS Landscape. Never raises.

    The local database is trusted only when its county geography is real. A
    database built before the county-collapse fix (every county of a plan
    stored on one row, see formularyone/roster.py) is re-ingested from the
    cached Landscape file rather than answered from -- answering from it is
    exactly how "all plans in this ZIP" came back as a handful of plans from
    whichever county the file listed last.
    """
    from formularyone.roster import forget_landscape_geography
    notes: List[str] = []
    health = roster_geo_health(store, year)
    rebuild = bool(health.get("degraded"))
    if rebuild:
        notes.append(
            f"the local plan database's county data is incomplete "
            f"({health['plans']} plans but only {health['counties']} distinct "
            f"counties) -- re-loading the CMS Landscape so ZIP -> plans is exact")
    else:
        existing = _query_plans(store, payer, year, geo_info, registry=registry)
        if existing:
            notes.append(f"using {len(existing)} plan(s) already in the local database"
                         + _scope_note(existing))
            return existing, notes
        if health.get("plans", 0) > 0:
            # The year's Landscape is already loaded and healthy, so "no rows"
            # IS the answer (not sold here) -- downloading it again changes
            # nothing.
            return existing, notes

    if not allow_download:
        rows = _query_plans(store, payer, year, geo_info, registry=registry)
        return rows, notes + ["skipped the CMS plan roster download (--no-roster)"]

    try:
        from formularyone.sources.cms_landscape import CmsLandscapeSource
        source = CmsLandscapeSource(store, fetcher, settings, registry=registry)
        cached = _cached_landscape(settings, year) if rebuild else None
        if cached is not None:
            # Repairing geography needs no network: the Landscape file this
            # database was built from is still in the download cache.
            say(f"re-reading the cached CMS landscape file ({cached.name[:16]}...)", 1)
            dropped = forget_landscape_geography(store, year)
            stats = source.ingest(cached, contract_year=year)
            notes.append(f"cleared {dropped} collapsed county row(s); CMS landscape: "
                         f"{stats.get('plans', 0)} plans, {stats.get('geo_rows', 0)} "
                         f"plan-county rows")
            rows = _query_plans(store, payer, year, geo_info, registry=registry)
            notes.append(f"{len(rows)} plan(s) for this payer here" + _scope_note(rows))
            return rows, notes
        say("looking up the CMS landscape release ...", 1)
        release = source.latest_release(contract_year=year)
        if release is None:
            rows = _query_plans(store, payer, year, geo_info, registry=registry)
            return rows, notes + ["no CMS landscape release found; continuing with "
                                  "the plans already on file"]
        say(f"downloading {release.name} (the small CMS file, not the 2.3GB one) ...", 1)
        resp, path = fetcher.download(release.url, Path(settings.cache_dir) / "landscape")
        if not resp.ok or path is None:
            rows = _query_plans(store, payer, year, geo_info, registry=registry)
            return rows, notes + [f"landscape download failed: HTTP {resp.status} "
                                  f"{resp.error or ''}".strip()]
        if rebuild:
            dropped = forget_landscape_geography(store, year)
            notes.append(f"cleared {dropped} collapsed county row(s)")
        stats = source.ingest(path, contract_year=year)
        notes.append(f"CMS landscape: {stats.get('plans', 0)} plan rows loaded, "
                     f"{stats.get('geo_rows', 0)} plan-county rows"
                     + (f" ({stats['geo_unmapped']} counties matched by name only)"
                        if stats.get("geo_unmapped") else ""))
    except Exception as exc:  # noqa: BLE001 - roster is a bonus, never fatal
        rows = _query_plans(store, payer, year, geo_info, registry=registry)
        return rows, notes + [f"could not load the CMS plan roster "
                              f"({type(exc).__name__}: {exc}); continuing with the "
                              f"plans already on file"]

    rows = _query_plans(store, payer, year, geo_info, registry=registry)
    notes.append(f"{len(rows)} plan(s) for this payer here" + _scope_note(rows))
    return rows, notes


def _write_status(out_dir: Path, payer: PayerRecipe, zip5: Optional[str], year: int,
                  status: str, reason: str) -> None:
    """run_status.json for runs that end before discovery (batch sweeps read it)."""
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "run_status.json").write_text(json.dumps(
            {"payer": payer.name, "zip": zip5, "year": year, "status": status,
             "reason": reason}, indent=2), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def _cached_landscape(settings, year: int) -> Optional[Path]:
    """The newest already-downloaded Landscape zip for this contract year."""
    import zipfile
    base = Path(settings.cache_dir) / "landscape"
    if not base.exists():
        return None
    best: Optional[Tuple[float, Path]] = None
    for path in base.rglob("*"):
        if not path.is_file():
            continue
        try:
            with zipfile.ZipFile(path) as zf:
                names = " ".join(zf.namelist()).lower()
        except Exception:  # noqa: BLE001 - not a zip, not ours
            continue
        if f"cy{year}_landscape" in names or f"cy{year}-landscape" in names:
            mtime = path.stat().st_mtime
            if best is None or mtime > best[0]:
                best = (mtime, path)
    return best[1] if best else None


def _scope_note(rows: List[Dict[str, Any]]) -> str:
    scope = rows[0].get("_roster_scope") if rows else None
    return {
        "county": " (matched at county level)",
        "county(statewide-only)": " (only state-wide plans matched this county)",
        "state": " (county unknown or unmatched -- matched at STATE level, so "
                 "this may include plans not sold in this ZIP)",
        "national": " (no ZIP given -- every plan this payer sells nationwide)",
    }.get(scope or "", "")


def _query_plans(store: Store, payer: PayerRecipe, year: int,
                 geo_info: Dict[str, Optional[str]],
                 registry: Optional["PayerRegistry"] = None) -> List[Dict[str, Any]]:
    """Plans matching this payer in this ZIP's area -- see roster.query_area_plans.

    The alias-based LIKE clause below is a rescue net for plans whose
    ingested `payer_id` did not resolve to any of our curated payers -- it is
    not a second identity check, and it must never override an identity the
    registry itself would assign. Real evidence why that distinction matters:
    CMS's own CMS Landscape file names CDPHP's Medicare contract's "Parent
    Organization Name" as "Lifetime Healthcare, Inc." -- one of Excellus's
    configured aliases (Excellus's real holding company) -- so an "excellus"
    query's alias LIKE matches CDPHP's own rows on parent_org alone, even
    though `payer_id` and `payer_name` both plainly say CDPHP.
    The only check that is actually authoritative is the one ingestion itself
    uses -- `registry.find()` -- so every row the LIKE clause pulls in gets
    re-resolved through it, in Python, after the query: a row is kept only
    when the registry agrees it belongs to `payer` (or belongs to no one at
    all, which is the genuine rescue case this fallback exists for).
    """
    from formularyone.roster import dedupe_plans, query_area_plans
    like_terms = {payer.payer_id.replace("-", " ")} | {n.lower() for n in payer.all_names()}

    payer_clause = ["p.payer_id = ?"]
    params_payer: List[Any] = [payer.payer_id]
    for term in sorted(like_terms):
        if len(term) < 3:
            continue
        payer_clause.append("LOWER(p.payer_name) LIKE ?")
        params_payer.append(f"%{term}%")
        payer_clause.append("LOWER(COALESCE(p.parent_org,'')) LIKE ?")
        params_payer.append(f"%{term}%")

    rows, scope = query_area_plans(store, year, " OR ".join(payer_clause),
                                   params_payer, dict(geo_info or {}))
    if registry is not None and rows:
        rows = [row for row in rows if _row_belongs_to(row, payer, registry)]
    rows = dedupe_plans(rows)
    for row in rows:
        row["_roster_scope"] = scope
    if scope == "not_in_county" and geo_info.get("state_code"):
        from formularyone.roster import state_plans_elsewhere
        _LAST_ROSTER_NOTE["not_in_county"] = state_plans_elsewhere(
            store, year, " OR ".join(payer_clause), params_payer, geo_info["state_code"])
    return rows


#: Side channel from _query_plans to the caller's messaging (kept out of the
#: return value so the function's contract -- a list of plan rows -- holds).
_LAST_ROSTER_NOTE: Dict[str, Any] = {}


def _row_belongs_to(row: Dict[str, Any], payer: PayerRecipe,
                    registry: "PayerRegistry") -> bool:
    """Is this plan row actually `payer`'s, per the registry's own resolution?

    An exact `payer_id` hit always passes -- that identity was assigned at
    ingestion time (through this same registry, for current data) and is not
    re-litigated here. A row that reached this query only through the alias
    LIKE fallback is re-checked against `registry.find()`, the authoritative
    resolver: kept when it resolves to `payer` or to no one (a plan we have
    not curated at all, which is exactly what the rescue net is for), dropped
    when it resolves to a *different* configured payer -- the CDPHP/Excellus
    case, where the row's own payer_name said CDPHP all along.
    """
    try:
        by_name = registry.find(row.get("payer_name"))
    except Exception:
        return True  # never let a registry hiccup silently drop real data
    if row.get("payer_id") == payer.payer_id:
        # An exact id is trusted -- unless the plan's own marketing name says
        # it is a different curated payer's. Databases ingested before the
        # registry's fuzzy-match fix carry ids like "cdphp" on Florida's
        # Capital Health Plan and "blueshieldca" on BCBS of Minnesota.
        return by_name is None or by_name.payer_id == payer.payer_id
    try:
        recipe = by_name or registry.find(row.get("parent_org"))
    except Exception:
        return True
    return recipe is None or recipe.payer_id == payer.payer_id


#: Resolver stat keys that each prove the payer's own site served this run
#: something. Kept as data, and summed rather than or-ed, so that adding a new
#: way to reach a site is a one-line change here instead of a silent hole.
REACH_STAT_KEYS = ("crawl_pages", "pages_ok")


def reach_from_stats(stats: Optional[Dict[str, Any]]) -> int:
    """How many pages this payer's site actually served us.

    This is the single input that separates "bot protection refused us" from
    "we read the site fine and one asset happened to 403", so what it counts
    decides whether BLOCKED is honest.

    It must count *every* successful fetch, not just crawler pages. The payers
    the BLOCKED repair was written for are exactly the ones whose verified
    seeds are direct document URLs, often on an ``extra_hosts`` domain: those
    are fetched in the resolver's ``_evaluate`` and never increment
    ``crawl_pages`` at all. Counting only the crawler left ``pages_reached``
    at zero for runs that had just downloaded the payer's formulary, and one
    unrelated 403 then still produced BLOCKED -- the same misdiagnosis the
    repair was supposed to end, arriving through a door it had not closed.
    """
    st = stats or {}
    total = 0
    for key in REACH_STAT_KEYS:
        try:
            total += int(st.get(key, 0) or 0)
        except (TypeError, ValueError):
            continue
    return total


def _run_evidence(botwalls: List[Any], puf_blind: bool = False,
                  payer: Optional[PayerRecipe] = None) -> Optional[List[str]]:
    """The facts a verdict should carry with it into ``run_status.json``.

    A bot wall that did not actually keep us out still belongs in the record --
    it is the thing that used to *become* the verdict, and an operator reading
    a NO_DOCUMENT row deserves to see it was there. `puf_blind` is the other
    half: a run that never had a formulary_id to look CMS up by did not
    discover that CMS has nothing, and the row should not be read as if it had.

    A `payer` recipe tagged `attrs["auto_discovered"]` is the third: a WORKING
    verdict built on a guessed, unverified domain must not read exactly like
    one of the 55 hand-checked payers. The tag travels with the verdict
    regardless of whether the run succeeded or failed, so a green result for
    an auto-discovered payer is never mistaken for a checked one.
    """
    ev: List[str] = []
    if botwalls:
        ev.append(f"{len(botwalls)} bot wall(s): "
                  + ", ".join(sorted({str(w) for w in botwalls})))
    if puf_blind:
        ev.append("government path unavailable: no plan carried a CMS "
                  "formulary_id (the Part D PUF has not been ingested)")
    if payer is not None and payer.attrs.get("auto_discovered"):
        ev.append(f"UNVERIFIED: domain auto-discovered via "
                  f"{payer.attrs.get('domain_method')} "
                  f"(confidence {payer.attrs.get('domain_confidence', 0):.2f}); "
                  f"not one of the hand-verified payers -- confirm the "
                  f"document before trusting this result.")
    return ev or None


#: Sources whose drug rows come from a government filing, not from this
#: tool's own scrape of the payer's site. Used to gate the PUF-first check
#: below -- restricting to these (rather than any row already in
#: ``drug_records``) matters because otherwise a plan this tool already
#: scraped in an earlier run would look "already covered" by its own prior
#: scrape, which defeats the entire point of checking first.
GOVERNMENT_DRUG_SOURCES = ("cms_part_d_puf", "cms_marketplace_puf", "aca_mrf")


def split_puf_satisfied(store: Store, plans: List[Plan], payer: PayerRecipe,
                        geo_info: Dict[str, Optional[str]], zip5: Optional[str]
                        ) -> Tuple[List[Plan], List[Dict[str, Any]]]:
    """Pull out plans whose drug data is already on file from CMS itself.

    Real motivation: CMS's Part D PUF (``sources/cms_part_d.py``) already
    loads the full basic/excluded-drug formulary content for every
    ``FORMULARY_ID`` it sees, keyed exactly the way ``plans.formulary_id``
    is once a plan's CMS Landscape row is ingested (``cms_landscape.py``
    merges the two). A run that still crawls the payer's website for a plan
    whose drug list is already sitting in this database is spending its
    budget -- and, for a bot-walled payer, its luck -- on a document it does
    not need: the government copy is the same drug-level data the payer's
    PDF would contain, free, monthly, with nothing to scrape and no bot wall
    in the way. This is the compliant, no-bypass-needed path CMS already
    requires payers to file through.

    Returns ``(plans still needing discovery, ready-made plan_rows for the
    rest)``. A returned row carries its :class:`DrugRecord` list under the
    private key ``_puf_records`` for the caller to fold into the drug-level
    output; that key is never written to the plans CSV.
    """
    remaining: List[Plan] = []
    rows: List[Dict[str, Any]] = []
    ids = [p.formulary_id for p in plans if p.formulary_id]
    counts = store.drug_record_counts(ids, sources=GOVERNMENT_DRUG_SOURCES) if ids else {}
    for plan in plans:
        fid = plan.formulary_id
        if not fid or not counts.get(fid):
            remaining.append(plan)
            continue
        records = store.get_drug_records(fid, sources=GOVERNMENT_DRUG_SOURCES)
        geo = plan.geo[0] if plan.geo else None
        rows.append({
            "payer_name": plan.payer_name or payer.name,
            "plan_name": plan.plan_name,
            "plan_type": plan.plan_type or "",
            "contract_id": plan.key.contract_id or "",
            "plan_id": plan.key.plan_id or "",
            "segment_id": plan.key.segment_id or "",
            "plan_year": plan.key.plan_year,
            "state": (geo.state_code if geo else geo_info.get("state_code")) or "",
            "county": (geo.county_name if geo else geo_info.get("county_name")) or "",
            "zip_code": zip5 or "",
            "formulary_id": fid,
            "formulary_url": "",
            "url_confidence": "",
            "url_method": "cms_part_d_puf",
            "verified": True,
            "drug_record_count": len(records),
            "document_sha256": "",
            "document_kind": "structured",
            "extract_status": "ok -- from CMS's own Part D filing, no site visit needed",
            "_puf_records": records,
        })
    return remaining, rows


# A document "verified" at the discovery stage is not proof it carries drug
# rows -- round 2's own finding: Aetna's top "verified" sitemap candidate
# (confidence 0.606) was `.../2026-aetna-health-exchange-plan.html`, an ACA
# marketing page with zero Part D drug rows, later correctly scrubbed from
# the CSV. That scrub runs on the *output*, long after this module decides
# whether the browser agent is even worth invoking -- so an HTML false
# positive on plan #1 of an 8-plan roster was silently deciding that plans
# #2-8 needed no further help, because the agent gate only ever asked "did
# *anything* verify", never "does *this plan* have something that could
# plausibly hold a drug table". `_DRUG_BEARING_KINDS` and `_is_reliable_hit`
# are what the agent gate (`use_agent`, below) should ask instead.
_DRUG_BEARING_KINDS = frozenset({"pdf", "xlsx", "csv"})


def _guard_result(plan: Any, result: Any, payer: PayerRecipe, registry: Any,
                  geo_info: Dict[str, Any], year: int) -> Any:
    """Refuse a found document that is not this plan's Medicare formulary.

    HTTP 200 + PDF bytes is not "verified": the 2026-09-25 sweep's verified
    list included a commercial PDL, two ACA individual-market formularies for
    other states, a TPA change notice and another payer's formulary. See
    formularyone/doc_guard.py. A refused document leaves the plan unresolved
    (so the browser agent and the CMS fallback still work on it) and the
    reason is kept for the plans CSV.
    """
    doc = getattr(result, "document", None)
    if doc is None:
        return result
    from formularyone.doc_guard import judge, plan_facts
    facts = plan_facts(plan)
    verdict = judge(doc.final_url or doc.url, getattr(doc, "title", None),
                    lob=facts["lob"], plan_type=facts["plan_type"],
                    state=facts["state"] or geo_info.get("state_code"),
                    year=facts["year"] or year, payer=payer, registry=registry)
    if not verdict.rejected:
        if verdict.reasons:
            result.verification.reasons.append("caution: " + verdict.summary())
        return result
    say(f"rejected {doc.url[:90]}", 2)
    say(f"it is not this plan's formulary: {verdict.summary()}", 3)
    return ResolveResult(plan_uid=result.plan_uid, verification=Verification_(),
                         method=result.method,
                         candidates_considered=result.candidates_considered,
                         tiers_tried=list(result.tiers_tried),
                         error=f"rejected {doc.url} -- {verdict.summary()}")


def _guard_doc(adoc: Any, payer: PayerRecipe, registry: Any, geo_info: Dict[str, Any],
               year: int, roster_lob: str, path: Optional[str] = None) -> Optional[str]:
    """Reason to refuse an agent/adapter document, or None to keep it."""
    from formularyone.doc_guard import judge, read_head
    lob = roster_lob
    plan_type = (getattr(adoc, "plan_type", None) or "").upper()
    if "PDP" in plan_type:
        lob = "medicare_pdp"
    elif plan_type:
        lob = "medicare_advantage"
    label = " ".join(x for x in (getattr(adoc, "label", None), getattr(adoc, "group", None),
                                 getattr(adoc, "plan_name", None)) if x)
    verdict = judge(adoc.url, label or None, lob=lob, state=geo_info.get("state_code"),
                    year=year, payer=payer, registry=registry,
                    text=read_head(path) if path else None)
    return verdict.summary() if verdict.rejected else None


def _rejected_row(adoc: Any, payer: PayerRecipe, geo_info: Dict[str, Any],
                  zip5: Optional[str], year: int, reason: str) -> Dict[str, Any]:
    return {
        "payer_name": payer.name,
        "plan_name": (getattr(adoc, "plan_name", None) or getattr(adoc, "group", None)
                      or getattr(adoc, "label", None) or "formulary document"),
        "plan_type": getattr(adoc, "plan_type", None) or "",
        "contract_id": getattr(adoc, "contract_id", None) or "",
        "plan_id": getattr(adoc, "plan_id", None) or "",
        "segment_id": "", "plan_year": year,
        "state": geo_info.get("state_code") or "",
        "county": geo_info.get("county_name") or "", "zip_code": zip5 or "",
        "formulary_id": "", "formulary_url": "", "url_confidence": "",
        "url_method": "", "verified": False, "drug_record_count": 0,
        "document_sha256": "",
        "extract_status": f"rejected {adoc.url} -- {reason}",
    }


def _is_reliable_hit(result: Any) -> bool:
    """Verified, AND of a document kind that could actually hold drug rows.

    An HTML "verified" hit is common and is usually a landing or marketing
    page -- a real comprehensive formulary is essentially always a PDF (or,
    less often, an XLSX/CSV export); a verified HTML page is exactly the
    shape of Aetna's false positive above and must not count as "this plan is
    done" for the purposes of deciding whether the browser agent still has
    work to do.
    """
    doc = getattr(result, "document", None)
    verification = getattr(result, "verification", None)
    return bool(doc and verification and getattr(verification, "verified", False)
               and getattr(doc, "kind", None) in _DRUG_BEARING_KINDS)


def _plans_still_needing_discovery(plans: List[Any], resolved: List[Any]) -> List[Any]:
    """Which plans in the roster still lack a reliable document.

    `resolved` is the full `(plan, ResolveResult)` list built so far -- plans
    actually attempted by the static tier ladder, plus the not-attempted
    placeholders recorded for whatever the clock cut off before it got to
    them (see the static-discovery loop in `main`). A plan counts as covered
    only when *its own* result passes `_is_reliable_hit`; one plan's false
    positive, or a different plan's real document, never covers another.
    """
    reliable_uids = {p.uid() for p, r in resolved if _is_reliable_hit(r)}
    return [p for p in plans if p.uid() not in reliable_uids]


def _plan_token_str(plan: Any) -> Optional[str]:
    """``"H1234-001"`` for a Plan, or None."""
    token = _plan_token(plan)
    return f"{token[0]}-{token[1]}" if token else None


def _plan_token(plan: Any) -> Optional[Tuple[str, str]]:
    """(contract_id, zero-padded plan_id), the identity a payer-API adapter's
    own contract/PBP extraction is compared against. `None` when the plan
    carries no contract id (e.g. a PDP-only or malformed roster row) -- such
    a plan can never be adapter-matched and is left for the resolver/agent."""
    contract = getattr(plan.key, "contract_id", None)
    plan_id = getattr(plan.key, "plan_id", None)
    if contract and plan_id not in (None, ""):
        return (contract, str(plan_id).zfill(3))
    return None


def _adapter_plan_tokens(adapter_docs: List[Any], adapter_plans: List[Any]) -> set:
    """Which (contract_id, plan_id) pairs the payer-API adapter actually
    returned a document or plan record *for*.

    A payer's adapter is not one all-or-nothing result. Humana's, live: 80
    documents total, but only 11 carried a contract/PBP id at all -- the
    other 69 are the Group Medicare table, which is legitimately keyed by
    employer group, not by individual CMS contract/plan id, and was never
    going to match anything in this run's CMS roster. Of the 11 that did
    carry an id, only 2 of the roster's 7 real Manhattan plans matched; the
    other 5 (H5970-031, H5970-016, H3533-035, H5970-028, plus one
    malformed row) never appeared in that run's output at all, because the
    old gate (`not adapter_docs`) read "the adapter found *something*" as
    "this payer is fully handled" and cancelled the browser agent outright
    -- the same shape as the sitemap/verified-HTML bug this round started
    with, just one tier over. Only tokened items count as coverage here;
    an untokened document (like the Group Medicare rows) is real output but
    proves nothing about which CMS-roster plan, if any, it corresponds to.
    """
    tokens = set()
    for item in list(adapter_docs) + list(adapter_plans):
        contract = getattr(item, "contract_id", None)
        plan_id = getattr(item, "plan_id", None)
        if contract and plan_id not in (None, ""):
            tokens.add((contract, str(plan_id).zfill(3)))
    return tokens


def static_discovery_fraction(payer: PayerRecipe) -> float:
    """How much of the remaining run budget the static tier ladder may spend.

    Ordinarily half: the browser agent after it is the higher-yield channel
    for JS-gated payers, and a crawl that spends the whole budget guarantees
    the agent never runs. `browser_priority` shrinks that share sharply.

    Real evidence from a live sweep: UnitedHealthcare, Elevance, Centene,
    Kaiser, Clover, SCAN and Allwell all hit BUDGET_SPENT at a 90s deadline,
    then succeeded at 600s via the browser agent -- their formularies are
    essentially unreachable through sitemap/site_crawl/web_search at all, so
    giving those tiers half the run's budget on a short deadline just
    guarantees the one channel that can win never gets to run. The cheap
    tiers (structured_source, payer_adapter, sibling_document) still get a
    real chance within the smaller share; it is specifically the expensive,
    evidence-backed-hopeless crawl/search tiers being shortchanged.
    """
    return 0.15 if getattr(payer, "browser_priority", False) else 0.5


def synthetic_plan(payer: PayerRecipe, year: int,
                   geo_info: Dict[str, Optional[str]]) -> Plan:
    """A stand-in plan used for document-only mode (no CMS roster available).

    Discovery still works: it crawls the payer's site and verifies candidates on
    payer/year/drug-table signals, just without a contract-id to match on.
    """
    state = geo_info.get("state_code")
    return Plan(
        key=PlanKey(lob="medicare_advantage", plan_year=year,
                    state_code=state, payer_id=payer.payer_id,
                    external_plan_id=f"{payer.payer_id}-{year}"),
        payer_id=payer.payer_id,
        payer_name=payer.name,
        plan_name=f"{payer.name} {year} formulary",
        geo=[GeoScope(state_code=state or "", county_fips=geo_info.get("county_fips"),
                      county_name=geo_info.get("county_name"))] if state else [],
        source="manual",
        source_detail="document-only mode (no CMS plan roster)",
    )


class _AdapterDocShim:
    """Adapts an AdapterDoc to the shape the extraction stage expects.

    The browser agent hands over already-downloaded files; adapter results are
    URLs, so this downloads on first use through the shared Fetcher (cache,
    politeness and the browser-like UA all apply).
    """

    def __init__(self, doc: Any):
        self.url = doc.url
        self.label = doc.label or doc.plan_name
        self.group = doc.group or doc.plan_name
        self.kind = doc.kind
        self.score = 0.95 if doc.kind == "comprehensive" else 0.5
        self.plan_name = getattr(doc, "plan_name", None)
        self.contract_id = getattr(doc, "contract_id", None)
        self.plan_id = getattr(doc, "plan_id", None)
        self.plan_type = getattr(doc, "plan_type", None)
        self.local_path: Optional[str] = None
        self.sha256: Optional[str] = None
        self.size: Optional[int] = None
        self.error: Optional[str] = None

    @property
    def downloaded(self) -> bool:
        return True  # resolved lazily by ensure_local()

    def ensure_local(self, fetcher: Fetcher, settings: Settings) -> bool:
        if self.local_path:
            return True
        resp = fetcher.get(self.url)
        if not resp.ok or not resp.content:
            self.error = f"HTTP {resp.status} {resp.error or ''}".strip()
            return False
        import hashlib
        digest = hashlib.sha256(resp.content).hexdigest()
        suffix = ".pdf" if resp.content[:5] == b"%PDF-" else ".bin"
        path = Path(settings.docs_dir) / digest[:2] / f"{digest}{suffix}"
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            path.write_bytes(resp.content)
        self.local_path, self.sha256, self.size = str(path), digest, len(resp.content)
        return True


# ---------------------------------------------------------------------------
# diagnostics
# ---------------------------------------------------------------------------
def diagnose(fetcher: Fetcher, payer: PayerRecipe, year: int) -> int:
    """Probe every URL this payer's recipe would use and report what happens.

    Discovery failing is almost always one of: a seed that 404s (the site was
    reorganised), a CDN returning 403 to a non-browser user agent, or robots.txt
    disallowing the path. Those are indistinguishable from "no formulary exists"
    unless you look, so this prints the raw status for each URL.
    """
    from formularyone.models import PlanKey as _PK
    probe_plan = Plan(
        key=_PK(lob="medicare_advantage", plan_year=year, payer_id=payer.payer_id),
        payer_id=payer.payer_id, payer_name=payer.name,
        plan_name=f"{payer.name} {year}")

    targets: List[Tuple[str, str]] = []
    for url in payer.doc_urls(probe_plan):
        targets.append(("doc template", url))
    for seed in payer.seeds:
        targets.append(("seed page", seed))
    if not targets:
        say("this payer recipe has no seeds or document templates to probe", 1)
        return 2

    say(f"user agent : {fetcher.s.user_agent[:70]}", 1)
    say(f"robots.txt : {'enforced' if fetcher.s.respect_robots else 'ignored'}", 1)
    say("")
    ok_any = False
    for kind, url in targets:
        try:
            allowed = fetcher.robots_allows(url)
        except Exception:
            allowed = True
        if not allowed:
            say(f"[robots]  {kind:<13} {url}", 1)
            say("disallowed by this site's robots.txt", 3)
            continue
        try:
            resp = fetcher.get(url, use_cache=False)
        except Exception as exc:
            say(f"[error ]  {kind:<13} {url}", 1)
            say(f"{type(exc).__name__}: {exc}", 3)
            continue
        status = resp.status
        mark = "OK    " if resp.ok else f"HTTP{status:<3}"
        say(f"[{mark}]  {kind:<13} {url}", 1)
        if resp.ok:
            ok_any = True
            say(f"{resp.guess_kind()}, {len(resp.content):,} bytes", 3)
        elif resp.error:
            say(f"{resp.error}", 3)
    say("")
    if not ok_any:
        say("Nothing fetched successfully. Most likely causes:", 1)
        say("* every seed URL is stale -> find the payer's current drug-list", 2)
        say("  page in a browser and pass it with --website or --url", 2)
        say("* the site blocks automated requests (403/999) -> try --url with", 2)
        say("  the direct PDF link, which often is not behind the same block", 2)
        return 2
    return 0


# ---------------------------------------------------------------------------
# output
# ---------------------------------------------------------------------------
PLAN_COLUMNS = [
    "payer_name", "plan_name", "plan_type", "contract_id", "plan_id", "segment_id",
    "plan_year", "state", "county", "zip_code", "formulary_id", "formulary_url",
    "url_confidence", "url_method", "verified", "drug_record_count", "document_sha256",
    "document_kind", "extract_status",
]
DRUG_COLUMNS = [
    "formulary_url", "drug_name", "drug_tier", "requirements", "prior_auth",
    "step_therapy", "quantity_limit", "quantity_limit_amount", "quantity_limit_days",
    "part_b_vs_d", "limited_access", "specialty", "therapeutic_class", "page_no",
    "rxcui", "formulary_key",
]


def split_hits(plan_rows: List[Dict[str, Any]]
               ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Separate rows resolved from a document from rows resolved from CMS.

    Both are real answers; they are not the same answer. "We got the drug
    list from the government because the payer's site refused us" and "we
    scraped the site successfully" call for completely different follow-up,
    so the verdict has to be able to tell them apart -- and a government row
    legitimately has no URL, which is precisely what makes it easy to
    mistake for a failure.

    Returns ``(site_hits, government_hits)``.
    """
    site = [r for r in plan_rows if r.get("formulary_url")]
    government = [r for r in plan_rows
                  if not r.get("formulary_url") and r.get("drug_record_count")]
    return site, government


def scrub_unreliable_urls(plan_rows: List[Dict[str, Any]]) -> None:
    """Drop or flag a row's URL when zero drug rows were extracted from it.

    A document that produced zero drug rows is not automatically a wrong
    answer -- Devoted's own PA/Part-B drug list is a real PDF our parser
    simply couldn't read, and that URL is still worth handing to a human.
    But `verified` is a confidence score on the URL/context text, NOT proof
    the page contains a drug table, and treating it as one let a genuine bug
    through: Aetna's top "verified" (confidence 0.61) candidate for an HMO
    C-SNP plan was
    ".../find-a-medication/2026-aetna-health-exchange-plan.html" -- an ACA
    MARKETPLACE exchange-plan landing page, not a Medicare formulary, with
    zero drug rows and `verified=True` -- and the old rule here explicitly
    exempted anything `verified is True` from ever being scrubbed, so that
    wrong URL sat in the CSV looking like a real answer.

    The distinguishing signal is document kind, not the verification flag: an
    HTML page with zero extracted rows is almost always the wrong page
    entirely (a real formulary is a PDF/XLSX/CSV table), so its URL is
    scrubbed regardless of `verified`. A PDF/XLSX/CSV with zero rows is the
    right KIND of artifact that our parser failed to read -- its URL is kept,
    but flagged, so nobody mistakes silence for success. Mutates in place.
    """
    for row in plan_rows:
        url = row.get("formulary_url")
        if not url or (row.get("drug_record_count") or 0) > 0:
            continue
        kind = row.get("document_kind") or "unknown"
        if kind in ("pdf", "xlsx", "csv"):
            row["extract_status"] = (
                f"found a {kind.upper()} but extracted 0 drug rows from it -- "
                f"the parser may not support this document's layout; "
                f"open the URL to check by hand ({url[:70]})")
            continue
        row["extract_status"] = ("rejected: this looks like a landing/marketing "
                                 f"page, not a formulary document ({kind}, 0 drug "
                                 f"rows, {url[:70]})")
        row["formulary_url"] = ""
        row["url_confidence"] = ""
        row["url_method"] = ""
        row["document_sha256"] = ""


def write_outputs(out_dir: Path, payer: PayerRecipe, zip5: Optional[str],
                  plan_rows: List[Dict[str, Any]],
                  drug_rows: List[Dict[str, Any]],
                  document_rows: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = payer.payer_id + (f"_{zip5}" if zip5 else "")
    written: Dict[str, Path] = {}
    document_rows = document_rows or []

    if document_rows:
        # Documents the site/API offered that are not tied to a plan sold in
        # this ZIP (Humana publishes 80 drug guides nationally). Listed for
        # reference, never counted as plans.
        docs_csv = out_dir / f"{stem}_other_documents.csv"
        with open(docs_csv, "w", newline="", encoding="utf-8-sig") as fh:
            writer = csv.DictWriter(fh, fieldnames=PLAN_COLUMNS)
            writer.writeheader()
            for row in document_rows:
                writer.writerow({k: row.get(k, "") for k in PLAN_COLUMNS})
        written["other_documents_csv"] = docs_csv

    plans_csv = out_dir / f"{stem}_plans.csv"
    with open(plans_csv, "w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.DictWriter(fh, fieldnames=PLAN_COLUMNS)
        writer.writeheader()
        for row in plan_rows:
            writer.writerow({k: row.get(k, "") for k in PLAN_COLUMNS})
    written["plans_csv"] = plans_csv

    if drug_rows:
        drugs_csv = out_dir / f"{stem}_drugs.csv"
        with open(drugs_csv, "w", newline="", encoding="utf-8-sig") as fh:
            writer = csv.DictWriter(fh, fieldnames=DRUG_COLUMNS)
            writer.writeheader()
            for row in drug_rows:
                writer.writerow({k: row.get(k, "") for k in DRUG_COLUMNS})
        written["drugs_csv"] = drugs_csv

    try:  # Excel is a nicety; never fail the run over it
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active
        ws.title = "plans"
        ws.append(PLAN_COLUMNS)
        for row in plan_rows:
            ws.append([row.get(k, "") for k in PLAN_COLUMNS])
        if document_rows:
            ws3 = wb.create_sheet("other documents")
            ws3.append(PLAN_COLUMNS)
            for row in document_rows:
                ws3.append([row.get(k, "") for k in PLAN_COLUMNS])
        if drug_rows:
            ws2 = wb.create_sheet("drugs")
            ws2.append(DRUG_COLUMNS)
            for row in drug_rows:
                ws2.append([row.get(k, "") for k in DRUG_COLUMNS])
        for sheet in wb.worksheets:
            for column_cells in sheet.iter_cols(min_row=1, max_row=1):
                letter = column_cells[0].column_letter
                sheet.column_dimensions[letter].width = min(
                    46, max(14, len(str(column_cells[0].value or "")) + 4))
            sheet.freeze_panes = "A2"
        xlsx = out_dir / f"{stem}.xlsx"
        wb.save(xlsx)
        written["xlsx"] = xlsx
    except Exception:
        pass
    return written


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Interactive payer formulary + drug list extractor.")
    parser.add_argument("--payer", help="Payer name, e.g. HealthPartners")
    parser.add_argument("--website", help="Payer website (needed only for payers "
                                          "not in config/payers.yaml)")
    parser.add_argument("--zip", dest="zip5", help="5-digit ZIP code (optional)")
    parser.add_argument("--year", type=int, help="Plan year (default: current config)")
    parser.add_argument("--max-plans", type=int, default=0,
                        help="Stop after this many plans (default 0 = every plan "
                             "the payer sells in the ZIP)")
    parser.add_argument("--no-drugs", action="store_true",
                        help="Find formulary URLs only; skip PDF drug extraction")
    parser.add_argument("--no-roster", action="store_true",
                        help="Skip the CMS plan-roster download entirely")
    parser.add_argument("--url", action="append", default=None, metavar="URL",
                        help="Skip discovery and use this formulary URL directly. "
                             "Repeatable. Useful when you already know the link, or "
                             "when a payer site blocks crawling.")
    parser.add_argument("--agent", dest="agent", action="store_true", default=None,
                        help="Force the browser agent: drive a real browser through "
                             "the payer's site, working out the navigation steps "
                             "itself (ZIP forms, dropdowns, 'View plan details').")
    parser.add_argument("--no-agent", dest="agent", action="store_false",
                        help="Never use the browser; static crawling only.")
    parser.add_argument("--max-docs", type=int, default=None, metavar="N",
                        help="Stop after N formulary documents. Humana alone "
                             "publishes 80+ drug lists at ~8MB each, so cap this "
                             "for a quick look (URLs for all of them are still "
                             "written).")
    parser.add_argument("--no-adapter", action="store_true",
                        help="Skip the payer API adapter (e.g. Humana's drug-guide "
                             "JSON API) and use crawling/the browser instead.")
    parser.add_argument("--all-docs", action="store_true",
                        help="Also parse prior-authorization and step-therapy "
                             "companion documents, not just the drug list.")
    parser.add_argument("--install-browser", action="store_true",
                        help="Download Chromium for the browser agent if it is "
                             "missing (runs `playwright install chromium`).")
    parser.add_argument("--show-browser", action="store_true",
                        help="Run the browser agent with a visible window "
                             "(useful to watch what it is doing).")
    parser.add_argument("--diagnose", action="store_true",
                        help="Probe this payer's seed pages and document templates, "
                             "print the HTTP status of each, and exit. Run this first "
                             "when discovery finds nothing.")
    parser.add_argument("--ignore-service-area", action="store_true",
                        help="Search this payer even when the ZIP falls outside "
                             "its known service area (config/payers.yaml "
                             "`states:`). Use it when the service area in the "
                             "config is wrong or out of date.")
    parser.add_argument("--deadline", type=float, default=None, metavar="SECONDS",
                        help="Wall-clock budget for the whole run. The run lands "
                             "and writes whatever it found rather than being "
                             "killed. 0 disables the budget "
                             "(default: FORMULARYONE_DEADLINE, else 600).")
    parser.add_argument("--out", default="output", help="Output folder (default ./output)")
    parser.add_argument("--no-gov-fallback", action="store_true",
                        help="do not fall back to CMS's own Part D filing "
                             "when the payer's site yields no document")
    parser.add_argument("--no-puf-check", action="store_true",
                        help="Skip the CMS Part D / marketplace PUF drug-data check "
                             "and always try to find/parse the payer's own document, "
                             "even for plans whose drug data is already on file from "
                             "a government filing.")
    parser.add_argument("--yes", action="store_true",
                        help="Accept defaults; don't prompt (for scripting)")
    args = parser.parse_args(argv)

    print(BANNER)
    settings = get_settings()
    settings.ensure_dirs()
    registry = get_registry()

    interactive = not args.yes
    payer_name = args.payer
    if not payer_name and interactive:
        say("Which payer? (e.g. HealthPartners, Humana, Aetna, UnitedHealthcare)")
        payer_name = ask("Payer name", required=True)
    if not payer_name:
        parser.error("--payer is required with --yes")

    recipe = registry.find(payer_name)
    website = args.website
    auto_lob: Optional[LobClassification] = None
    auto_resolution: Optional[DomainResolution] = None

    # -- generic resolution for a payer with no curated recipe --------------
    # A name absent from the 55-payer registry, with no --website given, used
    # to mean either "ask the human for a URL" (interactive) or "build an
    # empty, seedless recipe that finds nothing" (--yes). Neither scales to a
    # real claims-clearinghouse payer list, most of which is not a Medicare
    # health plan at all (dental, vision, TPA, Medicare Supplement, ...) and
    # the rest of which just needs a domain nobody has typed in yet. Classify
    # first -- it is free -- and only spend a small, separate fetch budget
    # guessing a domain for names the classifier did not already rule out.
    # -- any payer CMS knows, curated or not ---------------------------------
    # The registry holds 55 hand-checked payers; CMS's Landscape names every
    # Medicare organisation in the country. A name the registry does not
    # know is matched against CMS's own marketing / parent names first, so
    # "Zing Health" or "Blue Cross and Blue Shield of Minnesota" gets its real
    # plan roster straight from CMS, and its site is searched under the name
    # CMS files it by.
    cms_match = None
    if recipe is None and not website:
        try:
            from formularyone.roster import match_cms_organization
            cms_match = match_cms_organization(Store(settings.dsn), payer_name,
                                               args.year or settings.plan_year)
        except Exception:  # noqa: BLE001
            cms_match = None
        if cms_match is not None:
            recipe = registry.find(cms_match.payer_name) or (
                registry.find(cms_match.parent_org) if cms_match.matched_on == "parent"
                else None)
            say(f"'{payer_name}' matches CMS organisation '{cms_match.payer_name}'"
                + (f" ({cms_match.parent_org})" if cms_match.parent_org else "")
                + f" -- {cms_match.plans} plan(s) nationally"
                + (f"; using the curated recipe for {recipe.name}" if recipe else ""), 1)
            if recipe is not None:
                payer_name = recipe.name
            else:
                payer_name = cms_match.payer_name

    if recipe is None and not website:
        auto_lob, auto_resolution = classify_and_resolve_unknown_payer(
            payer_name, parent_org=getattr(cms_match, "parent_org", None),
            settings=settings)
        if cms_match is not None and auto_lob.category == "no_formulary":
            # CMS lists Medicare plans for it, whatever its name suggests.
            auto_lob = LobClassification(
                category="medicare_part_d", confidence=0.9,
                reasons=[f"CMS lists {cms_match.plans} Medicare plan(s) under "
                         f"'{cms_match.payer_name}'"] + list(auto_lob.reasons))
        if auto_lob.category == "no_formulary" and auto_lob.confidence >= 0.5:
            say("")
            say(f"'{payer_name}' looks like it has no Medicare Part D/MA drug "
                f"formulary at all -- {'; '.join(auto_lob.reasons) or 'no qualifying product line'}.", 1)
            say("This is not a discovery failure: there is nothing of this "
                "kind to find, in any ZIP.", 1)
            say("Re-run with --website to search anyway if this looks wrong.", 1)
            return EXIT_CODES[Status.NOT_APPLICABLE]
        if auto_resolution is not None and auto_resolution.domain:
            website = auto_resolution.domain
            say(f"'{payer_name}' isn't in the built-in payer list "
                f"({known_payer_count(registry)} known payers) - guessed "
                f"{website} ({auto_resolution.method}, "
                f"confidence {auto_resolution.confidence:.2f}). Treat this as "
                f"unverified until a real document is found.", 1)
        elif interactive:
            say(f"'{payer_name}' isn't in the built-in payer list "
                f"({known_payer_count(registry)} known payers), and no live "
                f"website could be guessed automatically - I'll crawl the "
                f"site you give me.")
            website = ask("Payer website (e.g. healthpartners.com)", required=True)
        else:
            say(f"'{payer_name}' isn't in the built-in payer list and no live "
                f"website could be guessed automatically "
                f"(tried: {', '.join(auto_resolution.candidates_tried) if auto_resolution else 'none'}). "
                f"Pass --website to search a specific site.", 1)

    payer, known = resolve_payer(registry, payer_name, website,
                                 auto=auto_resolution if website and auto_resolution
                                 and auto_resolution.domain == website else None,
                                 lob=auto_lob if website else None)
    # FormularyResolver looks the payer up via registry.for_plan(plan), so an
    # ad-hoc recipe (or a curated one we merged the user's website into) has to
    # be registered here or the crawler would get an empty seed list.
    registry.add(payer)

    zip5 = args.zip5
    if zip5 is None and interactive:
        raw = ask("ZIP code (blank = all locations for this payer)")
        zip5 = raw.strip() if raw else None
    if zip5:
        zip5 = re.sub(r"\D", "", zip5)[:5].zfill(5)
        if len(zip5) != 5:
            zip5 = None

    year = args.year or settings.plan_year
    if args.year is None and interactive:
        raw = ask("Plan year", default=str(year))
        try:
            year = int(raw)
        except (TypeError, ValueError):
            pass

    want_drugs = not args.no_drugs
    if not args.no_drugs and interactive:
        want_drugs = ask_yes_no("Extract the drug list from the formulary PDFs?", True)

    out_dir = Path(args.out)
    if not out_dir.is_absolute():
        out_dir = HERE / out_dir

    say("")
    _adhoc_tag = ""
    if not known:
        if payer.attrs.get("auto_discovered"):
            _adhoc_tag = (f"  (auto-discovered domain, UNVERIFIED -- "
                          f"{payer.attrs.get('domain_method')}, "
                          f"confidence {payer.attrs.get('domain_confidence', 0):.2f})")
        else:
            _adhoc_tag = "  (ad-hoc, from your website)"
    say(f"payer      : {payer.name}" + _adhoc_tag)
    say(f"domains    : {', '.join(payer.domains) or '(none - will use your website)'}")
    say(f"zip / year : {zip5 or 'all'} / {year}")
    say(f"drug rows  : {'yes' if want_drugs else 'no (URLs only)'}")
    say(f"output     : {out_dir}")

    started = time.time()

    # One wall clock for the whole run. Every blocking stage below asks it how
    # long it may take, and the run *lands* when the budget is gone -- writing
    # the URLs it already has -- instead of being killed with them still in
    # memory. `reserve` is the slice discovery may not touch, so extraction and
    # the CSV always happen.
    budget = args.deadline if args.deadline is not None else settings.run_budget_s
    clock = Deadline(None if not budget else float(budget),
                     reserve=min(settings.run_reserve_s, float(budget or 0) * 0.4),
                     name="run")
    botwalls: List[Any] = []
    # How many pages we actually got off this payer's site. It is what
    # separates 'bot protection refused us' from 'we browsed the site
    # fine and one asset happened to 403' -- see outcome.classify.
    pages_reached = 0
    if not clock.infinite:
        say(f"time budget : {clock.budget:.0f}s "
            f"({clock.reserve:.0f}s reserved for parsing and output)")

    store = Store(settings.dsn)
    # Every fetch in the run -- crawler, sitemap, search, adapters -- inherits
    # this clock, so a stage that knows nothing about budgets still cannot run
    # past the end of the run.
    fetcher = Fetcher(settings, deadline=clock)

    if args.diagnose:
        step(1, 1, f"Probing {payer.name}'s URLs")
        return diagnose(fetcher, payer, year)

    # Most payer drug lists are behind JavaScript, so a missing browser binary
    # decides the outcome. Say so now rather than 200 seconds into a crawl.
    browser_ok, browser_msg = True, ""
    if args.agent is not False and not args.url:
        try:
            from formularyone.agent.browser_session import (chromium_status,
                                                            install_chromium)
            browser_ok, browser_msg = chromium_status()
            # Most payers' drug lists are only reachable through a real
            # browser, so a missing Chromium is fixed, not just reported
            # (one-time ~150MB). Opt out with FORMULARYONE_NO_AUTO_INSTALL=1.
            auto_install = not os.getenv("FORMULARYONE_NO_AUTO_INSTALL") and \
                "not downloaded" in (browser_msg or "")
            if not browser_ok and (args.install_browser or auto_install):
                say("")
                say("Chromium is missing - installing it now (one-time, ~150MB)...")
                ok, out = install_chromium()
                say(("installed" if ok else f"install failed: {out}"), 1)
                browser_ok, browser_msg = chromium_status()
            if not browser_ok:
                say("")
                say("!! BROWSER NOT AVAILABLE " + "!" * 38)
                for line in browser_msg.splitlines():
                    say(line, 1)
                say("Most payers (Aetna, UHC, Cigna...) gate their drug lists behind", 1)
                say("JavaScript, so without a browser this run can only find whatever", 1)
                say("happens to be linked in plain HTML - often the wrong document.", 1)
                say("Re-run with --install-browser to set it up automatically.", 1)
                say("!" * 62)
        except Exception:
            pass

    total_steps = 5 if want_drugs else 4

    # -- 1. geography -------------------------------------------------------
    step(1, total_steps, "Locating the ZIP code")
    geo_info: Dict[str, Optional[str]] = {"zip": zip5, "city": None, "state_code": None,
                                          "county_fips": None, "county_name": None}
    if zip5:
        geo_info = zip_to_geo(fetcher, zip5)
        where = ", ".join(x for x in [geo_info.get("city"),
                                      geo_info.get("county_name"),
                                      geo_info.get("state_code")] if x)
        say(f"{zip5} -> {where or 'not resolved'}"
            + (f"  (county FIPS {geo_info['county_fips']})" if geo_info.get("county_fips") else ""), 1)
    else:
        say("no ZIP given - searching this payer's plans nationwide", 1)

    # -- 1a. service area ---------------------------------------------------
    # "This payer has no product here" and "we could not find this payer's
    # formulary" are completely different answers, and conflating them is how
    # 22 working regional payers got counted as breakage. Say which one it is
    # and stop -- with a distinct exit code -- rather than crawling a site
    # that was never going to have a New York drug list on it.
    note = service_area_note(payer, geo_info.get("state_code"))
    if note and not args.ignore_service_area:
        say("")
        say(note, 1)
        say("This is not a discovery failure: there is no plan to find here.", 1)
        say(f"Re-run with --ignore-service-area to search anyway, or pick a ZIP "
            f"inside {', '.join(payer.service_area())}.", 1)
        return EXIT_NOT_OFFERED
    if note:
        say(f"(--ignore-service-area) {note} Searching anyway.", 1)

    # -- 1b. defunct payer --------------------------------------------------
    # Same class of answer as the service-area check above: correct, and
    # disguised as a failure. Bright HealthCare shut down all health-plan
    # operations on 2024-12-31, yet brighthealthplan.com still answers HTTP
    # 200 with new-member onboarding copy -- so every liveness check passes
    # and every run reports NO_DOCUMENT, as though a document were merely
    # missing. Nothing is missing. Say so, and do not spend a budget looking.
    if getattr(payer, "defunct", False) and not args.ignore_service_area:
        say("")
        say(f"{payer.name} no longer sells health plans"
            + (f" (as of {payer.defunct_since})" if payer.defunct_since else "")
            + ".", 1)
        if payer.defunct_evidence:
            say(f"Evidence: {payer.defunct_evidence}", 1)
        say("This is not a discovery failure: there is no plan to find, "
            "anywhere.", 1)
        say("Re-run with --ignore-service-area to search anyway.", 1)
        return EXIT_CODES[Status.DEFUNCT]

    # -- 1c. payer has left this line of business ---------------------------
    # The third member of the same family as 1a and 1b: a correct answer that
    # arrives dressed as a failure. Oscar Health exited Medicare Advantage, so
    # there is no Oscar Part D formulary anywhere -- but the company still
    # trades, hioscar.com answers normally, and every tier therefore runs to
    # the end of its budget and reports a timeout. That reads as "the crawler
    # is too slow" when the truth is "the product does not exist". Say which,
    # and spend nothing.
    if getattr(payer, "has_exited", None) and payer.has_exited("medicare") \
            and not args.ignore_service_area:
        say("")
        say(f"{payer.name} no longer offers Medicare plans.", 1)
        if payer.notes:
            say(f"Evidence: {payer.notes.strip().splitlines()[0]}", 1)
        say("This is not a discovery failure: there is no Medicare formulary "
            "to find, in any ZIP.", 1)
        say("Re-run with --ignore-service-area to search anyway.", 1)
        return EXIT_NOT_OFFERED

    # -- 2. plan roster -----------------------------------------------------
    step(2, total_steps, "Building the plan roster")
    rows, notes = load_plan_roster(store, fetcher, settings, payer, year, geo_info,
                                   allow_download=not args.no_roster,
                                   registry=registry)
    for note in notes:
        say(note, 1)
    elsewhere = _LAST_ROSTER_NOTE.pop("not_in_county", None)
    if not rows and not elsewhere and geo_info.get("state_code"):
        # Nothing here and nothing anywhere in the state: see whether CMS
        # lists this payer at all this year before calling it a failure.
        nationwide = _query_plans(store, payer, year, {}, registry=registry)
        # Only for a payer we can name with confidence (curated). An ad-hoc
        # payer typed with --website may simply not be a Medicare carrier;
        # that run carries on in document-only mode as before.
        if not nationwide and known and roster_geo_health(store, year).get("plans", 0) > 0:
            say("")
            say(f"CMS's {year} plan landscape lists no Medicare plan for {payer.name} "
                f"anywhere in the country.", 1)
            say("It has most likely left (or never sold in) the Medicare market for "
                f"{year}. This is not a discovery failure.", 1)
            _write_status(out_dir, payer, zip5, year, "NOT_APPLICABLE",
                          f"no {year} Medicare plans in the CMS landscape")
            if not args.ignore_service_area:
                return EXIT_CODES[Status.NOT_APPLICABLE]
    if not rows and elsewhere is not None and not args.ignore_service_area:
        # Correct answer, not a failure: this payer sells nothing in the
        # ZIP's county. Say how many plans it sells elsewhere in the state.
        say("")
        say(f"{payer.name} sells no Medicare plan in {geo_info.get('county_name') or 'this county'}"
            f" ({zip5}), per CMS's plan landscape"
            + (f"; it sells {elsewhere} plan(s) elsewhere in {geo_info.get('state_code')}."
               if elsewhere else "."), 1)
        say("This is not a discovery failure: there is no plan to find in this ZIP.", 1)
        say("Re-run with --ignore-service-area to search the payer's site anyway, or "
            "use a ZIP inside its service area.", 1)
        _write_status(out_dir, payer, zip5, year, "NOT_IN_AREA",
                      f"no plans in {geo_info.get('county_name')}; {elsewhere} elsewhere "
                      f"in the state")
        return EXIT_NOT_OFFERED
    if not rows and elsewhere:
        say(f"(--ignore-service-area) none sold in this county; using the "
            f"{elsewhere} plan(s) it sells elsewhere in the state", 1)
        rows = _query_plans(store, payer, year,
                            {**geo_info, "county_fips": None, "county_name": None,
                             "county_fips_all": [], "county_names_all": []},
                            registry=registry)
    plans: List[Plan] = []
    for row in (rows[: args.max_plans] if args.max_plans else rows):
        try:
            plans.append(plan_from_row(row))
        except Exception:
            continue
    document_only = not plans
    if document_only:
        say("no plan roster available - switching to document-only mode", 1)
        say("(the payer's site is still crawled and its formulary docs still parsed)", 1)
        plans = [synthetic_plan(payer, year, geo_info)]
    else:
        say(f"{len(plans)} plan(s) to resolve"
            + (f" (capped by --max-plans {args.max_plans})"
               if args.max_plans and len(rows) > args.max_plans else ""), 1)
    store.upsert_plans(plans)

    # A fixed 600s is enough for 3 plans and nowhere near enough for 30. When
    # the user did not set --deadline, the budget grows with the roster (up
    # to 30 minutes), so a big ZIP is not cut off halfway through.
    if args.deadline is None and not clock.infinite and not document_only:
        wanted = min(1800.0, 120.0 + 45.0 * len(plans))
        if wanted > (clock.budget or 0):
            clock.budget = wanted
            say(f"time budget raised to {wanted:.0f}s for {len(plans)} plan(s) "
                f"(set --deadline to override)", 1)

    # -- 2a. skip plans CMS has already told us the drug list for -----------
    puf_rows: List[Dict[str, Any]] = []
    # Set when the government path could not even be attempted, so the run can
    # say so instead of failing silently. See the check below.
    puf_blind = False
    if not document_only and not args.url and want_drugs and not args.no_puf_check:
        # Both halves of the government path -- this pre-check and
        # govfallback's post-failure rescue -- look plans up by
        # `formulary_id`. The CMS *Landscape* file does not carry one; it is
        # the Part D *PUF's* own plan-information table that supplies
        # FORMULARY_ID. So on a database where the PUF has never been ingested
        # every plan has `formulary_id = None`, both halves return nothing for
        # every plan, and they do it *quietly* -- indistinguishable from "CMS
        # has no drug data for this plan" when the truth is "CMS was never
        # asked". That silence is why a shipped database sat at 5,979 plans,
        # none with a formulary_id, and 13,368 drug records, none from CMS,
        # while the government path was being reported as a working feature.
        # One line of output is the difference between a missing ingest and an
        # invisible one.
        if not any(p.formulary_id for p in plans):
            puf_blind = True
            say("")
            say("!! no plan in this roster carries a CMS formulary_id, so the "
                "government drug-data path cannot run at all.", 1)
            say("The CMS Landscape file does not supply formulary ids -- the "
                "Part D PUF does. Ingest it once:", 1)
            say("python -m formularyone.pipeline.cli sync-medicare "
                "--kind monthly --contract-year 2026", 2)
            say("Until then this run can only get drug data by scraping the "
                "payer's own site.", 1)
            say("")
        plans, puf_rows = split_puf_satisfied(store, plans, payer, geo_info, zip5)
        if puf_rows:
            say(f"{len(puf_rows)} plan(s) already have drug data on file from CMS's "
                f"own Part D filing -- no site visit needed for those", 1)
        if plans:
            say(f"{len(plans)} plan(s) still need a formulary document", 1)

    # -- 3. find + verify formulary URLs ------------------------------------
    step(3, total_steps, "Finding and verifying formulary documents")
    resolved = []

    if args.url:
        # The user handed us the link(s) -- verify and use them, no crawling.
        from formularyone.discovery.verify import verify_document
        from formularyone.models import FormularyDocument, PlanDocumentLink
        # ResolveResult is imported at module level now (the static-discovery
        # loop below needs it too) -- a second, local import of the same name
        # here would shadow that for the *entire* function body (Python scopes
        # a name as local to a function the moment any `import`/`from import`
        # binds it anywhere inside, regardless of which branch runs), which is
        # exactly what broke the `--url`-less path with `UnboundLocalError:
        # local variable 'ResolveResult' referenced before assignment`.
        plan = plans[0]
        for raw_url in args.url:
            url = raw_url.strip()
            say(f"using the URL you supplied: {url}", 1)
            resp = fetcher.get(url)
            if not resp.ok:
                say(f"fetch failed: HTTP {resp.status} {resp.error or ''}".strip(), 2)
                resolved.append((plan, ResolveResult(
                    plan_uid=plan.uid(), verification=Verification_(),
                    error=f"HTTP {resp.status} {resp.error or ''}".strip())))
                continue
            kind = resp.guess_kind()
            ver = verify_document(plan, resp.content, url=resp.final_url or url,
                                  kind=kind, settings=settings)
            doc = FormularyDocument(
                doc_id=resp.sha256, url=url, final_url=resp.final_url or url,
                kind=kind, payer_id=payer.payer_id, plan_year=year,
                byte_size=len(resp.content), sha256=resp.sha256,
                http_status=resp.status)
            store.upsert_document(doc)
            store.link_plan_document(PlanDocumentLink(
                plan_uid=plan.uid(), doc_id=doc.doc_id, method="manual",
                confidence=max(ver.confidence, 0.5), verification=ver))
            say(f"{kind}, {len(resp.content):,} bytes, "
                f"verification confidence {ver.confidence:.2f}"
                + ("" if ver.verified else "  (below threshold - using it anyway)"), 2)
            resolved.append((plan, ResolveResult(
                plan_uid=plan.uid(), document=doc, verification=ver,
                method="manual", candidates_considered=1)))
    else:
        # Static discovery gets at most half of what is left, ordinarily. The
        # browser agent after it is the higher-yield channel for JS-gated
        # payers, and a crawl that spends the whole budget guarantees the
        # agent never runs.
        #
        # `browser_priority` shrinks that share sharply instead. Real
        # evidence from a live sweep: UnitedHealthcare, Elevance, Centene,
        # Kaiser, Clover, SCAN and Allwell all hit BUDGET_SPENT at a 90s
        # deadline, then succeeded at 600s via the browser agent -- their
        # formularies are essentially unreachable through sitemap/site_crawl/
        # web_search at all, so giving those tiers half the run's budget on a
        # short deadline just guarantees the one channel that can win never
        # gets to run. The cheap tiers (structured_source, payer_adapter,
        # sibling_document) still get a real chance; it is specifically the
        # expensive, evidence-backed-hopeless crawl/search tiers being
        # shortchanged.
        static_clock = clock.child(static_discovery_fraction(payer), name="static discovery")
        # The resolver gets its own sub-budget so the tier ladder cannot run
        # long enough to starve the browser agent that follows it.
        resolver = FormularyResolver(store, fetcher, settings, registry=registry,
                                     deadline=static_clock)
        # A roster of N plans and a static-discovery share that only covers
        # M<N of them used to mean plans M+1..N were never resolved by *any*
        # tier and never appeared anywhere in this run's output -- not in
        # `resolved`, not in `unresolved`, not in the plans CSV. They simply
        # vanished the moment the clock ran out mid-roster, which is exactly
        # why an 8-plan Aetna roster in Manhattan was reported as "2 plans"
        # with no error, no BUDGET_SPENT note on those 6, nothing: the run
        # looked complete because nothing said otherwise. Every plan the
        # static loop does not reach is now recorded as its own explicitly
        # not-attempted `ResolveResult`, so it flows into `unresolved` below
        # exactly like a plan that was tried and failed -- eligible for the
        # browser agent and the government fallback, and visible in the
        # output instead of silently absent from it.
        # Learn from the first plans: when the static tiers produce nothing
        # at all for several plans in a row, they will produce nothing for
        # the rest either (same payer, same site). Handing the remaining
        # budget to the browser agent is what the 23 BUDGET_SPENT payers in
        # the 2026-09-25 sweep needed -- the static loop was spending it all.
        barren_streak = 0
        barren_limit = 3
        for i, plan in enumerate(plans, 1):
            if barren_streak >= barren_limit and len(plans) > barren_limit:
                remaining = plans[i - 1:]
                say(f"the static tiers found no usable document for {barren_streak} plans in a "
                    f"row; handing the other {len(remaining)} to the browser agent "
                    f"instead of repeating the same search", 1)
                for skipped_plan in remaining:
                    resolved.append((skipped_plan, ResolveResult(
                        plan_uid=skipped_plan.uid(), verification=Verification_(),
                        error="static tiers skipped: the same search found nothing "
                              "for the plans before this one")))
                break
            if static_clock.expired or clock.expired:
                remaining = plans[i - 1:]
                say(f"time budget for static discovery spent after {i - 1} "
                    f"plan(s); {len(remaining)} plan(s) not yet attempted -- "
                    f"moving on to the browser agent", 1)
                for skipped_plan in remaining:
                    resolved.append((skipped_plan, ResolveResult(
                        plan_uid=skipped_plan.uid(),
                        verification=Verification_(),
                        error="static discovery time budget exhausted before "
                             "this plan was attempted")))
                break
            label = (plan.plan_name or plan.uid())[:58]
            say(f"[{i}/{len(plans)}] {label}", 1)
            try:
                result = resolver.resolve(plan)
            except Exception as exc:  # noqa: BLE001
                say(f"failed: {type(exc).__name__}: {exc}", 2)
                continue
            result = _guard_result(plan, result, payer, registry, geo_info, year)
            barren_streak = 0 if result.document else barren_streak + 1
            if result.document and result.verification.verified:
                say(f"OK  {result.method}  conf={result.verification.confidence:.2f}", 2)
                say(f"{result.document.url}", 2)
            elif result.document:
                say(f"unverified (conf={result.verification.confidence:.2f}) "
                    f"{result.document.url}", 2)
            else:
                # Surface WHY: a 403/404 on every candidate looks identical to
                # "this payer has no formulary" unless the reason is printed.
                reasons = list(result.verification.reasons)[:2]
                say("no formulary document found"
                    + (f" ({result.error})" if result.error else ""), 2)
                for reason in reasons:
                    say(reason, 3)
                if result.candidates_considered == 0:
                    say("no candidate URLs were produced - run with --diagnose "
                        "to see which seed pages are reachable", 3)
            resolved.append((plan, result))
        for wall in getattr(resolver, "botwalls", []) or []:
            if not any(getattr(w, "vendor", None) == wall.vendor for w in botwalls):
                botwalls.append(wall)
        # Every way the run actually got bytes off this payer's site counts as
        # reach, not just the crawl tier. A payer whose verified seed is a
        # direct PDF never runs a crawl at all, so counting only `crawl_pages`
        # left `pages_reached` at 0 for a run that had just downloaded the
        # formulary -- and one stray 403 then still read as BLOCKED.
        pages_reached += reach_from_stats(getattr(resolver, "stats", None))
        # The resolver may have opened a browser context to get past a CDN
        # bot-block; give it back before the long extraction stage.
        resolver.close()

    found = [(p, r) for p, r in resolved if r.document]
    say("")
    say(f"{len(found)}/{len(resolved)} plan(s) have a formulary document", 1)

    # -- 3a. payer API adapter ---------------------------------------------
    # Some payers render their drug-guide table from a JSON API. Calling it
    # directly returns the same rows the "Find Drug Guide" button would, with
    # contract/PBP ids attached -- faster and more complete than any crawl.
    adapter_docs: List[Any] = []
    adapter_plans: List[Any] = []
    # Declared before the adapter stage because that stage already appends to
    # them (the --max-docs overflow rows), and the agent stage below reuses the
    # same accumulators.
    agent_docs: List[Any] = []
    agent_plan_rows: List[Dict[str, Any]] = []
    agent_plans_found: List[Any] = []
    agent_also_for: Dict[str, List[str]] = {}
    # url -> why the document's own content says it is the wrong one
    content_rejects: Dict[str, str] = {}
    # The roster's line of business: what an untagged site document must match.
    roster_lob = ("medicare_pdp" if plans and all(
        getattr(p.key, "lob", "") == "medicare_pdp" for p in plans) else
        "medicare_advantage" if plans and all(
            getattr(p.key, "lob", "") == "medicare_advantage" for p in plans) else
        "medicare")
    agent_also_names: Dict[str, List[str]] = {}
    # `plans` is what's left after step 2a pulled out anything CMS's own
    # filing already answers; if that emptied it out entirely, there is
    # nothing left for either the adapter or the browser agent to look for.
    if plans and not args.url and not args.no_adapter:
        try:
            from formularyone.adapters.base import get_adapter
            adapter = get_adapter(payer.payer_id, fetcher, settings,
                                  progress=lambda m, i=1: say(m, i))
        except Exception:
            adapter = None
        if adapter is not None:
            say("")
            title = f"Payer API adapter: {adapter.name}"
            say(title, 0)
            say("-" * (len(title) + 2), 0)
            try:
                res = adapter.fetch(year, zip5=zip5,
                                    state=geo_info.get("state_code"))
                for err in res.errors[:3]:
                    say(err, 1)
                adapter_plans = res.plans
                wanted = [d for d in res.documents()
                          if d.language == "english"
                          and (args.all_docs or d.kind == "comprehensive")]
                adapter_docs = wanted
                say(f"{len(res.plans)} plan(s), {len(wanted)} drug-list document(s)", 1)
                if args.max_docs and len(adapter_docs) > args.max_docs:
                    # Record every URL we found, but only parse the first N.
                    for extra in adapter_docs[args.max_docs:]:
                        agent_plan_rows.append({
                            "payer_name": payer.name,
                            "plan_name": extra.plan_name or extra.group or extra.label or "",
                            "plan_type": extra.plan_type or "",
                            "contract_id": extra.contract_id or "",
                            "plan_id": extra.plan_id or "",
                            "segment_id": "", "plan_year": year,
                            "state": geo_info.get("state_code") or "",
                            "county": geo_info.get("county_name") or "",
                            "zip_code": zip5 or "", "formulary_id": "",
                            "formulary_url": extra.url, "url_confidence": 0.95,
                            "url_method": "payer_api", "verified": True,
                            "drug_record_count": 0, "document_sha256": "",
                            "extract_status": f"url only (--max-docs {args.max_docs})",
                        })
                    adapter_docs = adapter_docs[:args.max_docs]
                    say(f"parsing the first {args.max_docs}; the rest are written "
                        f"as URLs only", 1)
            except Exception as exc:  # noqa: BLE001
                say(f"adapter failed: {type(exc).__name__}: {exc}", 1)

    # -- 3b. browser agent --------------------------------------------------
    # Static crawling only sees what plain HTML exposes. Payer sites gate the
    # real drug guides behind a ZIP form, a plan-type dropdown and a submit
    # button, so when nothing verified turns up we hand the job to a browser
    # that works the navigation out for itself (and remembers it next time).
    #
    # Whether *any* plan anywhere got a "verified" hit (the old gate: a bare
    # `not verified_found` over every plan in `found`) says nothing about
    # whether the *other* plans in an N-plan roster are covered. One HTML
    # false positive on plan #1 of an 8-plan Aetna roster (its top "verified"
    # sitemap candidate was an ACA marketing page, not a formulary -- see
    # `_is_reliable_hit`) used to read as "nothing left to do" and silently
    # abandon plans #2-8 regardless of how much budget remained. The gate is
    # per-roster coverage now: a plan only counts as covered when it has a
    # verified document of a kind that could plausibly hold drug rows.
    still_need = _plans_still_needing_discovery(plans, resolved)
    # The payer-API adapter is not one all-or-nothing result either. It used
    # to be treated as one: `not adapter_docs` cancelled the browser agent
    # the moment the adapter found *anything*, anywhere -- so Humana's
    # Group Medicare table (69 real documents, none of them matched to a
    # CMS contract/plan id by design) silently counted as "this payer is
    # done" and took 5 of a real 7-plan Manhattan roster's specific plans
    # off the table with it, live-verified 2026-09-15. Only an adapter
    # document/plan actually tagged with *this* plan's contract/PBP id
    # covers it -- see `_adapter_plan_tokens`.
    adapter_tokens = _adapter_plan_tokens(adapter_docs, adapter_plans)
    if adapter_tokens:
        before = len(still_need)
        still_need = [p for p in still_need
                     if _plan_token(p) not in adapter_tokens]
        covered = before - len(still_need)
        if covered:
            say(f"{covered} plan(s) already covered by the payer API adapter", 1)
    if still_need and len(still_need) < len(plans):
        say(f"{len(still_need)} of {len(plans)} plan(s) still lack a "
            f"reliable document", 1)
    use_agent = args.agent
    if use_agent is None:
        # Nothing left in `still_need` (either step 2a satisfied everything
        # from CMS's own filing, the static tier found a reliable document
        # for every plan, or the adapter's own contract/PBP-tagged output
        # covered the rest) means there is no unresolved plan for the
        # browser to go find.
        use_agent = (bool(still_need) and not args.url)
    if use_agent:
        step_label = ("Browser agent: working out this payer's navigation"
                      if still_need else "Browser agent (forced)")
        say("")
        say(step_label, 0)
        say("-" * (len(step_label) + 2), 0)
        try:
            from formularyone.agent.run import discover_with_browser
            from formularyone.llm import get_llm
            # Deterministic by default: no LLM is constructed or called unless
            # FORMULARYONE_LLM explicitly names a provider.
            llm = get_llm()
            if llm.available:
                say(f"LLM assist enabled ({llm.provider}) via FORMULARYONE_LLM", 1)
            else:
                llm = None
                say("navigating with deterministic rules (no LLM, no API calls)", 1)
            # The agent is told exactly which plans CMS says this payer sells
            # here, so it can tell "found the roster" from "found one plan",
            # and where the ZIP is, so state/county pickers get real answers.
            expected_tokens = [t for t in (_plan_token_str(p) for p in still_need) if t]
            expected_names = {t: (p.plan_name or "") for p in still_need
                              for t in [_plan_token_str(p)] if t}
            discovery = discover_with_browser(
                payer, year, zip5=zip5, settings=settings, llm=llm,
                headless=not args.show_browser, deadline=clock,
                want_plans=bool(zip5), progress=lambda m, i=1: say(m, i),
                geo=geo_info, expected_plans=expected_tokens,
                expected_names=expected_names)
            agent_also_for.update({d.url: list(d.also_for) for d in discovery.docs
                                   if getattr(d, "also_for", None)})
            agent_also_names.update({d.url: list(d.also_names) for d in discovery.docs
                                     if getattr(d, "also_names", None)})
            for err in discovery.errors[:3]:
                say(err, 1)
            for wall in discovery.botwalls:
                if not any(getattr(w, "vendor", None) == wall.vendor
                           for w in botwalls):
                    botwalls.append(wall)
            if discovery.blocked:
                say("bot protection refused the browser too: "
                    + ", ".join(sorted({str(w) for w in discovery.botwalls})), 1)
            if discovery.plans:
                say(f"plans discovered on site: "
                    + ", ".join(p.contract_plan or p.name or "?"
                                for p in discovery.plans[:8]), 1)
            agent_plans_found = discovery.plans
            agent_docs = [d for d in discovery.docs if d.downloaded]
            # Prior-authorization and step-therapy companions are criteria
            # documents, not drug lists -- parsing them just trips the QA gate.
            comprehensive = [d for d in agent_docs if d.kind == "comprehensive"]
            if comprehensive and not args.all_docs:
                skipped = len(agent_docs) - len(comprehensive)
                agent_docs = comprehensive
                if skipped:
                    say(f"({skipped} prior-auth/step-therapy companion docs skipped; "
                        f"use --all-docs to parse them too)", 1)
            if agent_docs:
                say(f"{len(agent_docs)} document(s) downloaded via the browser", 1)
                if discovery.used_recipe:
                    say("(replayed a saved navigation recipe - no LLM needed)", 1)
            else:
                say("the browser agent did not reach a downloadable drug guide", 1)
        except Exception as exc:  # noqa: BLE001
            say(f"browser agent unavailable: {type(exc).__name__}: {exc}", 1)
            say("install it with:  pip install playwright && playwright install chromium", 1)

    # -- 4. extract drug rows ----------------------------------------------
    # Discovery is over: whatever is left of the clock, including the reserve
    # that was held back for exactly this, now belongs to parsing and output.
    clock.release_reserve()
    drug_rows: List[Dict[str, Any]] = []
    counts_by_key: Dict[str, int] = {}

    def collect(records, url: str, key: str) -> None:
        for rec in records:
            drug_rows.append({
                "formulary_url": url,
                "drug_name": rec.drug_name_raw,
                "drug_tier": rec.tier if rec.tier is not None else rec.tier_raw,
                "requirements": rec.requirements_raw or "",
                "prior_auth": rec.prior_auth,
                "step_therapy": rec.step_therapy,
                "quantity_limit": rec.quantity_limit,
                "quantity_limit_amount": rec.quantity_limit_amount or "",
                "quantity_limit_days": rec.quantity_limit_days or "",
                "part_b_vs_d": rec.part_b_vs_d,
                "limited_access": rec.limited_access,
                "specialty": rec.specialty,
                "therapeutic_class": rec.therapeutic_class or "",
                "page_no": rec.page_no or "",
                "rxcui": rec.rxcui or "",
                "formulary_key": key,
            })

    # Plans step 2a already satisfied from CMS's own filing: their drug rows
    # were already sitting in the database, so fold them into the same
    # drug-level output now, before anything the crawl/adapter/agent found.
    for prow in puf_rows:
        records = prow.pop("_puf_records", [])
        key = prow.get("formulary_id") or ""
        counts_by_key[key] = len(records)
        collect(records, "", key)

    # -- 4a. ask CMS for whatever the payer's site would not give us --------
    # Step 2a skips discovery for plans CMS has *already* told us about. This
    # is the other half, and the one that matters for a payer that cannot be
    # scraped at all: the plans discovery just failed on. A bot wall, a stale
    # seed or a spent budget used to mean the run wrote nothing for those
    # plans -- while CMS publishes their drug lists monthly, for free, with
    # nothing to scrape and no wall in the way. The government copy was always
    # there; nothing ever went and got it.
    #
    # Coverage here is not marginal. CMS's 2026 PUF methodology covers every
    # local MA-PD (contract H), regional MA-PD (R) and standalone PDP (S),
    # excluding only non-Part D, PACE, employer-sponsored (EGWP) and
    # demonstration plans -- so for Medicare Part D this is close to the whole
    # universe, including the payers no crawler will ever reach.
    gov_rows: List[Dict[str, Any]] = []
    if want_drugs and not args.url and not args.no_gov_fallback:
        unresolved = [pl for pl, res in resolved if not res.document]
        if unresolved:
            def _sync_part_d():
                from formularyone.sources.cms_part_d import CmsPartDSource
                say("no document for some plans -- asking CMS directly", 1)
                return CmsPartDSource(store, fetcher, settings=settings).sync(
                    kind="monthly", contract_year=year)

            def _refresh_ids(plan_list):
                # CMS keys plans by contract/plan/segment, and it is the PUF's
                # own plan-information table that supplies FORMULARY_ID. On a
                # database that has never ingested it the roster carries none,
                # so re-read them now that it does -- otherwise the run
                # downloads the answer and has no key to look it up by.
                uids = [pl.uid() for pl in plan_list]
                if not uids:
                    return
                marks = ",".join("?" for _ in uids)
                found_ids = store.query(
                    "SELECT plan_uid, formulary_id FROM plans "
                    "WHERE plan_uid IN (%s)" % marks, uids)
                by_uid = {r["plan_uid"]: r.get("formulary_id")
                          for r in found_ids}
                for pl in plan_list:
                    if not pl.formulary_id and by_uid.get(pl.uid()):
                        pl.formulary_id = by_uid[pl.uid()]

            fallback = government_fallback(
                store, unresolved, payer, geo_info, zip5,
                ingest_part_d=None if args.no_roster else _sync_part_d,
                refresh_formulary_ids=_refresh_ids)
            for fb_note in fallback.notes:
                say(fb_note, 1)
            for grow in fallback.rows:
                records = grow.pop("_gov_records", [])
                gov_key = grow.get("formulary_id") or ""
                counts_by_key[gov_key] = len(records)
                collect(records, "", gov_key)
            gov_rows = fallback.rows

    # Adapter documents are plain URLs; download them like any other document.
    if adapter_docs:
        for adoc in adapter_docs:
            agent_docs.append(_AdapterDocShim(adoc))
    # Same rule as the static tiers: a document the agent or the payer API
    # found is used only if it can be this ZIP's Medicare formulary.
    kept_docs: List[Any] = []
    for adoc in agent_docs:
        reason = _guard_doc(adoc, payer, registry, geo_info, year, roster_lob)
        if reason:
            say(f"rejected {adoc.url[:90]} -- {reason}", 1)
            agent_plan_rows.append(_rejected_row(adoc, payer, geo_info, zip5, year, reason))
            continue
        kept_docs.append(adoc)
    agent_docs = kept_docs

    if agent_docs and not want_drugs:
        for adoc in agent_docs:
            agent_plan_rows.append({
                "payer_name": payer.name,
                "plan_name": (getattr(adoc, "plan_name", None) or adoc.group
                              or adoc.label or "formulary document"),
                "plan_type": getattr(adoc, "plan_type", None) or adoc.group or "",
                "contract_id": getattr(adoc, "contract_id", None) or "",
                "plan_id": getattr(adoc, "plan_id", None) or "",
                "segment_id": "", "plan_year": year,
                "state": geo_info.get("state_code") or "",
                "county": geo_info.get("county_name") or "",
                "zip_code": zip5 or "", "formulary_id": "",
                "formulary_url": adoc.url,
                "url_confidence": round(adoc.score, 3),
                "url_method": ("payer_api" if isinstance(adoc, _AdapterDocShim)
                               else "browser_agent"),
                "verified": True, "drug_record_count": 0,
                "document_sha256": "", "extract_status": "not requested",
            })

    if want_drugs and (found or agent_docs):
        step(4, total_steps, "Extracting drug records from the documents")
        extractor = DocumentExtractor(store, fetcher, settings)

        # Documents the browser agent already downloaded: parse straight from
        # disk. No refetch, so the CDN never gets a second chance to say no.
        from formularyone.models import FormularyDocument as _FD
        for adoc in agent_docs:
            label = adoc.label or Path(adoc.url).name
            say(f"{label[:70]}" + (f"  [{adoc.group}]" if adoc.group else ""), 1)
            source_method = ("payer_api" if isinstance(adoc, _AdapterDocShim)
                             else "browser_agent")

            def row_for(status: str, count: int = 0) -> Dict[str, Any]:
                """A found formulary URL is the primary deliverable, so every
                discovered document gets a row whether or not the drug table
                parses. `extract_status` says which happened."""
                return {
                    "payer_name": payer.name,
                    "plan_name": (getattr(adoc, "plan_name", None) or adoc.group
                                  or adoc.label or "formulary document"),
                    "plan_type": getattr(adoc, "plan_type", None) or adoc.group or "",
                    "contract_id": getattr(adoc, "contract_id", None) or "",
                    "plan_id": getattr(adoc, "plan_id", None) or "",
                    "segment_id": "",
                    "plan_year": year,
                    "state": geo_info.get("state_code") or "",
                    "county": geo_info.get("county_name") or "",
                    "zip_code": zip5 or "",
                    "formulary_id": "",
                    "formulary_url": adoc.url,
                    "url_confidence": round(adoc.score, 3),
                    "url_method": source_method,
                    "verified": True,
                    "drug_record_count": count,
                    "document_sha256": adoc.sha256 or "",
                    "extract_status": status,
                }

            if isinstance(adoc, _AdapterDocShim) and not adoc.ensure_local(fetcher, settings):
                say(f"download failed: {adoc.error}", 2)
                agent_plan_rows.append(row_for(f"download failed: {adoc.error}"))
                continue
            reason = _guard_doc(adoc, payer, registry, geo_info, year, roster_lob,
                                path=adoc.local_path)
            if reason:
                say(f"rejected after reading it: {reason}", 2)
                agent_plan_rows.append(_rejected_row(adoc, payer, geo_info, zip5, year,
                                                     reason))
                continue
            doc = _FD(doc_id=adoc.sha256 or _FD.id_for_url(adoc.url), url=adoc.url,
                      final_url=adoc.url, kind="pdf" if str(adoc.local_path).endswith(".pdf")
                      else "unknown", payer_id=payer.payer_id, plan_year=year,
                      byte_size=adoc.size, sha256=adoc.sha256,
                      local_path=adoc.local_path, title=adoc.label)
            store.upsert_document(doc)
            key = doc.doc_id
            try:
                extraction = extractor.extract(doc, formulary_key=key, persist=True)
            except Exception as exc:  # noqa: BLE001
                say(f"extraction failed: {type(exc).__name__}: {exc}", 2)
                agent_plan_rows.append(row_for(f"extraction error: {type(exc).__name__}"))
                continue
            if extraction.error:
                say(f"{extraction.error}", 2)
                agent_plan_rows.append(row_for(extraction.error))
                continue
            counts_by_key[key] = len(extraction.records)
            say(f"OK  {len(extraction.records)} drug rows", 2)
            collect(extraction.records, adoc.url, key)
            agent_plan_rows.append(row_for("ok", len(extraction.records)))

        seen_docs: Dict[str, str] = {}
        static_docs = found
        if agent_docs:
            # The adapter/agent found real drug lists, so an unverified crawl
            # hit is almost certainly the wrong document (a transition policy,
            # an ANOC). Parsing it only produces QA noise.
            static_docs = [(p, r) for p, r in found if r.verification.verified]
            skipped = len(found) - len(static_docs)
            if skipped:
                say(f"({skipped} unverified crawl result(s) skipped -- the payer "
                    f"source above is authoritative)", 1)
        for plan, result in static_docs:
            doc = result.document
            if doc.doc_id in seen_docs:
                continue  # many plans share one PDF - parse it once
            say(f"{Path(doc.url).name[:70]}", 1)
            try:
                fresh = extractor.ingest_url(doc.url, payer_id=payer.payer_id,
                                             plan_year=year)
                from formularyone.doc_guard import judge, plan_facts, read_head
                facts = plan_facts(plan)
                verdict = judge(doc.url, getattr(doc, "title", None), lob=facts["lob"],
                                state=facts["state"] or geo_info.get("state_code"),
                                year=facts["year"] or year, payer=payer,
                                registry=registry,
                                text=read_head(getattr(fresh, "local_path", None)))
                if verdict.rejected:
                    say(f"rejected after reading it: {verdict.summary()}", 2)
                    content_rejects[doc.url] = f"rejected {doc.url} -- {verdict.summary()}"
                    seen_docs[doc.doc_id] = ""
                    continue
                store.upsert_document(fresh)
                key = plan.formulary_id or fresh.doc_id
                extraction = extractor.extract(fresh, formulary_key=key, persist=True)
            except Exception as exc:  # noqa: BLE001
                say(f"extraction failed: {type(exc).__name__}: {exc}", 2)
                continue
            seen_docs[doc.doc_id] = key
            if extraction.error:
                say(f"{extraction.error}", 2)
                continue
            n = len(extraction.records)
            counts_by_key[key] = n
            flag = "OK " if extraction.qa.passed else "QA FAILED - not saved:"
            say(f"{flag} {n} drug rows"
                + ("" if extraction.qa.passed
                   else " " + ", ".join(extraction.qa.hard_failures[:3])), 2)
            if not extraction.qa.passed:
                continue
            collect(extraction.records, doc.url, key)

    # -- 5. write outputs ---------------------------------------------------
    step(total_steps, total_steps, "Writing results")
    plan_rows: List[Dict[str, Any]] = []
    for plan, result in resolved:
        doc = result.document
        key = plan.formulary_id or (doc.doc_id if doc else "")
        geo = plan.geo[0] if plan.geo else None
        plan_rows.append({
            "payer_name": plan.payer_name or payer.name,
            "plan_name": plan.plan_name,
            "plan_type": plan.plan_type or "",
            "contract_id": plan.key.contract_id or "",
            "plan_id": plan.key.plan_id or "",
            "segment_id": plan.key.segment_id or "",
            "plan_year": plan.key.plan_year,
            "state": (geo.state_code if geo else geo_info.get("state_code")) or "",
            "county": (geo.county_name if geo else geo_info.get("county_name")) or "",
            "zip_code": zip5 or "",
            "formulary_id": plan.formulary_id or "",
            "formulary_url": doc.url if doc else "",
            "url_confidence": round(result.verification.confidence, 3) if doc else "",
            "url_method": result.method or "",
            "verified": bool(result.verification.verified),
            "drug_record_count": counts_by_key.get(key, 0),
            "document_sha256": (doc.sha256 or "") if doc else "",
            "document_kind": (doc.kind or "unknown") if doc else "",
            "extract_status": (content_rejects.get(doc.url, "") if doc
                               else (result.error or "")),
        })
        if doc and doc.url in content_rejects:
            # The file itself said it is not this plan's Medicare formulary.
            plan_rows[-1].update({"formulary_url": "", "url_confidence": "",
                                  "verified": False, "document_sha256": ""})

    # Plans satisfied straight from CMS's own filing (step 2a) never entered
    # the resolver, so they are not in `resolved` -- add their rows here.
    plan_rows.extend(puf_rows)
    # ... and the plans CMS rescued after discovery came back empty (4a).
    plan_rows.extend(gov_rows)

    # Agent-found documents are real results even when there is no CMS plan
    # roster to attach them to, so they get their own rows rather than being
    # dropped for want of a contract id.
    scrub_unreliable_urls(plan_rows)

    # One row per plan the payer sells in this ZIP -- found or not -- with a
    # document attached only on evidence (its plan id, or an unambiguous
    # plan-name match). See formularyone/reconcile.py for why the old
    # "keep only rows with a URL, give every site plan card the best PDF"
    # assembly turned a 30-plan ZIP into one row.
    from formularyone.reconcile import coverage_summary, merge_plan_rows
    if document_only:
        roster_rows = [r for r in plan_rows if r.get("formulary_url")
                       or r.get("drug_record_count")]
    else:
        roster_rows = plan_rows
    def _accept(plan_row: Dict[str, Any], doc_row: Dict[str, Any]) -> Optional[str]:
        from formularyone.doc_guard import judge
        ptype = (plan_row.get("plan_type") or "").upper()
        verdict = judge(doc_row.get("formulary_url") or "",
                        " ".join(x for x in (doc_row.get("plan_name"),
                                             doc_row.get("plan_type")) if x) or None,
                        lob="medicare_pdp" if "PDP" in ptype else "medicare_advantage",
                        state=plan_row.get("state") or geo_info.get("state_code"),
                        year=year, payer=payer, registry=registry)
        return verdict.summary() if verdict.rejected else None

    document_rows: List[Dict[str, Any]] = []
    plan_rows = merge_plan_rows(roster_rows, agent_plan_rows, also_for=agent_also_for,
                                also_names=agent_also_names,
                                site_plans=agent_plans_found, accept=_accept,
                                extras_out=None if document_only else document_rows)
    if document_only and agent_plans_found:
        # No CMS roster to anchor on: the plan ids read off the site are the
        # best list we have. They are listed, but never handed another plan's
        # document.
        have = {f"{r.get('contract_id')}-{r.get('plan_id')}" for r in plan_rows}
        for found_plan in agent_plans_found:
            token = (found_plan.contract_plan or "").strip()
            contract, _, pbp = token.partition("-")
            if not token or token in have:
                continue
            plan_rows.append({
                "payer_name": payer.name,
                "plan_name": found_plan.name or token,
                "plan_type": found_plan.plan_type or "",
                "contract_id": contract, "plan_id": pbp, "segment_id": "",
                "plan_year": year, "state": geo_info.get("state_code") or "",
                "county": geo_info.get("county_name") or "", "zip_code": zip5 or "",
                "formulary_id": "", "formulary_url": "", "url_confidence": "",
                "url_method": "browser_agent (plan card)", "verified": False,
                "drug_record_count": 0, "document_sha256": "",
                "extract_status": "plan listed on the payer's site; no document of "
                                  "its own was found",
            })
    coverage = coverage_summary(plan_rows)

    written = write_outputs(out_dir, payer, zip5, plan_rows, drug_rows,
                            document_rows=document_rows)
    elapsed = time.time() - started

    # These have to be computed *before* the summary is printed, not just
    # before the verdict: `len(found)` -- the "X/Y plan(s) have a formulary
    # document" count from step 3 -- is a PRE-scrub number, taken before
    # `scrub_unreliable_urls` (above) had a chance to throw out whatever
    # turned out to be a landing/marketing page rather than a real formulary.
    # Live-verified 2026-09-15: Capital Blue Cross printed "formulary docs
    # found : 25" in this summary and then "NO_DOCUMENT: found no drug list
    # on it" two lines later -- both true of *different* counts (25 pre-scrub
    # candidates, 0 post-scrub survivors), but printed as if they were the
    # same number, which reads as the tool contradicting itself. Using the
    # same post-scrub `site_hits`/`rejected` for both the summary line and
    # the verdict is the fix -- they must always agree, because a user is
    # not meant to have to know which number is "real".
    site_hits, gov_hits = split_hits(plan_rows)
    real_hits = site_hits + gov_hits
    rejected = [r for r in plan_rows if r.get("extract_status", "").startswith("rejected")]

    say("")
    print("=" * 64)
    say(f"Done in {elapsed:.1f}s")
    say(f"plans processed      : {len(plan_rows)}")
    if coverage.get("plans"):
        say(f"plans in this ZIP    : {coverage['plans']}  "
            f"({coverage['with_document']} with their own document, "
            f"{coverage['with_drug_rows']} with drug rows, "
            f"{coverage['without_answer']} still without an answer)")
    if puf_rows:
        say(f"from CMS's own filing: {len(puf_rows)} plan(s), no site visit needed")
    say(f"formulary docs found : {len(site_hits) + len(agent_docs)}"
        + (f"  ({len(agent_docs)} via "
           + ("the payer API" if any(isinstance(d, _AdapterDocShim) for d in agent_docs)
              else "the browser agent") + ")" if agent_docs else ""))
    if rejected:
        say(f"  ({len(rejected)} candidate(s) rejected as a landing/marketing "
            f"page, not a formulary -- see extract_status in the plans CSV)")
    say(f"drug rows extracted  : {len(drug_rows)}")
    for label, path in written.items():
        say(f"{label:<20} : {path}")
    print("=" * 64)

    # -- the verdict --------------------------------------------------------
    # One pass/fail bit cannot distinguish "this payer sells nothing in your
    # ZIP" from "Akamai refused us" from "the PDF would not parse", and those
    # three need completely different fixes. So the run says which it was, and
    # exits with a code a batch harness can branch on.
    # A row counts as resolved on a real URL *or* on drug data CMS's own Part
    # D filing already supplied (step 2a; no URL to show for that one, and it
    # does not need one).
    # A row resolved on a real document and a row resolved from CMS's own
    # filing are both real answers, but they are not the same answer, and the
    # verdict has to be able to tell them apart: "we got the drug list from
    # the government because the site refused us" is a different thing to fix
    # than "we scraped the site successfully".
    outcome = classify(
        urls=len(site_hits),
        rows=len(drug_rows),
        plans=len(plan_rows),
        plans_resolved=len(real_hits),
        gov_plans=len(gov_hits),
        want_drugs=want_drugs,
        browser_missing=not browser_ok,
        botwalls=botwalls,
        pages_reached=pages_reached,
        budget_spent=clock.dead or clock.expired,
        qa_failed=len(rejected),
        elapsed=elapsed,
        evidence=_run_evidence(botwalls, puf_blind, payer=payer),
    )

    say("")
    for line in outcome.lines():
        say(line)
    if not clock.infinite:
        say(f"(used {elapsed:.0f}s of a {clock.budget:.0f}s budget)", 1)

    if not real_hits:
        say("")
        say("Other things to try, in order:")
        say("1. see exactly what happened:", 1)
        say(f"python formulary_scraper.py --payer \"{payer.name}\" --diagnose", 2)
        say("2. if you already know the PDF link, just use it:", 1)
        say("python formulary_scraper.py --payer \"%s\" --url \"https://...pdf\""
            % payer.name, 2)
        say("3. if the seeds are stale, open the payer's drug-list page in a", 1)
        say("browser and pass it with --website", 2)
        say("4. if the run ran out of time, raise it: --deadline 1200", 1)

    # The machine-readable twin of the block above, so a sweep across many
    # payers can be tabulated without parsing prose.
    try:
        (out_dir / "run_status.json").write_text(
            json.dumps({"payer": payer.name, "zip": zip5, "year": year,
                        **outcome.as_dict()}, indent=2), encoding="utf-8")
    except Exception:
        pass

    return outcome.exit_code


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\ninterrupted")
        raise SystemExit(130)
