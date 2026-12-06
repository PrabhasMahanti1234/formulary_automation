"""Think before acting: the navigator's deliberation layer.

The original navigator was a greedy scorer -- rank every control on the page,
click the best untried one, repeat. That works on the pages it was tuned on
and fails in two characteristic ways everywhere else:

* It **leaves a page before it has finished with it.** A plan-detail page
  whose formulary link sits inside a collapsed "Plan resources" section offers
  a visible "Pharmacy directory" link that matches the drug-word regex, so the
  greedy scorer navigates away one click short of the document.
* It **stops at the first sign of success.** A roster goal was satisfied by
  one plan id on the page, so a plan finder that shows 10 of 34 plans (or
  features one "recommended" plan above a "Show all plans" button) came back
  as one plan.

This module adds an explicit loop around every step:

    observe  -> classify the page (form, roster, plan detail, document list,
                consent wall, hub, dead end) and list the evidence
    think    -> enumerate candidate moves as *strategies* ("expand a collapsed
                section", "load more results", "complete the form", "open a
                plan's detail page", ...), each with a rationale and an
                expected, checkable effect
    decide   -> pick one, preferring strategies that finish the current page
                over ones that leave it, and penalising strategies that have
                already failed here
    reflect  -> after acting, compare what happened with what was expected;
                an unmet expectation is remembered and lowers that strategy's
                standing on this page kind for the rest of the run

Every thought is written to the transcript in plain English, so a run can be
audited step by step ("why did it click that?").

No LLM is needed. When one *is* configured (``FORMULARYONE_LLM``), it is shown
the same assessment and numbered options and asked to choose among them -- it
can never invent an action that does not exist on the page.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from pydantic import BaseModel, Field

from .browser_session import Action
from .forms import form_frontier
from .goals import MIN_FORMULARY_SCORE, GoalStatus, extract_docs, extract_plans
from .page_state import Element, PageSnapshot, contract_tokens
from .recipe import describe_target

# -- vocabulary ---------------------------------------------------------------

#: Controls that reveal more of a result list without leaving the page.
MORE_RESULTS_RE = re.compile(
    r"\b(?:load|show|view|see|display)\s+(?:\d+\s+)?(?:more|all|additional|other)\b|"
    r"\bmore\s+(?:plans|results)\b|\ball\s+\d*\s*plans\b|\bnext(?:\s+page)?\b|"
    r"^\s*(?:›|»|>|→)\s*$|\bpage\s+\d+\b", re.I)
#: ...and the ones that look like it but are not (carousel arrows, "next step").
MORE_RESULTS_NEGATIVE_RE = re.compile(
    r"\b(?:less|fewer|previous|prev|back|step|question|slide|article|story|news|"
    r"video|tip|faq|help|chat|about)\b", re.I)
#: Plan-type tabs / filters that hide part of a roster (SNPs, PDPs).
PLAN_TAB_RE = re.compile(
    r"medicare advantage|prescription drug plan|\bpdp\b|special needs|\bsnp\b|"
    r"dual|\bhmo\b|\bppo\b|all plans|part d|drug plans|medicare supplement", re.I)
CONSENT_TEXT_RE = re.compile(
    r"\bcookies?\b|\bconsent\b|privacy preference|tracking technolog|"
    r"you are (?:now )?leaving|third[- ]party (?:web)?site|"
    # survey / feedback interstitials (UHC: "Your opinion matters!")
    r"your opinion matters|provide (?:us )?(?:your )?feedback|take (?:a|our) (?:short )?survey|"
    r"would you (?:like|be willing) to (?:take|answer|provide)", re.I)
#: The privacy-preserving answer, in order of preference.
CONSENT_DISMISS_RE = re.compile(
    r"^\s*(?:reject(?: all)?(?: cookies)?|decline(?: all)?|deny|"
    r"(?:only |use )?(?:strictly )?necessary(?: cookies)?(?: only)?|"
    r"no,? thanks|no|not now|maybe later|close|dismiss|got it|continue|"
    r"stay on (?:this )?site|ok(?:ay)?|×|x)\s*$", re.I)
CONSENT_ACCEPT_RE = re.compile(r"accept|allow all|agree", re.I)
SEARCH_BOX_RE = re.compile(r"search|keyword|find", re.I)
DRUG_WORD_RE = re.compile(
    r"drug guide|drug list|druglist|formular|covered drug|prescription drug|"
    r"medication list|part d", re.I)
DOCS_SECTION_RE = re.compile(
    r"plan (?:resources|documents|materials|information)|documents|resources|"
    r"downloads|forms|materials|coverage details|prescription", re.I)
PLANISH_OPTION_RE = re.compile(
    r"\b(?:hmo|ppo|pdp|pffs|snp|msa|pos|epo|plan|advantage|rx|value|premier|"
    r"choice|select|gold|silver|platinum|dual)\b|[HRS]\d{4}", re.I)

#: Strategies that finish the current page, versus ones that leave it. The
#: bonus is the rule "exhaust this page before navigating away from it".
ON_PAGE_STRATEGIES = {"dismiss_overlay", "complete_form", "choose_option",
                      "open_dropdown", "expand_section", "load_more_results",
                      "switch_tab", "submit", "scroll"}
ON_PAGE_BONUS = 6.0
#: How much one unmet expectation costs a strategy on a given page kind.
FAILURE_PENALTY = 14.0


# -- models -------------------------------------------------------------------

class PageAssessment(BaseModel):
    """What the page *is*, in the agent's own words, with the evidence."""
    kind: str = "unknown"
    evidence: List[str] = Field(default_factory=list)
    plans: int = 0
    documents: int = 0
    credible_documents: int = 0
    open_controls: int = 0
    collapsed_sections: int = 0
    more_results: int = 0
    consent: bool = False
    frames: int = 0

    def summary(self) -> str:
        bits = [f"page looks like {self.kind.replace('_', ' ')}"]
        if self.evidence:
            bits.append("(" + "; ".join(self.evidence[:4]) + ")")
        return " ".join(bits)


