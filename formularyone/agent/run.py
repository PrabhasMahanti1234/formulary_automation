"""High-level entry point: point the browser agent at a payer and get results.

This is the bridge between the navigation agent and the rest of the pipeline.
It runs the two goals (find the plans, find the drug guides), downloads the
documents *through the browser context* so CDN protection and session cookies
stop being a problem, and hands back local file paths the normal extractor can
parse without touching the network again.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from ..botwall import BotWall
from ..config import Settings, get_settings
from ..deadline import Deadline
from ..discovery.registry import PayerRecipe
from ..probe import Probe, probe_urls, reachable_urls
from .browser_session import BrowserSession, BrowserUnavailable
from .forms import form_frontier, submit_candidates
from .goals import (
    MIN_FORMULARY_SCORE, DiscoveredDoc, DiscoveredPlan, extract_docs,
    extract_plans,
)
from .navigator import Navigator
from .page_state import PageSnapshot
from .recipe import RecipeStore

# Paths payers commonly use, tried after the curated seeds when those run dry.
COMMON_PLAN_PATHS = ("/plans", "/shop", "/medicare/shop", "/medicare/plans",
                     "/find-a-plan", "/medicare")
COMMON_DRUG_PATHS = ("/pharmacy/medicare-drug-list", "/drug-guides", "/drug-guide",
                     "/formulary", "/pharmacy", "/drug-list", "/medicare-drug-list",
                     "/pharmacy/drug-list", "/medicare/prescription-drug-coverage")

PLAN_HINT = ("plan", "shop", "find", "medicare")
DRUG_HINT = ("drug", "formular", "pharmac", "prescription", "guide", "medicat")

_CONTRACT_PLAN_RE = re.compile(r"([A-Z]\d{4})\s*[-\u2013]?\s*(\d{3})", re.I)

# A link worth following on an otherwise empty page. Deliberately generous:
# the dead-page check exists to skip error pages and marketing landings, not
# to second-guess the navigator about which link is the right one.
_PROMISING_LINK_RE = re.compile(
    r"drug|formular|pharmac|prescription|medicat|plan|shop|coverage|medicare|"
    r"medicaid|guide|document|benefit", re.I)


def split_contract_plan(token: Optional[str]) -> tuple:
    """``"H5970-031"`` -> ``("H5970", "031")``; anything else -> (None, None)."""
    match = _CONTRACT_PLAN_RE.search(token or "")
    if not match:
        return None, None
    return match.group(1).upper(), match.group(2)


@dataclass
class AgentDoc:
    """A formulary document the agent found and (usually) downloaded."""
    url: str
    label: Optional[str] = None
    group: Optional[str] = None
    kind: str = "other"
    score: float = 0.0
    local_path: Optional[str] = None
    sha256: Optional[str] = None
    size: Optional[int] = None
    error: Optional[str] = None
    # Filled in when the document came from drilling into one plan's page, so
    # the exported rows can be plan-level instead of payer-level. The scraper
    # reads these off whatever document object it is handed, via getattr.
    contract_id: Optional[str] = None
    plan_id: Optional[str] = None
    plan_name: Optional[str] = None
    # Other plans ("H1234-002", ...) whose own page linked this same document.
    also_for: List[str] = field(default_factory=list)
    # ...and other plans known only by NAME (a plan picker's option labels).
    also_names: List[str] = field(default_factory=list)

    @property
    def downloaded(self) -> bool:
        return bool(self.local_path)


@dataclass
class BrowserDiscovery:
    plans: List[DiscoveredPlan] = field(default_factory=list)
    docs: List[AgentDoc] = field(default_factory=list)
    transcripts: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    used_llm: bool = False
    used_recipe: bool = False
    steps_taken: int = 0
    # The CMS roster tokens this run was asked to cover, and which of them
    # ended up with a document of their own.
    expected: List[str] = field(default_factory=list)
    covered: Dict[str, List[str]] = field(default_factory=dict)
    inferred_urls: int = 0
    # Bot mitigation seen during this run. Present-and-empty-handed is a very
    # different report from absent-and-empty-handed, and the caller needs to
    # say BLOCKED rather than "no formulary found".
    botwalls: List[BotWall] = field(default_factory=list)
    budget_spent: bool = False

    @property
    def ok(self) -> bool:
        return bool(self.docs or self.plans)

    @property
    def blocked(self) -> bool:
        return any(w.solid for w in self.botwalls)


def _rank_seeds(seeds: Sequence[str], hints: Sequence[str]) -> List[str]:
    def score(url: str) -> float:
        low = url.lower()
        return -sum(2.0 if hint in low else 0.0 for hint in hints)
    return sorted(dict.fromkeys(seeds), key=score)


def _candidate_starts(payer: PayerRecipe, hints: Sequence[str],
                      common_paths: Sequence[str]) -> List[str]:
    starts = _rank_seeds(list(payer.seeds), hints)
    roots = [f"https://{d.lstrip('.')}" for d in (payer.domains or [])]
    for root in roots:
        starts.append(root + "/")
        for path in common_paths:
            starts.append(root + path)
    seen, out = set(), []
    for url in starts:
        if url not in seen:
            seen.add(url)
            out.append(url)
    return out


def _reachable_starts(session: Any, urls: Sequence[str], limit: int,
                      settings: Optional[Settings] = None,
                      deadline: Optional[Deadline] = None,
                      walls: Optional[List[BotWall]] = None,
                      report: Optional[Callable[[str, int], None]] = None
                      ) -> List[str]:
    """Drop start URLs that do not resolve, before spending navigation runs.

    Guessed paths (/pharmacy, /drug-list, ...) mostly 404. Each one used to
    consume a slot in the start budget and a full navigation loop, so the real
    page further down the list was never reached.

    Two changes over the original serial version, and the second matters more
    than the first:

    * These probes are **concurrent**. Eleven independent requests to mostly
      different hosts have no reason to queue behind each other, and turning
      that sum into a maximum is worth ~40s per payer on its own.
    * A 403 still counts as **reachable**. The CDN answering "no" proves the
      host and path exist, and the browser -- with cookies and a real TLS
      fingerprint -- often gets in where a bare client does not. Treating 403
      as dead would discard precisely the payers that need the browser.

    Any bot wall the probes see is recorded in ``walls`` rather than acted on
    here, so the caller can decide whether the whole channel is hopeless.
    """
    settings = settings or get_settings()
    urls = list(urls)
    if not urls:
        return []
    budget = None
    if deadline is not None and not deadline.infinite:
        # Never let reconnaissance eat more than a fifth of what is left --
        # it exists to save time, not to spend it.
        budget = max(4.0, deadline.spendable * 0.2)
    probes = probe_urls(urls, timeout=float(getattr(settings, "probe_timeout", 8)),
                        workers=int(getattr(settings, "probe_workers", 8)),
                        user_agent=settings.user_agent, budget=budget)
    if walls is not None:
        for probe in probes.values():
            if probe.blocked and not any(w.vendor == probe.botwall.vendor
                                         for w in walls):
                walls.append(probe.botwall)
    alive = reachable_urls(urls, limit, probes=probes)
    if report:
        dead = sum(1 for p in probes.values() if not p.reachable)
        if dead:
            report(f"probed {len(probes)} candidate URL(s): "
                   f"{dead} dead, {len(alive)} worth opening", 2)
    return alive


def page_is_dead(snapshot: PageSnapshot, goal: str) -> Tuple[bool, str]:
    """Is this page worth a full navigation budget? ``(dead, why)``.

    A guessed start URL that resolves is not the same as a start URL that
    leads anywhere: soft 404s, consent walls and marketing landings all return
    200 and then absorb an entire navigation loop each. Four cheap questions
    settle it -- is there a form to complete, a document already on the page,
    plan-shaped content, or a link worth following -- and only a page that
    answers no to all four is skipped.

    Deliberately biased toward "alive": skipping a real page costs us the
    payer, while exploring a dead one costs a few seconds.
    """
    if snapshot.error:
        return True, f"page did not render ({snapshot.error})"
    if form_frontier(snapshot):
        return False, "has a form to complete"
    if any(doc.score >= MIN_FORMULARY_SCORE for doc in extract_docs(snapshot)):
        return False, "already shows a drug-list document"
    if extract_plans(snapshot):
        return False, "shows plan-shaped content"
    if submit_candidates(snapshot, goal):
        return False, "has a submit button"
    for element in snapshot.interactive():
        if element.role == "link" and _PROMISING_LINK_RE.search(
                f"{element.name or ''} {element.href or ''}"):
            return False, "has links worth following"
    return True, "no form, no documents, no plan content and no promising links"


def _skip_dead_start(session: Any, url: str, goal: str,
                     walls: Optional[List[BotWall]] = None) -> Optional[str]:
    """Reason to skip this start URL, or None to go ahead and navigate it.

    A challenge page that renders is the worst case for the navigator -- it
    looks like a page, so exploration proceeds normally and burns the whole
    step budget on a spinner. Catching it here costs one snapshot.
    """
    try:
        snapshot = session.goto(url)
    except Exception as exc:  # noqa: BLE001
        return f"could not open ({type(exc).__name__}: {exc})"
    wall = session.note_botwall(snapshot) if hasattr(session, "note_botwall") else None
    if wall:
        if walls is not None and not any(w.vendor == wall.vendor for w in walls):
            walls.append(wall)
        if wall.solid:
            return f"blocked by {wall}"
    dead, why = page_is_dead(snapshot, goal)
    return why if dead else None


def _stop_reason(out: "BrowserDiscovery", deadline: Deadline,
                 settings: Settings, what: str) -> Optional[str]:
    """Why this goal should stop before opening another start URL.

    Two conditions, and both are about spending the remaining budget where it
    can still win. Once a CDN has served us a challenge page, every further
    start URL on that host is the same challenge page -- the budget is better
    spent on the payer API adapter or the search tier. And once the clock is
    out, stopping cleanly is what lets the run write the URLs it already has.
    """
    if deadline.expired:
        return f"time budget spent; stopping the {what}"
    if getattr(settings, "abort_on_botwall", True) and out.blocked:
        vendors = ", ".join(sorted({w.vendor for w in out.botwalls if w.solid}))
        return (f"{vendors} is refusing automated requests; stopping the "
                f"{what} rather than spending the budget on a closed door")
    return None


def discover_with_browser(payer: PayerRecipe, year: int, zip5: Optional[str] = None,
                          settings: Optional[Settings] = None, llm: Any = None,
                          headless: bool = True,
                          recipes: Optional[RecipeStore] = None,
                          max_steps: int = 16, max_starts: int = 5,
                          download: bool = True, max_docs: int = 12,
                          want_plans: bool = True, drill: bool = True,
                          max_drill_plans: int = 25,
                          max_total_steps: int = 120,
                          skip_dead_pages: bool = True,
                          deadline: Optional[Deadline] = None,
                          progress: Optional[Callable[[str, int], None]] = None,
                          geo: Optional[Dict[str, Any]] = None,
                          expected_plans: Optional[Sequence[str]] = None,
                          expected_names: Optional[Dict[str, str]] = None
                          ) -> BrowserDiscovery:
    """Drive a real browser through this payer's site and collect documents.

    With `drill` on (the default) the roster is not the end of the run: every
    plan that advertises a detail page is opened and asked for *its own* drug
    list, which is the only way to get plan-level formularies out of a site
    that publishes one PDF per plan. The site-wide `drug_guide_docs` sweep
    stays as the fallback for payers that publish one table for everybody.

    Three budgets bound the work, because the failure mode that costs most is
    not a wrong answer but ten minutes spent reaching none:

    * `max_starts` -- how many start URLs a single goal may try. A goal stops
      the moment one of them satisfies it.
    * `max_steps` -- how many navigation steps one start URL may spend.
    * `max_total_steps` -- how many steps the whole run may spend across every
      goal and every start URL. Once it is reached, no further start URL is
      opened.

    With `skip_dead_pages` on (the default) a start URL is also probed before
    it is navigated, and one that shows no form, no documents, no plan content
    and no promising links is skipped rather than explored.

    A fourth budget, `deadline`, bounds all three in wall-clock terms. Step
    counts are a poor proxy for time -- one step on a hydrating SPA can cost
    more than twenty on a static page -- so the run also carries a clock, and
    every goal checks it before opening another start URL.
    """
    settings = settings or get_settings()
    recipes = recipes or RecipeStore()
    deadline = deadline or Deadline(None, name="agent")
    out = BrowserDiscovery()

    def report(message: str, indent: int = 1) -> None:
        if progress:
            try:
                progress(message, indent)
            except Exception:
                pass

    context = agent_context(year, zip5, geo)
    expected = [t for t in dict.fromkeys(expected_plans or []) if t]
    expected_names = dict(expected_names or {})
    out.expected = list(expected)
    if expected:
        # Room for every plan the CMS roster says exists here, not a fixed 25.
        max_drill_plans = max(max_drill_plans, len(expected) + 5)
        max_total_steps = max(max_total_steps, 120 + 8 * len(expected))
        max_docs = max(max_docs, 2 * len(expected))
        report(f"CMS lists {len(expected)} plan(s) for this payer here; the agent "
               f"will look for each one's own drug list")

    try:
        session = BrowserSession(settings=settings, headless=headless,
                                 deadline=deadline)
        session.start()
    except BrowserUnavailable as exc:
        out.errors.append(str(exc))
        return out
    except Exception as exc:  # noqa: BLE001
        out.errors.append(f"browser failed to start: {type(exc).__name__}: {exc}")
        return out

    try:
        navigator = Navigator(session, settings=settings, llm=llm,
                              recipes=recipes, max_steps=max_steps)
        navigator.expected_plans = set(expected)

        # -- goal 1: the plan roster (gives us real contract/PBP ids) --------
        if want_plans and zip5:
            plan_starts = _reachable_starts(
                session, _candidate_starts(payer, PLAN_HINT, COMMON_PLAN_PATHS),
                max_starts, settings=settings, deadline=deadline,
                walls=out.botwalls, report=report)
            for start in plan_starts:
                if out.steps_taken >= max_total_steps:
                    report(f"step budget spent ({max_total_steps}); stopping the "
                           f"plan search", 2)
                    break
                stop = _stop_reason(out, deadline, settings, "plan search")
                if stop:
                    report(stop, 2)
                    out.budget_spent = out.budget_spent or deadline.expired
                    break
                if skip_dead_pages:
                    reason = _skip_dead_start(session, start, "plan_roster",
                                              out.botwalls)
                    if reason:
                        report(f"skipping {start}: {reason}", 2)
                        continue
                report(f"looking for plans at {start}")
                try:
                    # A recipe is replayed from its own recorded start page,
                    # so after the first success it would only repeat itself.
                    res = navigator.run("plan_roster", start, context,
                                        payer_id=payer.payer_id,
                                        use_recipe=not out.plans)
                except Exception as exc:  # noqa: BLE001
                    out.errors.append(f"plan_roster @ {start}: {type(exc).__name__}: {exc}")
                    continue
                out.steps_taken += len(res.steps_taken)
                out.used_llm = out.used_llm or res.used_llm
                out.used_recipe = out.used_recipe or res.used_recipe
                out.transcripts.extend(res.transcript)
                if res.success and res.status.plans:
                    out.plans = _merge_plans(out.plans, res.status.plans)
                    report(f"found {len(out.plans)} plan(s): "
                           + ", ".join(p.contract_plan or "?" for p in out.plans[:6])
                           + (" ..." if len(out.plans) > 6 else ""), 2)
                    missing = set(expected) - {p.contract_plan for p in out.plans}
                    if not expected or not missing:
                        break
                    # Another start page may list the rest (a separate PDP or
                    # SNP finder); keep going while budget remains.
                    report(f"{len(missing)} expected plan(s) not listed here; "
                           f"trying the next start page", 2)

        # -- goal 1b: plans the site did not list, from its own URL pattern --
        if expected and out.plans:
            listed = {p.contract_plan for p in out.plans if p.contract_plan}
            missing = [t for t in expected if t not in listed]
            known = [(p.contract_plan, p.detail_url) for p in out.plans
                     if p.contract_plan and p.detail_url]
            if missing and known:
                from .reasoning import induce_detail_urls
                guessed = induce_detail_urls(known, missing)
                for token, url in guessed.items():
                    out.plans.append(DiscoveredPlan(
                        contract_plan=token, name=expected_names.get(token),
                        detail_url=url, inferred=True))
                out.inferred_urls = len(guessed)
                if guessed:
                    report(f"the site did not list {len(missing)} plan(s); inferred "
                           f"{len(guessed)} detail URL(s) from its own URL pattern "
                           f"(each is kept only if the page names that plan)", 2)
        if expected and out.plans:
            # Drill the plans CMS says exist here first.
            order = {t: i for i, t in enumerate(expected)}
            out.plans.sort(key=lambda p: order.get(p.contract_plan or "", len(order)))

        # -- goal 2: each plan's OWN drug list, by drilling into the plan ----
        if (drill and out.plans and any(p.detail_url for p in out.plans)
                and out.steps_taken < max_total_steps
                and not _stop_reason(out, deadline, settings, 'plan drill-down')):
            report("drilling into each plan for its own formulary")
            try:
                per_plan = navigator.drill_plans(
                    out.plans, context, payer_id=payer.payer_id,
                    max_plans=max_drill_plans)
            except Exception as exc:  # noqa: BLE001
                per_plan = {}
                out.errors.append(f"plan drill-down: {type(exc).__name__}: {exc}")
            out.transcripts.extend(navigator.drill_transcript)
            by_plan = {p.contract_plan or p.name or p.detail_url: p
                       for p in out.plans}
            seen_urls: Dict[str, AgentDoc] = {}
            for key, docs in per_plan.items():
                plan = by_plan.get(key)
                token = (docs[0].contract_plan if docs else None) or (
                    plan.contract_plan if plan else None)
                contract_id, plan_id = split_contract_plan(token)
                for doc in docs:
                    if doc.url in seen_urls:
                        # Many plans share one formulary PDF. The document is
                        # downloaded once, but every plan it belongs to keeps it.
                        shared = seen_urls[doc.url]
                        if token and token not in shared.also_for:
                            shared.also_for.append(token)
                        continue
                    seen_urls[doc.url] = None  # placeholder, set below
                    out.docs.append(AgentDoc(
                        url=doc.url, label=doc.label,
                        group=doc.group or token, kind=doc.kind, score=doc.score,
                        contract_id=contract_id, plan_id=plan_id,
                        plan_name=doc.plan_name or (plan.name if plan else None)))
                    seen_urls[doc.url] = out.docs[-1]
            if out.docs:
                report(f"drill-down found {len(out.docs)} plan-level document(s) "
                       f"across {len(per_plan)} plan(s)", 2)

        # -- goal 3: the site-wide drug guide documents ----------------------
        # Only when drilling produced nothing: a payer that publishes one table
        # for every plan (Humana) never has per-plan documents to drill to.
        if out.docs or _stop_reason(out, deadline, settings, "drug-guide search"):
            drug_starts: List[str] = []
            stop = None if out.docs else _stop_reason(
                out, deadline, settings, "drug-guide search")
            if stop:
                report(stop, 2)
                out.budget_spent = out.budget_spent or deadline.expired
        else:
            drug_starts = _reachable_starts(
                session, _candidate_starts(payer, DRUG_HINT, COMMON_DRUG_PATHS),
                max_starts, settings=settings, deadline=deadline,
                walls=out.botwalls, report=report)
        for start in drug_starts:
            if out.steps_taken >= max_total_steps:
                report(f"step budget spent ({max_total_steps}); stopping the "
                       f"drug-guide search", 2)
                break
            stop = _stop_reason(out, deadline, settings, "drug-guide search")
            if stop:
                report(stop, 2)
                out.budget_spent = out.budget_spent or deadline.expired
                break
            if skip_dead_pages:
                reason = _skip_dead_start(session, start, "drug_guide_docs",
                                          out.botwalls)
                if reason:
                    report(f"skipping {start}: {reason}", 2)
                    continue
            report(f"looking for drug guides at {start}")
            try:
                res = navigator.run("drug_guide_docs", start, context,
                                    payer_id=payer.payer_id)
            except Exception as exc:  # noqa: BLE001
                out.errors.append(f"drug_guide_docs @ {start}: {type(exc).__name__}: {exc}")
                continue
            out.steps_taken += len(res.steps_taken)
            out.used_llm = out.used_llm or res.used_llm
            out.used_recipe = out.used_recipe or res.used_recipe
            out.transcripts.extend(res.transcript)
            if res.success and res.status.docs:
                out.docs = []
                for d in res.status.docs:
                    contract_id, plan_id = split_contract_plan(d.contract_plan)
                    also_tokens = [t for t in (f"{c}-{p}" for c, p in (
                        split_contract_plan(x) for x in d.also_plans)) if "None" not in t]
                    out.docs.append(AgentDoc(
                        url=d.url, label=d.label, group=d.group, kind=d.kind,
                        score=d.score, contract_id=contract_id, plan_id=plan_id,
                        plan_name=d.plan_name, also_for=also_tokens,
                        also_names=[x for x in d.also_plans
                                    if split_contract_plan(x) == (None, None)]))
                report(f"found {len(out.docs)} document(s)", 2)
                break

        # A document has to look like a drug list on its own merits before we
        # spend a download on it, let alone hand it to the parser: below the
        # bar it is a claim form or a PA criteria sheet, not a formulary.
        dropped = [d for d in out.docs if d.score < MIN_FORMULARY_SCORE]
        out.docs = [d for d in out.docs if d.score >= MIN_FORMULARY_SCORE]
        if dropped:
            report(f"({len(dropped)} document(s) below the drug-list score "
                   f"threshold {MIN_FORMULARY_SCORE} ignored)", 2)

        # Best documents first: the comprehensive drug list, not the PA/ST
        # criteria companions, and never a provider directory.
        out.docs.sort(key=lambda d: (-d.score, d.kind != "comprehensive", d.url))
        if expected:
            # Keep at least the best document for every covered plan before
            # filling the rest of the cap -- a cap must never cost a plan its
            # only drug list because another plan had three.
            best: Dict[str, AgentDoc] = {}
            for doc in out.docs:
                token = _doc_token(doc)
                if token and token not in best:
                    best[token] = doc
            keep = list(best.values())
            keep += [d for d in out.docs if d not in keep][: max(0, max_docs - len(keep))]
            out.docs = keep
        else:
            out.docs = out.docs[:max_docs]
        for doc in out.docs:
            for token in [_doc_token(doc), *doc.also_for]:
                if token:
                    out.covered.setdefault(token, []).append(doc.url)
        if expected:
            got = [t for t in expected if t in out.covered]
            report(f"coverage: {len(got)} of {len(expected)} expected plan(s) have "
                   f"their own document from the site", 2)

        # -- download through the browser (inherits cookies -> beats 403) ----
        if download and out.docs:
            dest = Path(settings.docs_dir)
            for doc in out.docs:
                # Downloads run on the reserve if need be: a document we have
                # already identified is worth more than another page load.
                if deadline.dead:
                    doc.error = "run budget exhausted before download"
                    out.budget_spent = True
                    continue
                report(f"downloading {doc.label or Path(doc.url).name}", 2)
                try:
                    body = session.fetch_bytes(doc.url)
                except Exception as exc:  # noqa: BLE001
                    doc.error = f"{type(exc).__name__}: {exc}"
                    continue
                if not body:
                    doc.error = "download returned no content"
                    continue
                digest = hashlib.sha256(body).hexdigest()
                suffix = ".pdf" if body[:5] == b"%PDF-" else (
                    Path(doc.url.split("?")[0]).suffix or ".bin")
                path = dest / digest[:2] / f"{digest}{suffix}"
                path.parent.mkdir(parents=True, exist_ok=True)
                if not path.exists():
                    path.write_bytes(body)
                doc.local_path = str(path)
                doc.sha256 = digest
                doc.size = len(body)
    finally:
        # Walls the session itself ran into (challenge pages that rendered)
        # join the ones the probes saw, so the caller has the full picture.
        for wall in getattr(session, "botwalls", []):
            if not any(w.vendor == wall.vendor for w in out.botwalls):
                out.botwalls.append(wall)
        session.close()

    return out


def agent_context(year: int, zip5: Optional[str],
                  geo: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
    """Everything a payer's form might ask about this ZIP, as strings.

    Forms ask for more than the ZIP: Aetna wants a state and a county,
    Alignment a state, county and plan, SCAN a state and county before it
    shows a single plan. Without these the form filler could only take each
    picker's first option -- which is how a Manhattan ZIP got Alabama's plans.
    """
    context: Dict[str, str] = {"year": str(year)}
    if zip5:
        context["zip"] = zip5
    geo = geo or {}
    state = geo.get("state_code")
    if state:
        from ..geo import STATE_CODE_TO_NAME
        context["state"] = state
        context["state_name"] = geo.get("state_name") or STATE_CODE_TO_NAME.get(state, "")
    county = geo.get("county_name")
    if county:
        context["county"] = re.sub(r"\s+(County|Parish|Borough|Census Area)$", "",
                                   str(county)).strip()
        context["county_name"] = str(county)
    if geo.get("county_fips"):
        context["county_fips"] = str(geo["county_fips"])
    names = geo.get("county_names_all") or []
    if names:
        context["county_names_all"] = "|".join(str(n) for n in names)
    if geo.get("city"):
        context["city"] = str(geo["city"])
    return {k: v for k, v in context.items() if v}


def _merge_plans(known: List[DiscoveredPlan],
                 more: List[DiscoveredPlan]) -> List[DiscoveredPlan]:
    out = list(known)
    index = {p.contract_plan or p.detail_url or p.name: i for i, p in enumerate(out)}
    for plan in more:
        key = plan.contract_plan or plan.detail_url or plan.name
        if key in index:
            current = out[index[key]]
            update = {k: v for k, v in plan.model_dump().items()
                      if v and not getattr(current, k)}
            if update:
                out[index[key]] = current.model_copy(update=update)
        else:
            index[key] = len(out)
            out.append(plan)
    return out


def _doc_token(doc: "AgentDoc") -> Optional[str]:
    if doc.contract_id and doc.plan_id:
        return f"{doc.contract_id}-{doc.plan_id}"
    contract, plan = split_contract_plan(doc.group or doc.label or "")
    return f"{contract}-{plan}" if contract and plan else None