class Option(BaseModel):
    """One move the agent is considering, and why."""
    strategy: str
    action: Action
    score: float
    rationale: str
    expect: str

    def line(self) -> str:
        return f"{self.strategy} -> {self.rationale} [{self.score:.0f}]"


class Thought(BaseModel):
    """One deliberation, recorded before the action runs, reflected on after."""
    step: int
    goal: str
    observation: str
    progress: str
    considered: List[str] = Field(default_factory=list)
    strategy: str = ""
    decision: str = ""
    expect: str = ""
    outcome: Optional[str] = None
    lesson: Optional[str] = None
    chosen_by: str = "reasoning"

    def lines(self) -> List[str]:
        out = [f"think[{self.step}]: {self.observation} | goal {self.goal}: {self.progress}"]
        if self.considered:
            out.append("  considered: " + " ; ".join(self.considered[:4]))
        out.append(f"  decide ({self.chosen_by}): {self.decision} -- expecting {self.expect}")
        return out

    def reflection_line(self) -> str:
        return f"reflect[{self.step}]: {self.outcome}" + (
            f" -> {self.lesson}" if self.lesson else "")


class LlmChoice(BaseModel):
    """What an LLM is allowed to answer: an option number and its reasoning."""
    option: int = Field(description="index of the chosen option in the list")
    reasoning: str = Field(default="", description="one sentence: why this option")


# -- observation --------------------------------------------------------------

def _names(elements: Iterable[Element]) -> str:
    return " ".join((el.name or "") for el in elements)


def more_results_controls(snapshot: PageSnapshot) -> List[Element]:
    """Buttons/links that extend a result list in place (load more, next page)."""
    out = []
    for el in snapshot.interactive():
        if el.role not in ("button", "link"):
            continue
        if el.role == "link" and el.is_document():
            continue
        name = (el.name or "").strip()
        if not name or len(name) > 60:
            continue
        if MORE_RESULTS_RE.search(name) and not MORE_RESULTS_NEGATIVE_RE.search(name):
            out.append(el)
    return out


def plan_tabs(snapshot: PageSnapshot) -> List[Element]:
    """Unselected tabs that switch the roster to another plan type."""
    return [el for el in snapshot.interactive()
            if (el.aria_role or "") == "tab" and not el.checked
            and (el.aria_expanded or "").lower() != "true"
            and PLAN_TAB_RE.search(el.name or "")]


def collapsed_sections(snapshot: PageSnapshot) -> List[Element]:
    return [el for el in snapshot.interactive()
            if el.role in ("button", "link") and el.is_collapsed_disclosure()]


def consent_controls(snapshot: PageSnapshot) -> List[Element]:
    """Dismiss buttons of a consent / leaving-site overlay, best answer first."""
    text = (snapshot.text or "")[:4000]
    if not CONSENT_TEXT_RE.search(text):
        return []
    buttons = [el for el in snapshot.interactive()
               if el.role == "button" and CONSENT_DISMISS_RE.match(el.name or "")
               and not CONSENT_ACCEPT_RE.search(el.name or "")]

    def rank(el: Element) -> Tuple[int, int]:
        name = (el.name or "").lower()
        order = 0 if re.search(r"reject|decline|deny|necessary", name) else (
            1 if re.search(r"close|dismiss|no,? thanks|^no$|not now|later|stay", name)
            else 2)
        return order, el.ref
    return sorted(buttons, key=rank)


def assess(goal: str, snapshot: PageSnapshot, status: Optional[GoalStatus] = None,
           captured: Sequence[Any] = ()) -> PageAssessment:
    """Classify the page. Pure function -- testable without a browser."""
    a = PageAssessment()
    if snapshot.error:
        a.kind = "error"
        a.evidence.append(snapshot.error[:80])
        return a
    plans = [p for p in extract_plans(snapshot) if p.contract_plan]
    docs = extract_docs(snapshot, captured)
    credible = [d for d in docs if d.score >= MIN_FORMULARY_SCORE]
    frontier = form_frontier(snapshot)
    collapsed = collapsed_sections(snapshot)
    more = more_results_controls(snapshot)
    a.plans, a.documents, a.credible_documents = len(plans), len(docs), len(credible)
    a.open_controls, a.collapsed_sections, a.more_results = (
        len(frontier), len(collapsed), len(more))
    a.frames = len({el.frame for el in snapshot.elements if el.frame})
    a.consent = bool(consent_controls(snapshot))

    if a.plans:
        a.evidence.append(f"{a.plans} plan id(s) such as {plans[0].contract_plan}")
    if docs:
        a.evidence.append(f"{a.credible_documents} of {a.documents} document(s) look "
                          f"like drug lists")
    if frontier:
        a.evidence.append(f"{len(frontier)} form control(s) still need a value")
    if collapsed:
        a.evidence.append(f"{len(collapsed)} collapsed section(s) e.g. "
                          f"{(collapsed[0].name or '')[:40]!r}")
    if more:
        a.evidence.append(f"more results behind {(more[0].name or '')[:30]!r}")
    if a.consent:
        a.evidence.append("a consent / leaving-site overlay is showing")
    if a.frames:
        a.evidence.append(f"content in {a.frames} embedded frame(s)")

    link_count = sum(1 for el in snapshot.interactive() if el.role == "link")
    if a.consent:
        a.kind = "consent_wall"
    elif a.credible_documents:
        a.kind = "document_list"
    elif a.plans >= 2:
        a.kind = "plan_roster"
    elif a.plans == 1 and (docs or collapsed or _url_names(snapshot.url, plans[0].contract_plan)):
        a.kind = "plan_detail"
    elif frontier:
        a.kind = "form"
    elif collapsed and goal != "plan_roster":
        a.kind = "collapsed_content"
    elif link_count >= 8:
        a.kind = "hub"
    elif not snapshot.interactive():
        a.kind = "dead_end"
    else:
        a.kind = "content"
    return a


# -- the planner --------------------------------------------------------------

@dataclass
class _Memory:
    #: (page kind, strategy) -> unmet expectations so far
    failures: Dict[Tuple[str, str], int] = field(default_factory=dict)
    #: action signatures that met their expectation
    successes: Set[Tuple[str, str, str]] = field(default_factory=set)
    #: fingerprints of pages whose consent overlay we already answered
    dismissed: Set[str] = field(default_factory=set)
    visited: List[str] = field(default_factory=list)


class Planner:
    """Deliberates over the navigator's candidate moves before each step."""

    def __init__(self, navigator: Any):
        self.nav = navigator
        self.memory = _Memory()

    def reset(self) -> None:
        self.memory = _Memory()

    # -- options ----------------------------------------------------------
    def options(self, goal: str, snapshot: PageSnapshot, context: Dict[str, str],
                assessment: PageAssessment,
                expected_missing: int = 0) -> List[Option]:
        """Every candidate move, labelled with a strategy, rationale and expectation."""
        out: List[Option] = []
        doc_goal = goal in ("drug_guide_docs", "plan_documents")

        # The navigator's own ranked moves are the backbone; each is labelled.
        try:
            base = self.nav._candidates(goal, snapshot, context)
        except Exception:  # noqa: BLE001
            base = []
        for score, action in base:
            out.append(self._label(goal, action, score, snapshot))

        seen = {self.nav._signature(o.action) for o in out}

        def add(option: Option) -> None:
            sig = self.nav._signature(option.action)
            if sig in seen:
                # Same move reached two ways: keep the better-argued one.
                for i, existing in enumerate(out):
                    if self.nav._signature(existing.action) == sig and option.score > existing.score:
                        out[i] = option
                return
            seen.add(sig)
            out.append(option)

        # 1. a consent / leaving-site overlay blocks everything under it.
        for el in consent_controls(snapshot)[:1]:
            add(Option(strategy="dismiss_overlay", score=97.0,
                       action=self._click(el, "dismiss the overlay (privacy-preserving choice)"),
                       rationale=f"an overlay is covering the page; answer it with "
                                 f"{el.name!r}, the least-permissive choice",
                       expect="the overlay closes and the page underneath becomes usable"))

        # 2. collapsed sections: the documents are often inside one.
        for el in collapsed_sections(snapshot):
            name = el.name or ""
            if doc_goal:
                score = 60.0 if DRUG_WORD_RE.search(name) else (
                    50.0 if DOCS_SECTION_RE.search(name) else 42.0)
                why = ("collapsed section named like the drug list" if score >= 60 else
                       "collapsed section that may hold the plan's documents")
            elif goal == "plan_roster" and (PLAN_TAB_RE.search(name) or
                                            re.search(r"\bplans?\b", name, re.I)):
                score, why = 55.0, "collapsed group of plans"
            else:
                continue
            add(Option(strategy="expand_section", score=score,
                       action=self._click(el, why), rationale=f"{why}: {name[:50]!r}",
                       expect="new links or documents appear on this same page"))

        # 3. a result list that has more behind a button.
        if goal == "plan_roster" or (doc_goal and assessment.documents):
            for el in more_results_controls(snapshot):
                name = el.name or ""
                score = 74.0 if goal == "plan_roster" and assessment.plans else 38.0
                if expected_missing:
                    score += 6.0
                add(Option(strategy="load_more_results", score=score,
                           action=self._click(el, "reveal more results"),
                           rationale=f"the list continues behind {name[:40]!r}",
                           expect="more plans / documents are listed"))

        # 4. plan-type tabs hide part of the roster (SNP / PDP tabs).
        if goal == "plan_roster" and assessment.plans:
            for el in plan_tabs(snapshot):
                add(Option(strategy="switch_tab", score=66.0,
                           action=self._click(el, "switch plan-type tab"),
                           rationale=f"plans of another type are behind the "
                                     f"{(el.name or '')[:40]!r} tab",
                           expect="a different set of plans is listed"))

        # 5. custom dropdowns: open the box, then pick the option matching context.
        # Which question is open decides which answer is wanted: with the
        # County box open, "New York" (the state) is the wrong click even
        # though it is on the list.
        open_box = next((el for el in snapshot.interactive() if el.role == "combobox"
                         and (el.aria_expanded or "").lower() == "true"), None)
        box_label = (open_box.name or "") if open_box is not None else ""
        if re.search(r"county|parish|borough", box_label, re.I):
            keys = ("county", "county_name")
        elif re.search(r"\bstate\b", box_label, re.I):
            keys = ("state_name", "state")
        elif re.search(r"\byear\b", box_label, re.I):
            keys = ("year",)
        else:
            keys = ("state_name", "county", "county_name", "state", "city", "year")
        wanted = [context.get(k) for k in keys if context.get(k)]
        for el in snapshot.interactive():
            if el.role == "combobox" and (el.aria_expanded or "false").lower() != "true" \
                    and not (el.value or "").strip():
                add(Option(strategy="open_dropdown", score=86.0,
                           action=self._click(el, "open the custom dropdown"),
                           rationale=f"custom dropdown {(el.name or '')[:40]!r} "
                                     f"has no value yet",
                           expect="its options are listed"))
            elif (el.aria_role or "") == "option" and wanted:
                match = _best_option_match(el.name or "", wanted)
                if match:
                    add(Option(strategy="choose_option", score=90.0 + match,
                               action=self._click(el, "choose the matching option"),
                               rationale=f"option {(el.name or '')[:40]!r} matches this "
                                         f"ZIP's location",
                               expect="the dropdown takes the value and the form moves on"))

        # 6. a site search box, as a last on-site resort for documents.
        if doc_goal and not assessment.credible_documents:
            for el in snapshot.interactive():
                if el.role != "input" or (el.value or "").strip():
                    continue
                typ = (el.type or "text").lower()
                if typ == "search" or (typ in ("text", "") and SEARCH_BOX_RE.search(
                        f"{el.name} {el.selector}") and not re.search(
                            r"zip|postal|member|provider|doctor|pharmacy|drug name",
                            f"{el.name} {el.selector}", re.I)):
                    year = context.get("year") or ""
                    add(Option(strategy="site_search", score=24.0,
                               action=Action(kind="fill", ref=el.ref, selector=el.selector,
                                             value=f"formulary {year}".strip(),
                                             reason=describe_target(el.role, el.name,
                                                                    "search the site")),
                               rationale="nothing on this page leads to a drug list; "
                                         "ask the site's own search",
                               expect="search results that link the formulary"))
                    break

        # Planner judgement on top of the raw scores.
        for option in out:
            option.score += self._adjust(goal, option, assessment)
        out.sort(key=lambda o: -o.score)
        return out

    def _adjust(self, goal: str, option: Option, assessment: PageAssessment) -> float:
        delta = 0.0
        if option.strategy in ON_PAGE_STRATEGIES:
            delta += ON_PAGE_BONUS
        fails = self.memory.failures.get((assessment.kind, option.strategy), 0)
        delta -= FAILURE_PENALTY * fails
        # On a plan-detail page the prize is here: leaving costs more.
        if assessment.kind == "plan_detail" and option.strategy in (
                "follow_drug_link", "follow_link") and assessment.collapsed_sections:
            delta -= 10.0
        return delta

    def _label(self, goal: str, action: Action, score: float,
               snapshot: PageSnapshot) -> Option:
        kind = (action.kind or "").lower()
        el = snapshot.by_ref(action.ref) if action.ref is not None else None
        name = (el.name if el is not None else "") or ""
        reason = action.reason or ""
        if kind in ("fill", "select", "check"):
            return Option(strategy="complete_form", action=action, score=score,
                          rationale=f"{name[:40]!r} needs a value ({action.value!r})",
                          expect="the form accepts it (and may reveal the next field)")
        if kind == "scroll":
            return Option(strategy="scroll", action=action, score=score,
                          rationale="content may be rendered lazily further down",
                          expect="more of the page is rendered")
        if el is not None and el.role == "button":
            return Option(strategy="submit", action=action, score=score,
                          rationale=f"press {name[:40]!r}",
                          expect="results or the next page appear")
        if el is not None and el.role == "link":
            if "drug guide" in reason or DRUG_WORD_RE.search(f"{name} {el.href or ''}"):
                strat = "follow_drug_link"
            elif "detail" in reason:
                strat = "open_plan_detail"
            elif "plan finder" in reason:
                strat = "go_to_plan_finder"
            else:
                strat = "follow_link"
            return Option(strategy=strat, action=action, score=score,
                          rationale=f"follow {name[:50]!r}",
                          expect="a page closer to the goal")
        return Option(strategy=kind or "other", action=action, score=score,
                      rationale=reason[:60] or kind, expect="progress")

    @staticmethod
    def _click(el: Element, why: str) -> Action:
        return Action(kind="click", ref=el.ref, selector=el.selector, frame=el.frame,
                      reason=describe_target(el.role, el.name, why))

    # -- deliberate / reflect ---------------------------------------------
    def deliberate(self, step: int, goal: str, snapshot: PageSnapshot,
                   context: Dict[str, str], status: GoalStatus,
                   captured: Sequence[Any] = (), expected_missing: int = 0
                   ) -> Tuple[Action, Thought, PageAssessment]:
        assessment = assess(goal, snapshot, status, captured)
        options = [o for o in self.options(goal, snapshot, context, assessment,
                                           expected_missing)
                   if self.nav._signature(o.action) not in self.nav._blocked]
        # A move already tried here and not blocked still costs: it did
        # *something* last time, but repeating it is rarely the plan.
        for option in options:
            if self.nav._signature(option.action) in self.nav._tried:
                option.score -= 60.0
        options.sort(key=lambda o: -o.score)

        thought = Thought(step=step, goal=goal, observation=assessment.summary(),
                          progress=status.note or "no progress yet",
                          considered=[o.line() for o in options[:4]])
        if not options:
            thought.decision = "give up on this page: every move here has been tried"
            thought.expect = "nothing"
            thought.strategy = "give_up"
            return (Action(kind="give_up", reason="no untried candidate moves on this page"),
                    thought, assessment)

        choice = options[0]
        llm_pick = self._ask_llm(goal, snapshot, context, assessment, options[:8])
        if llm_pick is not None:
            index, reasoning = llm_pick
            choice = options[index]
            thought.chosen_by = "llm"
            thought.decision = f"{choice.strategy}: {choice.rationale} ({reasoning[:120]})"
        else:
            thought.decision = f"{choice.strategy}: {choice.rationale}"
        thought.strategy = choice.strategy
        thought.expect = choice.expect
        return choice.action, thought, assessment

    def reflect(self, thought: Thought, assessment: PageAssessment,
                before: PageSnapshot, after: PageSnapshot,
                before_status: GoalStatus, after_status: GoalStatus,
                progressed: bool, captured: Sequence[Any] = ()) -> None:
        """Did the move do what we expected? Remember the answer."""
        after_assessment = assess(thought.goal, after, after_status, captured)
        # New plan ids, not a net count: a tab that swaps 6 MA plans for 1 PDP
        # plan *gained* a plan even though the page now shows fewer.
        gained_plans = len(_plan_ids(after) - _plan_ids(before))
        gained_docs = after_assessment.credible_documents - assessment.credible_documents
        moved = (before.url or "").split("#")[0] != (after.url or "").split("#")[0]
        facts = []
        if moved:
            facts.append(f"now on {after_assessment.kind.replace('_', ' ')}")
        if gained_plans:
            facts.append(f"{gained_plans:+d} plan id(s)")
        if gained_docs:
            facts.append(f"{gained_docs:+d} credible document(s)")
        if after_status.satisfied and not before_status.satisfied:
            facts.append("goal reached")
        if not progressed:
            facts.append("page unchanged")

        met = self._expectation_met(thought.strategy, progressed, moved, gained_plans,
                                    gained_docs, after_status, before_status,
                                    assessment, after_assessment)
        thought.outcome = ("expectation met" if met else "expectation NOT met") + (
            " (" + ", ".join(facts) + ")" if facts else "")
        if met:
            thought.lesson = None
        else:
            key = (assessment.kind, thought.strategy)
            self.memory.failures[key] = self.memory.failures.get(key, 0) + 1
            thought.lesson = (f"'{thought.strategy}' is now trusted less on "
                              f"{assessment.kind.replace('_', ' ')} pages")

    @staticmethod
    def _expectation_met(strategy: str, progressed: bool, moved: bool,
                         gained_plans: int, gained_docs: int,
                         after_status: GoalStatus, before_status: GoalStatus,
                         before: PageAssessment, after: PageAssessment) -> bool:
        if after_status.satisfied and not before_status.satisfied:
            return True
        if not progressed:
            return False
        if strategy == "load_more_results" or strategy == "switch_tab":
            return gained_plans > 0 or gained_docs > 0
        if strategy == "expand_section":
            return (after.documents > before.documents or gained_docs > 0
                    or after.plans > before.plans
                    or after.collapsed_sections < before.collapsed_sections)
        if strategy == "dismiss_overlay":
            return not after.consent
        if strategy in ("follow_drug_link", "open_plan_detail", "go_to_plan_finder",
                        "follow_link", "submit"):
            return moved or gained_docs > 0 or gained_plans > 0 or \
                after.open_controls != before.open_controls
        return progressed

    # -- optional LLM -----------------------------------------------------
    def _ask_llm(self, goal: str, snapshot: PageSnapshot, context: Dict[str, str],
                 assessment: PageAssessment,
                 options: List[Option]) -> Optional[Tuple[int, str]]:
        llm = getattr(self.nav, "llm", None)
        if not llm or not getattr(llm, "available", False) or len(options) < 2:
            return None
        system = ("You are the planning step of a browser agent on a health insurer's "
                  "website. You are shown what the page is, the goal, and a numbered "
                  "list of possible moves with their rationale. Think about which move "
                  "most directly reaches the goal -- prefer finishing the current page "
                  "(expanding sections, loading more results, completing the form) "
                  "before leaving it -- and answer with the option number.")
        lines = [f"GOAL: {goal}", f"CONTEXT: {context}", f"PAGE: {assessment.summary()}",
                 f"URL: {snapshot.url}", "", "OPTIONS:"]
        lines += [f"  {i}. {o.strategy}: {o.rationale} (expect: {o.expect})"
                  for i, o in enumerate(options)]
        try:
            pick = llm.structured(system, "\n".join(lines), LlmChoice,
                                  model=getattr(self.nav.s, "llm_cheap_model", None),
                                  max_tokens=200)
        except Exception:  # noqa: BLE001 - an LLM failure never fails a run
            return None
        if pick is None or not (0 <= int(pick.option) < len(options)):
            return None
        self.nav._used_llm = True
        return int(pick.option), pick.reasoning or ""


def _plan_ids(snapshot: PageSnapshot) -> Set[str]:
    return {p.contract_plan for p in extract_plans(snapshot) if p.contract_plan}


def _url_names(url: Optional[str], token: Optional[str]) -> bool:
    if not url or not token:
        return False
    squashed = re.sub(r"[^a-z0-9]", "", url.lower())
    return re.sub(r"[^a-z0-9]", "", token.lower()) in squashed


def _best_option_match(name: str, wanted: Sequence[str]) -> float:
    """How well an option label matches one of the context values (0 = not)."""
    low = re.sub(r"\s+", " ", name).strip().lower()
    if not low:
        return 0.0
    for rank, value in enumerate(wanted):
        v = re.sub(r"\s+", " ", str(value)).strip().lower()
        if not v:
            continue
        if low == v or low == f"{v} county" or re.sub(r"\s+county$", "", low) == v:
            return 6.0 - rank * 0.5
    return 0.0


# -- picking a plan list out of a form ----------------------------------------

def looks_like_plan_picker(element: Element) -> bool:
    """A select whose options are individual PLANS (sweep all of them).

    Distinct from a *category* select (plan type) and from geography. The
    tell is the options themselves: plan names ("Aetna Medicare Eagle (PPO)")
    or contract ids, not "Medicare"/"Medicaid" or state names.
    """
    if element.role != "select":
        return False
    from .goals import is_placeholder_option
    options = [o for o in (element.options or []) if not is_placeholder_option(o)]
    if len(options) < 2:
        return False
    label = (element.name or "").lower()
    if re.search(r"\bstate\b|\bcounty\b|\bzip\b|\byear\b|language|\bcity\b", label):
        return False
    planish = sum(1 for o in options if PLANISH_OPTION_RE.search(o))
    if contract_tokens(" ".join(options)):
        return True
    if re.search(r"plan name|select (?:a |your )?plan|\bplan\b", label) and \
            not re.search(r"plan type|type of plan|category", label):
        return planish >= max(2, len(options) // 2)
    return planish >= max(3, int(len(options) * 0.7)) and len(options) >= 3


# -- plan-detail URL templates -------------------------------------------------

def token_variants(token: str, segment: str = "000") -> List[str]:
    """The spellings a site uses for one plan id in its URLs, most specific first."""
    match = re.match(r"([HRS]\d{4})-?(\d{3})", token or "", re.I)
    if not match:
        return []
    c, p = match.group(1).upper(), match.group(2)
    s = (segment or "000").zfill(3)
    return [f"{c}-{p}-{s}", f"{c}_{p}_{s}", f"{c}{p}{s}", f"{c}-{p}-{int(s)}",
            f"{c}-{p}", f"{c}_{p}", f"{c}{p}"]


def induce_detail_urls(known: Sequence[Tuple[str, str]],
                       missing: Sequence[str]) -> Dict[str, str]:
    """Learn a site's plan-detail URL pattern and apply it to plans not listed.

    `known` is ``[(token, detail_url)]`` for plans the site did show;
    `missing` the roster tokens it did not. When a known plan's own id
    appears in its URL (``/details.html/10001/NY-New-York/H3387-013/2026``),
    the same spelling is swapped for each missing id. The result is a
    *hypothesis*: the caller visits each URL and keeps only pages that
    actually show that plan.
    """
    for token, url in known:
        low = (url or "").lower()
        for variant in token_variants(token):
            pos = low.find(variant.lower())
            if pos < 0:
                continue
            original = url[pos:pos + len(variant)]
            out = {}
            index = token_variants(token).index(variant)
            for other in missing:
                spelled = token_variants(other)
                if len(spelled) <= index:
                    continue
                replacement = spelled[index]
                if original.islower():
                    replacement = replacement.lower()
                out[other] = url[:pos] + replacement + url[pos + len(variant):]
            if out:
                return out
    return {}
