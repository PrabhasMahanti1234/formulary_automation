"""The navigation brain: decide the next click, until the goal is reached.

Three layers, cheapest first:

1. **Replay.** If we have a recipe for this payer and goal, run it. No model,
   no exploration -- the common case for the 2nd..Nth run.
2. **Form completion, then heuristics.** Any page that shows two or more
   controls needing a value (or one plus a dependent picker waiting to be
   populated) is driven by `forms.fill_form` as a single composite step:
   every control is answered in DOM order, re-snapshotting between each one so
   a cascade -- plan type -> state -> county -> plan name -- populates and
   completes, and only then is the best submit button pressed. Pages that are
   not forms fall through to a ranked candidate list built from the page's own
   controls and links. Neither needs an LLM.
3. **LLM.** When one is available it gets first refusal on every step, with the
   compact snapshot, the goal, and what has already been tried. Anything it
   returns that does not resolve to a real element on the page is discarded and
   the heuristic answers instead. An LLM failure can never fail a run.

The one invariant that keeps a browser agent from spinning forever: a step that
does not change the page is blacklisted, so the loop always either progresses,
runs out of ideas, or hits `max_steps`.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from pydantic import BaseModel, Field

from ..config import Settings, get_settings
from .browser_session import Action, BrowserSession, BrowserUnavailable
from .forms import (
    fill_form, find_matching_select, form_frontier, has_cascade_hint,
    option_sweep_candidates, radio_group_key, submit_candidates,
)
from .goals import (
    MIN_FORMULARY_SCORE, DiscoveredDoc, DiscoveredPlan, GoalStatus, evaluate,
    is_placeholder_option,
)
from .page_state import Element, PageSnapshot, contract_tokens
from .reasoning import (Planner, looks_like_plan_picker, more_results_controls,
                        plan_tabs)
from .recipe import (
    NavRecipe, RecipeStore, describe_target, parameterise, step_hint, utc_now,
)

ACTION_KINDS = ("click", "fill", "select", "check", "press", "goto", "wait",
                "scroll", "done", "give_up")

_ZIP_RE = re.compile(r"\bzip\b|zipcode|postal|post ?code", re.I)
_YEAR_RE = re.compile(r"\byear\b", re.I)
_PLAN_SELECT_RE = re.compile(r"plan type|type of plan|coverage|product|\bplan\b", re.I)
_SUBMIT_RE = re.compile(
    r"\b(find|search|continue|submit|view|go|show|see|next|apply|update|get)\b", re.I)
_DRUG_RE = re.compile(
    r"drug guide|drug list|druglist|formular|pharmac|prescription|covered drug|"
    r"medication", re.I)
_ROSTER_RE = re.compile(
    r"find (?:a |your )?plans?|shop plans?|browse plans?|see all plans|view plans|"
    r"plans in your area|medicare plans|all plans|compare plans", re.I)
_DETAIL_RE = re.compile(r"view plan details|plan details|see plan|plan detail", re.I)
_COMPREHENSIVE_RE = re.compile(r"comprehensive|complete", re.I)

# Goals whose prize is a document, so the same link/button ranking applies:
# `drug_guide_docs` sweeps a whole site, `plan_documents` works one plan page.
_DOC_GOALS = ("drug_guide_docs", "plan_documents")

# Context keys that are user input worth typing into a matching field.
_FILLABLE_KEYS = ("zip", "year", "state", "county", "city", "member_id",
                  "group_number", "plan_year")


def _norm(text: Optional[str]) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip().lower()


def _tokens(text: Optional[str]) -> List[str]:
    return [t for t in re.split(r"[^a-z0-9]+", _norm(text)) if t]


def _overlap(a: Optional[str], b: Optional[str]) -> float:
    ta, tb = set(_tokens(a)), set(_tokens(b))
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / max(len(ta), len(tb))


class NavResult(BaseModel):
    goal: str
    success: bool
    start_url: str
    steps_taken: List[Action] = Field(default_factory=list)
    status: GoalStatus
    transcript: List[str] = Field(default_factory=list)
    used_llm: bool = False
    used_recipe: bool = False
    error: Optional[str] = None

    @property
    def steps(self) -> int:
        return len(self.steps_taken)


class Navigator:
    """Drives a `BrowserSession` toward a goal and remembers how it got there."""

    def __init__(self, session: BrowserSession, settings: Optional[Settings] = None,
                 llm: Any = None, recipes: Optional[RecipeStore] = None,
                 max_steps: int = 16):
        self.session = session
        self.s = settings or get_settings()
        if llm is None:
            try:
                from ..llm import get_llm
                llm = get_llm()
            except Exception:  # noqa: BLE001
                llm = None
        self.llm = llm
        self.recipes = recipes if recipes is not None else RecipeStore()
        self.max_steps = max(1, int(max_steps))
        self._blocked: set = set()
        self._tried: set = set()
        self._scrolls = 0
        self._used_llm = False
        # Page fingerprints we have already run a whole-form pass over, so a
        # form that re-renders unchanged is never filled twice.
        self._form_filled: set = set()
        # Everything the last sweep_options() run logged, in order.
        self.sweep_transcript: List[str] = []
        # Everything the last drill_plans() sweep logged, in order. Kept on the
        # navigator (not on a NavResult) because a sweep is many runs.
        self.drill_transcript: List[str] = []
        # The deliberation layer: observe -> think -> act -> reflect. Its
        # memory of which strategies failed on which kind of page carries over
        # between runs on the same navigator (i.e. across one payer's pages).
        self.planner = Planner(self)
        # Contract-plan ids ("H1234-001") the CMS roster says this payer sells
        # in the ZIP. When set, a roster search is not "done" at the first
        # plan id it sees -- it keeps loading results until these are covered
        # or the page has nothing more to show.
        self.expected_plans: set = set()
        # When True, a form whose last picker lists individual PLANS is swept
        # over every plan instead of stopping at the first option's document.
        self.sweep_plan_pickers: bool = True
        self.max_picker_options: int = 60
        # The last completed form: where it was, the steps that filled it, and
        # which of those steps chose from a plan-list picker.
        self._last_form: Optional[Dict[str, Any]] = None

    # -- bookkeeping --------------------------------------------------------
    def _reset(self) -> None:
        self._blocked = set()
        self._tried = set()
        self._scrolls = 0
        self._used_llm = False
        self._form_filled = set()
        self._last_form = None
        self._replay_end = None

    @staticmethod
    def _signature(action: Action) -> Tuple[str, str, str]:
        return ((action.kind or "").lower(), action.selector or "",
                _norm(action.value))

    @staticmethod
    def _fingerprint(snapshot: PageSnapshot) -> str:
        """What the page *is* right now.

        Deliberately element state, not text: a form that re-renders "please
        choose a plan year" after a premature submit has changed its words but
        not moved us anywhere, and that must read as no progress.
        """
        parts = [snapshot.url or "", str(len(snapshot.elements))]
        for el in snapshot.elements:
            parts.append("|".join([
                str(el.ref), el.role, _norm(el.name), _norm(el.value),
                "1" if el.checked else "0", el.href or "",
                "v" if el.visible else "h", el.aria_expanded or "",
            ]))
        return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()

    def _captured(self) -> Sequence[Any]:
        try:
            return self.session.captured_documents()
        except Exception:  # noqa: BLE001
            return ()

    # -- public entry point -------------------------------------------------
    def run(self, goal: str, start_url: str, context: Dict[str, str],
            payer_id: Optional[str] = None, use_recipe: bool = True,
            record: bool = True) -> NavResult:
        context = {k: str(v) for k, v in (context or {}).items() if v is not None}
        transcript: List[str] = []
        self._reset()
        try:
            if use_recipe and payer_id and self.recipes is not None:
                recipe = self.recipes.load(payer_id, goal)
                if recipe is not None:
                    try:
                        replayed = self._replay(recipe, goal, start_url, context,
                                                transcript)
                    except BrowserUnavailable:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        # A recipe goes stale the moment a payer reorganises
                        # their site: the recorded start_url stops resolving or
                        # a step throws. That must cost us one wasted attempt,
                        # not the whole run -- fall through and re-explore from
                        # the caller's start_url instead of giving up.
                        transcript.append(
                            f"recipe replay failed ({type(exc).__name__}: {exc}); "
                            f"re-exploring from {start_url}")
                        try:
                            self.recipes.record_outcome(recipe, False)
                        except Exception:
                            pass
                        replayed = None
                    if replayed is not None:
                        return replayed
                    self._reset()
            return self._explore(goal, start_url, context, payer_id, record, transcript)
        except BrowserUnavailable as exc:
            transcript.append(f"browser unavailable: {exc}")
            return NavResult(
                goal=goal, success=False, start_url=start_url,
                status=GoalStatus(goal=goal, satisfied=False,
                                  note="browser unavailable"),
                transcript=transcript, used_llm=self._used_llm, used_recipe=False,
                error=f"BrowserUnavailable: {exc}")
        except Exception as exc:  # noqa: BLE001
            transcript.append(f"navigation aborted: {type(exc).__name__}: {exc}")
            return NavResult(
                goal=goal, success=False, start_url=start_url,
                status=GoalStatus(goal=goal, satisfied=False, note="navigation failed"),
                transcript=transcript, used_llm=self._used_llm, used_recipe=False,
                error=f"{type(exc).__name__}: {exc}")

    # -- plan -> that plan's own formulary ----------------------------------
    def drill_plans(self, plans: List[DiscoveredPlan], context: Dict[str, str],
                    payer_id: Optional[str] = None, max_plans: int = 25,
                    per_plan_steps: int = 6) -> Dict[str, List[DiscoveredDoc]]:
        """For each plan that has a detail_url, open it and collect that plan's
        formulary documents. Returns ``{contract_plan_or_name: [DiscoveredDoc]}``.

        This is the step that turns "here are 14 plans" into "here is the drug
        list *for* H5970-031". Each plan is one independent `run()` of the
        `plan_documents` goal, so the same heuristics, the same document
        scoring and the same give-up guard apply per plan.

        Three deliberate choices:

        * **One plan can never sink the sweep.** A dead detail link, a timeout
          or a page with nothing on it is recorded in the transcript and the
          loop moves on. `run()` already converts its own failures into a
          NavResult, and the remaining surprises are caught here.
        * **Only credible documents come back.** A plan page is precisely where
          a claim form or an enrollment kit sits beside the formulary, so
          anything under MIN_FORMULARY_SCORE is dropped rather than returned
          and downloaded as if it were a drug list.
        * **Recipes are not replayed per plan.** A recipe is keyed by
          (payer, goal) and carries its own recorded `start_url`, which replay
          prefers over the caller's -- so replaying one here would send every
          plan to whichever plan's page was recorded first and hand back the
          same document for all of them. Each plan is explored on its own.
        """
        found: Dict[str, List[DiscoveredDoc]] = {}
        self.drill_transcript = []
        outer_max_steps = self.max_steps
        self.max_steps = max(1, int(per_plan_steps))
        try:
            drillable = [p for p in (plans or []) if p.detail_url]
            self.drill_transcript.append(
                f"drilling {min(len(drillable), max_plans)} of {len(plans or [])} "
                f"plan(s) with a detail link")
            # What worked on the first plan page usually works on the next:
            # the same "Plan resources" accordion, the same "Drug list" tab.
            # Try that learned route first (seconds), explore only if it misses.
            learned: List[Action] = []
            for plan in drillable[:max(0, int(max_plans))]:
                key = plan.contract_plan or plan.name or plan.detail_url or "?"
                res = None
                if learned:
                    lines: List[str] = []
                    try:
                        self._reset()
                        ok, steps, status = self._replay_steps(
                            "plan_documents", plan.detail_url, learned, context, lines)
                    except BrowserUnavailable:
                        ok = False
                    except Exception:  # noqa: BLE001
                        ok = False
                    if ok:
                        res = NavResult(goal="plan_documents", success=True,
                                        start_url=plan.detail_url, steps_taken=steps,
                                        status=status,
                                        transcript=["reused the route learned on an "
                                                    "earlier plan page"] + lines)
                try:
                    if res is None:
                        res = self.run("plan_documents", plan.detail_url, context,
                                       payer_id=payer_id, use_recipe=False, record=False)
                        if res.success and res.steps_taken and not learned:
                            learned = [parameterise(a, context) for a in res.steps_taken
                                       if (a.kind or "").lower() not in ("scroll", "wait")]
                except Exception as exc:  # noqa: BLE001
                    # BrowserUnavailable included: the next plan may still work
                    # if the session recovers, and a partial sweep beats none.
                    self.drill_transcript.append(
                        f"{key}: drill failed ({type(exc).__name__}: {exc})")
                    continue
                docs = [d.model_copy(update={"contract_plan": plan.contract_plan,
                                             "plan_name": plan.name})
                        for d in res.status.docs if d.score >= MIN_FORMULARY_SCORE]
                if docs and plan.inferred and not self._page_names_plan(plan):
                    self.drill_transcript.append(
                        f"{key}: the inferred page {plan.detail_url} does not name this "
                        f"plan -- its {len(docs)} document(s) are not trusted")
                    docs = []
                self.drill_transcript.append(
                    f"{key}: {plan.detail_url} -> {len(docs)} drug list(s) "
                    f"in {len(res.steps_taken)} step(s) [{res.status.note}]")
                self.drill_transcript.extend(f"  {line}" for line in res.transcript)
                if docs:
                    found[key] = docs
        finally:
            self.max_steps = outer_max_steps
        self.drill_transcript.append(
            f"drill-down produced documents for {len(found)} plan(s)")
        return found

    def _page_names_plan(self, plan: DiscoveredPlan) -> bool:
        """Does the page we are on actually show this plan (id or name)?"""
        from .reasoning import token_variants
        try:
            snap = self.session.snapshot()
        except Exception:  # noqa: BLE001
            return False
        hay = f"{snap.url} {snap.text or ''}".lower()
        squashed = re.sub(r"[^a-z0-9]", "", hay)
        for variant in token_variants(plan.contract_plan or ""):
            if variant.lower() in hay or re.sub(r"[^a-z0-9]", "", variant.lower()) in squashed:
                return True
        name = _norm(plan.name)
        return bool(name) and len(name) >= 8 and name in _norm(snap.text)

    # -- 1. replay ----------------------------------------------------------
    def _replay(self, recipe: NavRecipe, goal: str, start_url: str,
                context: Dict[str, str], transcript: List[str]) -> Optional[NavResult]:
        """Run a saved recipe. Returns None (and records a failure) if it misses."""
        transcript.append(f"replaying recipe {recipe.summary()}")
        ok, steps, status = self._replay_steps(goal, recipe.start_url or start_url,
                                               recipe.steps, context, transcript)
        if ok:
            transcript.append(f"recipe satisfied {goal} in {len(steps)} step(s)")
            try:
                self.recipes.record_outcome(recipe, True)
            except Exception:  # noqa: BLE001
                pass
            return NavResult(goal=goal, success=True, start_url=start_url,
                             steps_taken=steps, status=status, transcript=transcript,
                             used_llm=False, used_recipe=True)

        end = getattr(self, "_replay_end", None)
        if goal == "plan_roster" and end and end[1]:
            # The recipe got us to the roster but this ZIP's list is longer
            # than the one it was recorded on: keep going from here rather
            # than starting over.
            transcript.append(f"recipe reached the roster ({len(end[1])} plan(s)); "
                              f"continuing to load the rest of the list")
            try:
                self.recipes.record_outcome(recipe, True)
            except Exception:  # noqa: BLE001
                pass
            result = self._explore(goal, start_url, context, None, False, transcript,
                                   resume=end)
            result.used_recipe = True
            return result
        transcript.append("recipe did not reach the goal; falling back to exploring")
        try:
            self.recipes.record_outcome(recipe, False)
        except Exception:  # noqa: BLE001
            pass
        return None

    def _replay_steps(self, goal: str, start_url: str, recorded: Sequence[Action],
                      context: Dict[str, str], transcript: List[str]
                      ) -> Tuple[bool, List[Action], GoalStatus]:
        """Open `start_url` and re-apply `recorded` steps, re-pointed at the live page."""
        steps: List[Action] = []
        snapshot = self.session.goto(start_url)
        status = evaluate(goal, snapshot, self._captured())
        roster: Dict[str, DiscoveredPlan] = {}
        self._merge_roster(roster, status)
        status = self._roster_status(goal, snapshot, status, roster)

        for index, step in enumerate(recorded, 1):
            if status.satisfied:
                break
            rendered = step.render(context)
            resolved = self._resolve(rendered, snapshot)
            if resolved is None:
                transcript.append(
                    f"replay step {index} ({rendered.describe()}) no longer matches "
                    f"anything on {snapshot.url}")
                break
            try:
                snapshot = self.session.act(resolved, snapshot)
            except BrowserUnavailable:
                raise
            except Exception as exc:  # noqa: BLE001
                transcript.append(f"replay step {index} failed: "
                                  f"{type(exc).__name__}: {exc}")
                break
            steps.append(resolved)
            status = evaluate(goal, snapshot, self._captured())
            self._merge_roster(roster, status)
            status = self._roster_status(goal, snapshot, status, roster)
            transcript.append(f"replay step {index}: {resolved.describe()} -> "
                              f"{status.note}")
        self._replay_end = (snapshot, roster, steps)
        return bool(status.satisfied), steps, status

    def _resolve(self, action: Action, snapshot: PageSnapshot) -> Optional[Action]:
        """Re-point a recorded step at the live page.

        Recorded CSS selectors are the fast path, but they go stale (and for a
        parameterised step they are actively wrong -- a recipe recorded on the
        2026 radio must click the 2025 one when the context says 2025). So the
        target is re-found from the step's role/name hint and its rendered
        value, and the recorded selector is only the tie-breaker.
        """
        kind = (action.kind or "").lower()
        if kind in ("goto", "wait", "scroll", "done", "give_up"):
            return action.model_copy()

        role_hint, name_hint = step_hint(action)
        best: Optional[Element] = None
        best_score = 0.0
        for el in snapshot.interactive():
            score = self._target_score(el, action, role_hint, name_hint)
            if score > best_score:
                best, best_score = el, score
        # A bare role match (2.0) is not enough: "some button" is how a replay
        # ends up clicking the wrong thing on a redesigned page.
        if best is not None and best_score >= 3.0:
            return action.model_copy(update={"ref": best.ref, "selector": best.selector})
        if action.selector and any(el.selector == action.selector
                                   for el in snapshot.elements):
            return action.model_copy(update={"ref": None})
        return None

    @staticmethod
    def _target_score(el: Element, action: Action, role_hint: Optional[str],
                      name_hint: Optional[str]) -> float:
        kind = (action.kind or "").lower()
        allowed = {"fill": ("input",), "select": ("select",),
                   "check": ("radio", "checkbox"), "click": ("button", "link"),
                   "press": ("input", "button", "select")}.get(kind)
        if allowed and el.role not in allowed:
            return -1.0
        score = 0.0
        if role_hint and el.role == role_hint:
            score += 2.0
        name = _norm(el.name)
        hint = _norm(name_hint)
        if hint:
            if name == hint:
                score += 4.0
            elif hint and (hint in name or name in hint):
                score += 2.5
            else:
                score += 1.5 * _overlap(name, hint)
        value = _norm(action.value)
        if value and kind == "check":
            if _norm(el.value) == value or name == value:
                score += 8.0
            elif value in name or value in _norm(el.value):
                score += 3.0
        if value and kind == "select":
            options = [_norm(o) for o in (el.options or [])]
            if any(o == value for o in options):
                score += 4.0
            elif any(value in o for o in options):
                score += 2.0
        if value and kind == "click" and value in name:
            score += 1.0
        if action.selector and el.selector == action.selector:
            score += 1.5
        return score

    # -- 2. explore ---------------------------------------------------------
    def _explore(self, goal: str, start_url: str, context: Dict[str, str],
                 payer_id: Optional[str], record: bool,
                 transcript: List[str],
                 resume: Optional[Tuple[PageSnapshot, Dict[str, DiscoveredPlan],
                                        List[Action]]] = None) -> NavResult:
        if resume is not None:
            snapshot, roster, prior_steps = resume
            roster = dict(roster)
            transcript.append(f"resume at {snapshot.url}")
        else:
            snapshot = self.session.goto(start_url)
            roster, prior_steps = {}, []
            transcript.append(f"start {snapshot.url} ({len(snapshot.elements)} elements)")
        status = evaluate(goal, snapshot, self._captured())
        steps: List[Action] = list(prior_steps)
        journal: List[Dict[str, Any]] = []
        # A roster is accumulated across pages of results, not read off one.
        self._merge_roster(roster, status)
        status = self._roster_status(goal, snapshot, status, roster)
        # Pages we left that still had untried moves -- somewhere to come back
        # to when the path we took dead-ends, instead of giving up.
        breadcrumbs: List[str] = []

        if status.satisfied:
            transcript.append(f"goal already satisfied on arrival: {status.note}")

        step_no = 0
        while not status.satisfied and step_no < self.max_steps:
            step_no += 1
            before = self._fingerprint(snapshot)

            # A page that *is* a form gets completed as one composite step --
            # every control it shows, in order, re-snapshotting between each --
            # instead of one recognisable control per step. Cascading pickers
            # (plan type -> state -> county -> plan) only ever finish this way.
            composite = self._form_pass(goal, snapshot, context, transcript,
                                        steps, journal, step_no)
            if composite is not None:
                snapshot, status = composite
                self._merge_roster(roster, status)
                status = self._roster_status(goal, snapshot, status, roster)
                continue

            missing = len(self.expected_plans - set(roster)) if self.expected_plans else 0
            action, thought, assessment = self.planner.deliberate(
                step_no, goal, snapshot, context, status, self._captured(),
                expected_missing=missing)
            transcript.extend(thought.lines())
            kind = (action.kind or "").lower()
            if kind in ("done", "give_up"):
                # Backtrack before giving up: the dead end is this page, not
                # necessarily the whole site.
                if breadcrumbs:
                    back = breadcrumbs.pop()
                    transcript.append(f"step {step_no}: dead end at {snapshot.url}; "
                                      f"backtracking to {back}")
                    try:
                        snapshot = self.session.goto(back)
                        status = self._roster_status(
                            goal, snapshot, evaluate(goal, snapshot, self._captured()),
                            roster)
                        continue
                    except BrowserUnavailable:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        transcript.append(f"  backtrack failed ({type(exc).__name__})")
                transcript.append(f"step {step_no}: {kind} -- "
                                  f"{action.reason or 'no candidate moves left'}")
                break

            element = snapshot.by_ref(action.ref) if action.ref is not None else None
            signature = self._signature(action)
            self._tried.add(signature)
            if kind == "scroll":
                self._scrolls += 1

            prior_snapshot, prior_status = snapshot, status
            try:
                new_snapshot = self.session.act(action, snapshot)
            except BrowserUnavailable:
                raise
            except Exception as exc:  # noqa: BLE001
                self._blocked.add(signature)
                transcript.append(f"step {step_no}: {action.describe()} FAILED "
                                  f"({type(exc).__name__}: {exc})")
                thought.outcome = f"the action failed ({type(exc).__name__})"
                transcript.append(thought.reflection_line())
                continue

            steps.append(action)
            after = self._fingerprint(new_snapshot)
            progressed = after != before
            journal.append({
                "action": action,
                "progressed": progressed,
                "url_after": new_snapshot.url,
                "link_href": element.href if (element is not None
                                              and element.role == "link") else None,
            })
            if _page_changed(prior_snapshot, new_snapshot):
                breadcrumbs.append(prior_snapshot.url)
                breadcrumbs = breadcrumbs[-6:]
            snapshot = new_snapshot
            status = evaluate(goal, snapshot, self._captured())
            self._merge_roster(roster, status)
            status = self._roster_status(goal, snapshot, status, roster)
            transcript.append(
                f"step {step_no}: {action.describe()} "
                f"[{'changed' if progressed else 'NO CHANGE'}] -> {status.note}")
            self.planner.reflect(thought, assessment, prior_snapshot, snapshot,
                                 prior_status, status, progressed, self._captured())
            transcript.append(thought.reflection_line())
            if not progressed:
                self._blocked.add(signature)

        if not status.satisfied and step_no >= self.max_steps:
            transcript.append(f"stopped: reached max_steps={self.max_steps}")
        if goal == "plan_roster" and roster and not status.satisfied:
            # Out of steps with plans in hand is a partial success, not a
            # failure: report what we have and say it may be incomplete.
            status = GoalStatus(goal=goal, satisfied=True, plans=list(roster.values()),
                                note=f"{len(roster)} plan(s) collected before the step "
                                     f"budget ran out (the list may be incomplete)")

        # A cascade that produced nothing credible was probably only ever asked
        # about ONE product category. Sweeping the categories is the difference
        # between "Aetna has no drug guide" and "Aetna has one per plan type".
        swept = False
        if not status.satisfied and goal == "drug_guide_docs":
            swept_status = self._maybe_sweep(goal, start_url, context, status,
                                             transcript)
            if swept_status is not None:
                status = swept_status
                swept = True

        # A form that ends in a plan-list picker hides one document per plan.
        # Stopping at the first option's document is the "only one plan came
        # back" failure -- sweep the picker instead.
        if status.satisfied and goal in _DOC_GOALS and self.sweep_plan_pickers \
                and self._last_form and self._last_form.get("picker") is not None:
            picked = self.sweep_plan_picker(goal, context, transcript)
            if picked is not None and len(picked.docs) > len(status.docs):
                status = picked

        result = NavResult(goal=goal, success=bool(status.satisfied),
                           start_url=start_url, steps_taken=steps, status=status,
                           transcript=transcript, used_llm=self._used_llm,
                           used_recipe=False,
                           error=None if status.satisfied else
                           f"goal {goal!r} not reached: {status.note}")

        # A sweep answers with the merged result of many separate passes, so
        # the journal is not the path that produced it -- recording it would
        # save a recipe that replays one option and calls it the whole payer.
        if status.satisfied and record and not swept and payer_id \
                and self.recipes is not None:
            try:
                recipe = self._build_recipe(payer_id, goal, start_url, journal, context)
                path = self.recipes.save(recipe)
                transcript.append(f"recorded recipe -> {path}")
            except Exception as exc:  # noqa: BLE001
                transcript.append(f"could not record recipe: {type(exc).__name__}: {exc}")
        return result

    # -- roster accumulation ------------------------------------------------
    @staticmethod
    def _merge_roster(roster: Dict[str, DiscoveredPlan], status: GoalStatus) -> None:
        if status.goal != "plan_roster":
            return
        for plan in status.plans or []:
            key = plan.contract_plan or plan.detail_url or plan.name
            if not key:
                continue
            known = roster.get(key)
            if known is None:
                roster[key] = plan
            else:
                # Keep the richer record (a later page may add the detail link).
                update = {k: v for k, v in plan.model_dump().items()
                          if v and not getattr(known, k)}
                if update:
                    roster[key] = known.model_copy(update=update)

    def _roster_status(self, goal: str, snapshot: PageSnapshot, status: GoalStatus,
                       roster: Dict[str, DiscoveredPlan]) -> GoalStatus:
        """Is the roster *complete*, not merely non-empty?

        Seeing one plan id used to end the search. A plan finder shows the
        first page of results, a "featured" plan, or one plan type's tab; the
        rest is behind "Show more plans", a page-2 link or a PDP tab. So the
        goal counts as reached only when plans are in hand AND either every
        expected plan (from the CMS roster) is covered, or the page offers no
        further way to extend the list that we have not already tried.
        """
        if goal != "plan_roster" or not roster:
            return status
        plans = list(roster.values())
        found = {p.contract_plan for p in plans if p.contract_plan}
        if self.expected_plans:
            missing = self.expected_plans - found
            if not missing:
                return GoalStatus(goal=goal, satisfied=True, plans=plans,
                                  note=f"all {len(self.expected_plans)} expected plan(s) "
                                       f"found ({len(found)} plan id(s) in total)")
        extend = [el for el in more_results_controls(snapshot) + plan_tabs(snapshot)
                  if self._signature(Action(kind="click", ref=el.ref,
                                            selector=el.selector)) not in self._tried
                  and self._signature(Action(kind="click", ref=el.ref,
                                             selector=el.selector)) not in self._blocked]
        if extend:
            want = (f"; {len(self.expected_plans - found)} expected plan(s) not seen yet"
                    if self.expected_plans else "")
            return GoalStatus(goal=goal, satisfied=False, plans=plans,
                              note=f"{len(found)} plan id(s) so far, and the list "
                                   f"continues behind {(extend[0].name or '')[:30]!r}{want}")
        note = f"{len(found)} plan(s) with a contract id; no further results to load"
        if self.expected_plans:
            missing = self.expected_plans - found
            if missing:
                note += (f" ({len(missing)} of {len(self.expected_plans)} expected "
                         f"plan(s) never listed on the site)")
        return GoalStatus(goal=goal, satisfied=bool(found), plans=plans, note=note)

    # -- 2a. the form-completion pass ---------------------------------------
    def _form_pass(self, goal: str, snapshot: PageSnapshot,
                   context: Dict[str, str], transcript: List[str],
                   steps: List[Action], journal: List[Dict[str, Any]],
                   step_no: int) -> Optional[Tuple[PageSnapshot, GoalStatus]]:
        """Complete every control on the page, then press submit. One step.

        Returns ``(snapshot, status)`` when it ran, or ``None`` when this page
        is not a form worth completing and the single-action heuristics should
        answer instead.

        Two conditions bring it in. Two or more controls needing a value is the
        obvious one. The subtler one is a single control plus a *cascade hint*
        -- a select rendered disabled or empty because it is waiting to be
        populated. That is Aetna's shape on arrival: one usable plan-type
        picker and three placeholders, which looks like a trivial page and is
        actually a four-step form.
        """
        fingerprint = self._fingerprint(snapshot)
        if fingerprint in self._form_filled:
            return None
        frontier = form_frontier(snapshot, context)
        if not frontier:
            return None
        if len(frontier) < 2 and not has_cascade_hint(snapshot):
            return None
        self._form_filled.add(fingerprint)

        # Each control we answer is one recordable step, so a recipe can replay
        # the completed form without re-deriving it.
        state = {"fingerprint": fingerprint}

        def on_step(action: Action, after_snapshot: PageSnapshot) -> None:
            after = self._fingerprint(after_snapshot)
            steps.append(action)
            self._tried.add(self._signature(action))
            journal.append({"action": action,
                            "progressed": after != state["fingerprint"],
                            "url_after": after_snapshot.url, "link_href": None})
            state["fingerprint"] = after

        form_url = snapshot.url
        pickers = {el.selector: el for el in snapshot.interactive(include_links=False)
                   if looks_like_plan_picker(el)}
        try:
            snapshot, actions, notes = fill_form(self.session, snapshot, context,
                                                 on_step=on_step)
            self._remember_form(form_url, actions, pickers, snapshot)
        except BrowserUnavailable:
            raise
        except Exception as exc:  # noqa: BLE001
            transcript.append(f"step {step_no}: form completion failed "
                              f"({type(exc).__name__}: {exc})")
            return snapshot, evaluate(goal, snapshot, self._captured())

        status = evaluate(goal, snapshot, self._captured())
        transcript.append(
            f"step {step_no}: completed form -- {len(actions)} control(s) of "
            f"{len(frontier)} on the frontier: " + "; ".join(notes[:8]))
        if status.satisfied:
            transcript.append(f"  the form itself satisfied {goal}: {status.note}")
            return snapshot, status

        pressed = False
        for button in submit_candidates(snapshot, goal)[:3]:
            action = Action(kind="click", ref=button.ref, selector=button.selector,
                            reason=describe_target(button.role, button.name,
                                                   "submit the completed form"))
            signature = self._signature(action)
            if signature in self._blocked:
                continue
            before = self._fingerprint(snapshot)
            try:
                snapshot = self.session.act(action, snapshot)
            except BrowserUnavailable:
                raise
            except Exception as exc:  # noqa: BLE001
                self._blocked.add(signature)
                transcript.append(f"step {step_no}: submit {action.describe()} "
                                  f"FAILED ({type(exc).__name__}: {exc})")
                continue
            pressed = True
            steps.append(action)
            self._tried.add(signature)
            after = self._fingerprint(snapshot)
            journal.append({"action": action, "progressed": after != before,
                            "url_after": snapshot.url, "link_href": None})
            status = evaluate(goal, snapshot, self._captured())
            transcript.append(
                f"step {step_no}: submitted with {action.describe()} "
                f"[{'changed' if after != before else 'NO CHANGE'}] -> {status.note}")
            if after == before:
                self._blocked.add(signature)
            if status.satisfied or after != before:
                break
        if not pressed:
            transcript.append(f"step {step_no}: no submit button on this form")
        return snapshot, status

    # -- 2a'. sweeping a plan-list picker -----------------------------------
    def _remember_form(self, form_url: str, actions: List[Action],
                       pickers: Dict[str, Element], after: PageSnapshot) -> None:
        """Note which step of a completed form chose from a list of PLANS.

        A picker is often only populated mid-cascade (state -> county ->
        plan), so it is looked for both before the form pass and in the
        snapshot after it.
        """
        for el in after.interactive(include_links=False):
            if looks_like_plan_picker(el):
                pickers.setdefault(el.selector, el)
        picker_index, options = None, []
        for i, action in enumerate(actions):
            if (action.kind or "").lower() != "select":
                continue
            el = pickers.get(action.selector or "")
            if el is None:
                continue
            picker_index = i
            live = next((c for c in after.interactive(include_links=False)
                         if c.selector == el.selector), el)
            options = [o for o in (live.options or el.options or [])
                       if not is_placeholder_option(o)]
        self._last_form = {"url": form_url, "actions": list(actions),
                           "picker": picker_index, "options": options}

    def sweep_plan_picker(self, goal: str, context: Dict[str, str],
                          transcript: List[str]) -> Optional[GoalStatus]:
        """Re-run a completed form once per plan in its plan picker.

        The form is replayed from its own URL with every earlier answer
        (state, county, ...) re-applied and only the picker's choice changed,
        then submitted; each plan's documents are tagged with that plan's
        name, so the drug lists come back plan by plan instead of "the first
        plan's formulary, for everyone".
        """
        form = self._last_form or {}
        index = form.get("picker")
        actions: List[Action] = form.get("actions") or []
        options: List[str] = list(form.get("options") or [])
        if index is None or not actions or len(options) < 2:
            return None
        done = _norm(actions[index].value)
        todo = [o for o in options if _norm(o) != done][: max(0, self.max_picker_options - 1)]
        transcript.append(f"the form ends in a plan picker with {len(options)} plan(s); "
                          f"sweeping all of them (one form submission per plan)")
        merged: Dict[str, DiscoveredDoc] = {}
        first = evaluate(goal, self.session.snapshot(), self._captured()) \
            if hasattr(self.session, "snapshot") else None
        for doc in (first.docs if first else []):
            merged.setdefault(doc.url, doc.model_copy(update={
                "plan_name": doc.plan_name or actions[index].value,
                "contract_plan": doc.contract_plan or _first_token(actions[index].value)}))
        for option in todo:
            try:
                snapshot = self.session.goto(form["url"])
                for i, recorded in enumerate(actions):
                    step = recorded.model_copy(update={"value": option}) if i == index \
                        else recorded
                    resolved = self._resolve(step.model_copy(update={"ref": None}), snapshot)
                    if resolved is None:
                        raise ValueError(f"form step {i + 1} no longer matches")
                    snapshot = self.session.act(resolved, snapshot)
                for button in submit_candidates(snapshot, goal)[:3]:
                    try:
                        snapshot = self.session.act(Action(
                            kind="click", ref=button.ref, selector=button.selector,
                            reason=describe_target(button.role, button.name,
                                                   "submit for the next plan")), snapshot)
                        break
                    except Exception:  # noqa: BLE001
                        continue
                found = evaluate(goal, snapshot, self._captured())
                credible = [d for d in found.docs if d.score >= MIN_FORMULARY_SCORE]
                new = 0
                for doc in credible:
                    if doc.url in merged:
                        shared = merged[doc.url]
                        if option not in shared.also_plans and option != shared.plan_name:
                            shared.also_plans.append(option)
                        continue
                    merged[doc.url] = doc.model_copy(update={
                        "plan_name": option,
                        "contract_plan": doc.contract_plan or _first_token(option)})
                    new += 1
                transcript.append(f"  {option[:60]}: {len(credible)} drug list(s)"
                                  + (f", {new} new" if new else " (shared with an earlier plan)"))
            except BrowserUnavailable:
                raise
            except Exception as exc:  # noqa: BLE001
                transcript.append(f"  {option[:60]}: failed ({type(exc).__name__}: {exc})")
        if not merged:
            return None
        docs = sorted(merged.values(), key=lambda d: (-d.score, d.url))
        return GoalStatus(goal=goal, satisfied=True, docs=docs,
                          note=f"swept {len(todo) + 1} plan(s) of the plan picker: "
                               f"{len(docs)} document(s)")

    # -- 2b. sweeping a category picker -------------------------------------
    def _maybe_sweep(self, goal: str, start_url: str, context: Dict[str, str],
                     status: GoalStatus,
                     transcript: List[str]) -> Optional[GoalStatus]:
        """Fall back to `sweep_options` when one pass found no drug list."""
        credible = [d for d in status.docs if d.score >= MIN_FORMULARY_SCORE]
        if credible:
            return None
        try:
            probe = self.session.goto(start_url)
        except Exception as exc:  # noqa: BLE001
            transcript.append(f"could not re-open {start_url} to sweep: "
                              f"{type(exc).__name__}: {exc}")
            return None
        if not option_sweep_candidates(probe):
            return None
        transcript.append("one pass produced no drug list; sweeping the "
                          "category picker for every option")
        try:
            swept = self.sweep_options(goal, start_url, context)
        except Exception as exc:  # noqa: BLE001
            transcript.append(f"option sweep failed: {type(exc).__name__}: {exc}")
            return None
        transcript.extend(f"  {line}" for line in self.sweep_transcript)
        if not swept.docs:
            return None
        return swept

    def sweep_options(self, goal: str, url: str, context: Dict[str, str],
                      max_options: int = 6) -> GoalStatus:
        """Complete the form once per category option and merge the documents.

        Aetna/UHC-style pickers hide a different document set behind each plan
        type; taking only the first option silently returns a fraction of the
        payer's formularies. So the whole form is completed once per option --
        reload, choose that option, `fill_form` whatever it cascades into,
        submit, harvest -- and the documents are merged, deduped by URL.

        One option's failure can never abort the sweep: a plan type with no
        counties, a submit button that does not appear, a timeout on one
        reload, all cost that option and nothing more.
        """
        self.sweep_transcript = []
        merged: Dict[str, DiscoveredDoc] = {}
        try:
            probe = self.session.goto(url)
        except Exception as exc:  # noqa: BLE001
            return GoalStatus(goal=goal, satisfied=False,
                              note=f"sweep could not open {url}: "
                                   f"{type(exc).__name__}: {exc}")
        candidates = option_sweep_candidates(probe)
        if not candidates:
            self.sweep_transcript.append("no category select to sweep")
            return evaluate(goal, probe, self._captured())

        element, options = candidates[0]
        options = options[:max(1, int(max_options))]
        label = element.name or element.selector or "select"
        self.sweep_transcript.append(
            f"sweeping {len(options)} option(s) of {label!r}")

        for option in options:
            try:
                snapshot = self.session.goto(url)
                target = find_matching_select(snapshot, element)
                if target is None:
                    self.sweep_transcript.append(
                        f"{option}: the category select is gone on reload")
                    continue
                snapshot = self.session.act(Action(
                    kind="select", ref=target.ref, selector=target.selector,
                    value=option,
                    reason=describe_target(target.role, target.name,
                                           f"sweep option {option!r}")), snapshot)
                snapshot, _actions, _notes = fill_form(self.session, snapshot,
                                                       context)
                for button in submit_candidates(snapshot, goal)[:3]:
                    try:
                        snapshot = self.session.act(Action(
                            kind="click", ref=button.ref, selector=button.selector,
                            reason=describe_target(button.role, button.name,
                                                   "submit the swept form")),
                            snapshot)
                        break
                    except Exception:  # noqa: BLE001
                        continue
                found = evaluate(goal, snapshot, self._captured())
                new = 0
                for doc in found.docs:
                    if doc.url not in merged:
                        merged[doc.url] = doc
                        new += 1
                self.sweep_transcript.append(
                    f"{option}: {len(found.docs)} document(s), {new} new")
            except Exception as exc:  # noqa: BLE001
                # Including BrowserUnavailable: one dead option must not end a
                # sweep that the remaining options can still answer.
                self.sweep_transcript.append(
                    f"{option}: failed ({type(exc).__name__}: {exc})")
                continue

        docs = sorted(merged.values(), key=lambda d: (-d.score, d.url))
        credible = [d for d in docs if d.score >= MIN_FORMULARY_SCORE]
        comprehensive = [d for d in credible if d.kind == "comprehensive"]
        satisfied = bool(comprehensive) or len(credible) >= 2
        note = (f"swept {len(options)} option(s) of {label!r}: {len(docs)} "
                f"document(s), {len(credible)} credible, "
                f"{len(comprehensive)} comprehensive")
        self.sweep_transcript.append(note)
        return GoalStatus(goal=goal, satisfied=satisfied, docs=docs, note=note)

    # -- 3. recording -------------------------------------------------------
    def _build_recipe(self, payer_id: str, goal: str, start_url: str,
                      journal: List[Dict[str, Any]],
                      context: Dict[str, str]) -> NavRecipe:
        """Turn a successful exploration into the shortest replayable path.

        Two compressions, both safe: steps that changed nothing are dropped
        (they were dead ends), and a leading run of plain link-follows becomes a
        better `start_url` -- if the only thing a click did was go to the href
        it advertised, the replay can just open that URL.
        """
        useful = [entry for entry in journal if entry["progressed"]]
        effective_start = start_url
        while useful:
            first = useful[0]
            href = first.get("link_href")
            action = first["action"]
            if ((action.kind or "").lower() == "click" and href
                    and href.startswith(("http://", "https://"))
                    and _same_url(href, first.get("url_after"))):
                effective_start = href
                useful.pop(0)
                continue
            break

        steps = [parameterise(entry["action"], context) for entry in useful]
        note = (f"recorded by exploration from {start_url}"
                if effective_start == start_url else
                f"recorded by exploration from {start_url}; "
                f"leading navigation collapsed into start_url")
        return NavRecipe(payer_id=payer_id, goal=goal, start_url=effective_start,
                         steps=steps, success_count=1,
                         last_success=utc_now(), notes=note)

    # -- decision -----------------------------------------------------------
    def decide(self, goal: str, snapshot: PageSnapshot, context: Dict[str, str],
               history: List[str]) -> Action:
        """One step. Never raises -- the worst case is `give_up`."""
        if self.llm is not None and getattr(self.llm, "available", False):
            try:
                action = self._llm_action(goal, snapshot, context, history)
            except Exception:  # noqa: BLE001
                action = None
            if action is not None:
                self._used_llm = True
                return action
        try:
            return self.heuristic_action(goal, snapshot, context, history)
        except Exception as exc:  # noqa: BLE001
            return Action(kind="give_up",
                          reason=f"heuristic failed: {type(exc).__name__}: {exc}")

    def _llm_action(self, goal: str, snapshot: PageSnapshot, context: Dict[str, str],
                    history: List[str]) -> Optional[Action]:
        system = (
            "You are driving a headless browser toward one goal on a health "
            "insurer's website. Choose exactly ONE next action on the page shown. "
            "Prefer filling every empty or required form control before pressing a "
            "submit button, because submitting an incomplete form only re-renders "
            "an error. Never repeat an action listed as already tried. Use the "
            "numbered `ref` of the element you want. Valid kinds: "
            + ", ".join(ACTION_KINDS) + ".")
        goal_text = {
            "plan_roster": "Reach the list of plans available in this ZIP code, "
                           "showing contract ids like H5970-031.",
            "drug_guide_docs": "Reach the page that links the drug guide / "
                               "formulary PDFs (the comprehensive covered-drug "
                               "list), and stop once those links are visible.",
            "plan_documents": "You are on ONE plan's page. Reach this plan's own "
                              "formulary / drug list document, and stop once that "
                              "link is visible. Ignore claim forms, enrollment "
                              "kits and benefit summaries.",
        }.get(goal, f"Reach the goal {goal!r}.")
        tried = sorted({f"{k} {s} {v}".strip() for k, s, v in self._tried})
        blocked = sorted({f"{k} {s} {v}".strip() for k, s, v in self._blocked})
        user = "\n".join([
            f"GOAL: {goal} -- {goal_text}",
            f"USER CONTEXT: {json.dumps(context, sort_keys=True)}",
            "",
            snapshot.to_prompt(),
            "",
            "ALREADY TRIED (do not repeat verbatim):",
            *([f"  - {t}" for t in tried[-12:]] or ["  (nothing yet)"]),
            "PRODUCED NO CHANGE (never repeat):",
            *([f"  - {b}" for b in blocked[-12:]] or ["  (none)"]),
            "RECENT LOG:",
            *(f"  {line}" for line in (history or [])[-6:]),
            "",
            "Answer with one action.",
        ])
        action = self.llm.structured(system, user, Action,
                                     model=getattr(self.s, "llm_cheap_model", None),
                                     max_tokens=400)
        if action is None:
            return None
        kind = (action.kind or "").lower()
        if kind not in ACTION_KINDS:
            return None
        element = snapshot.by_ref(action.ref) if action.ref is not None else None
        if action.ref is not None and element is None:
            return None
        if kind in ("click", "fill", "select", "check", "press"):
            if element is None and not action.selector:
                return None
            if element is not None and not action.selector:
                action = action.model_copy(update={"selector": element.selector})
        if self._signature(action) in self._blocked:
            return None
        if not action.reason and element is not None:
            action = action.model_copy(
                update={"reason": describe_target(element.role, element.name, "chosen by LLM")})
        return action

    # -- heuristics ---------------------------------------------------------
    def heuristic_action(self, goal: str, snapshot: PageSnapshot,
                         context: Dict[str, str], history: List[str]) -> Action:
        """Rank every move the page offers and take the best untried one."""
        candidates = self._candidates(goal, snapshot, context)
        best: Optional[Action] = None
        best_score = float("-inf")
        for score, action in candidates:
            signature = self._signature(action)
            if signature in self._blocked:
                continue
            adjusted = score - (60.0 if signature in self._tried else 0.0)
            if adjusted > best_score:
                best, best_score = action, adjusted
        if best is None:
            return Action(kind="give_up",
                          reason="no untried candidate moves on this page")
        return best

    def _candidates(self, goal: str, snapshot: PageSnapshot,
                    context: Dict[str, str]) -> List[Tuple[float, Action]]:
        """(score, action) for everything worth trying, highest score first.

        Scores are banded on purpose: form controls (80-100) always outrank
        submit buttons (40-62), which outrank navigation links (20-40). That
        ordering *is* the rule "fill the required fields before you click Find".
        """
        out: List[Tuple[float, Action]] = []
        year = (context.get("year") or context.get("plan_year") or "").strip()
        roster_visible = bool(contract_tokens(snapshot.text or ""))

        radios = [el for el in snapshot.interactive() if el.role == "radio"]
        radios_by_group: Dict[str, List[Element]] = {}
        for el in radios:
            radios_by_group.setdefault(_radio_group(el), []).append(el)
        any_radio_answered = any(el.checked for el in radios)

        for el in snapshot.interactive():
            name = el.name or ""
            hay = f"{name} {el.selector} {el.type or ''}"

            # --- text inputs -------------------------------------------------
            if el.role == "input" and (el.type or "text").lower() in (
                    "text", "search", "tel", "number", "email", ""):
                if (el.value or "").strip() and not (
                        _ZIP_RE.search(hay) and context.get("zip")
                        and _norm(el.value) != _norm(context["zip"])):
                    continue
                if _ZIP_RE.search(hay) and context.get("zip"):
                    out.append((100.0, Action(
                        kind="fill", ref=el.ref, selector=el.selector,
                        value=context["zip"],
                        reason=describe_target(el.role, name, "ZIP code field"))))
                    continue
                for key in _FILLABLE_KEYS:
                    value = context.get(key)
                    if not value or key == "zip":
                        continue
                    key_tokens = _tokens(key)
                    if key_tokens and all(tok in _tokens(hay) for tok in key_tokens):
                        out.append((88.0, Action(
                            kind="fill", ref=el.ref, selector=el.selector, value=value,
                            reason=describe_target(el.role, name,
                                                   f"context field {key}"))))
                        break

            # --- selects ------------------------------------------------------
            elif el.role == "select":
                current = (el.value or "").strip()
                if current and not is_placeholder_option(current):
                    continue
                option = _choose_option(el, context)
                if not option:
                    continue
                score = 92.0 if (_PLAN_SELECT_RE.search(name) or _YEAR_RE.search(name)) \
                    else 84.0
                out.append((score, Action(
                    kind="select", ref=el.ref, selector=el.selector, value=option,
                    reason=describe_target(el.role, name, f"choose {option!r}"))))

            # --- radios -------------------------------------------------------
            elif el.role == "radio":
                if el.checked:
                    continue
                key = _radio_group(el)
                if key.startswith("name:"):
                    group = radios_by_group.get(key) or [el]
                    if any(other.checked for other in group):
                        continue
                else:
                    # The DOM `name` was not recoverable from the selector (the
                    # control had a unique id), so grouping is a guess: treat
                    # every radio on the page as one group and stop as soon as
                    # any of them is answered rather than fighting our own click.
                    group = radios
                    if any_radio_answered:
                        continue
                label = f"{name} {el.value or ''}"
                if year and (_norm(name) == _norm(year) or _norm(el.value) == _norm(year)):
                    out.append((95.0, Action(
                        kind="check", ref=el.ref, selector=el.selector, value=year,
                        reason=describe_target(el.role, name, "plan year from context"))))
                elif year and year in label:
                    out.append((90.0, Action(
                        kind="check", ref=el.ref, selector=el.selector, value=year,
                        reason=describe_target(el.role, name, "plan year from context"))))
                elif _is_preferred_default(el, group):
                    # A required radio group with nothing matching the context
                    # still has to be answered before the form will submit.
                    out.append((66.0, Action(
                        kind="check", ref=el.ref, selector=el.selector,
                        value=(el.value or name or None),
                        reason=describe_target(el.role, name,
                                               "required choice, no context match"))))

            # --- buttons ------------------------------------------------------
            elif el.role == "button":
                if not (_SUBMIT_RE.search(name) or _DRUG_RE.search(name)):
                    continue
                score = 40.0
                if goal in _DOC_GOALS and _DRUG_RE.search(name):
                    score += 18.0
                if goal == "plan_roster" and re.search(r"\bplans?\b", name, re.I):
                    score += 15.0
                if _SUBMIT_RE.search(name):
                    score += 4.0
                out.append((score, Action(
                    kind="click", ref=el.ref, selector=el.selector,
                    reason=describe_target(el.role, name, "submit the form"))))

            # --- links --------------------------------------------------------
            elif el.role == "link":
                if el.is_document():
                    continue  # the documents are the prize, not a way to move
                target = f"{name} {el.href or ''}"
                if goal in _DOC_GOALS:
                    if not _DRUG_RE.search(target):
                        continue
                    score = 34.0
                    if _COMPREHENSIVE_RE.search(name):
                        score += 8.0
                    if _DRUG_RE.search(name):
                        score += 4.0
                    out.append((score, Action(
                        kind="click", ref=el.ref, selector=el.selector,
                        reason=describe_target(el.role, name, "drug guide link"))))
                elif goal == "plan_roster":
                    if _ROSTER_RE.search(target):
                        out.append((36.0, Action(
                            kind="click", ref=el.ref, selector=el.selector,
                            reason=describe_target(el.role, name, "plan finder link"))))
                    elif roster_visible and _DETAIL_RE.search(name):
                        out.append((20.0, Action(
                            kind="click", ref=el.ref, selector=el.selector,
                            reason=describe_target(el.role, name, "plan detail link"))))

        if self._scrolls < 2:
            out.append((5.0, Action(kind="scroll", value="1200",
                                    reason="reveal lazily rendered content")))
        out.sort(key=lambda pair: -pair[0])
        return out


# -- helpers -----------------------------------------------------------------

def _radio_group(el: Element) -> str:
    """Group radios the way the browser does: by their shared ``name=``."""
    return radio_group_key(el)


def _is_preferred_default(el: Element, group: Sequence[Element]) -> bool:
    """Pick one option out of an unanswered radio group: newest year, else first."""
    years = [(other, re.search(r"\b(20\d{2})\b", f"{other.name} {other.value or ''}"))
             for other in group]
    if all(match for _, match in years) and years:
        newest = max(years, key=lambda pair: pair[1].group(1))[0]
        return newest.ref == el.ref
    return bool(group) and group[0].ref == el.ref


def _choose_option(el: Element, context: Dict[str, str]) -> Optional[str]:
    """Best option for a <select>, never the '- Select -' placeholder."""
    options = [o for o in (el.options or []) if not is_placeholder_option(o)]
    if not options:
        return None
    label = el.name or ""
    place = "county" if re.search(r"\bcounty\b|\bparish\b", label, re.I) else (
        "state" if re.search(r"\bstate\b", label, re.I) else None)
    if place and (context.get(place) or context.get(f"{place}_name")):
        from .forms import _match_place
        return _match_place(options, place, context)
    year = (context.get("year") or context.get("plan_year") or "").strip()
    if year and (_YEAR_RE.search(label) or all(re.fullmatch(r"\s*\d{4}\s*", o)
                                               for o in options)):
        for option in options:
            if year in option:
                return option
    hint = context.get("plan_type_hint") or context.get("plan_type") or ""
    if hint:
        ranked = sorted(options, key=lambda o: -_overlap(o, hint))
        if _overlap(ranked[0], hint) > 0:
            return ranked[0]
        for option in options:
            if _norm(hint) in _norm(option):
                return option
    for option in options:
        if "medicare" in option.lower():
            return option
    return options[0]


def _same_url(a: Optional[str], b: Optional[str]) -> bool:
    def clean(url: Optional[str]) -> str:
        return (url or "").split("#")[0].rstrip("/")
    return bool(a) and clean(a) == clean(b)


def _page_changed(before: PageSnapshot, after: PageSnapshot) -> bool:
    """Did an action take us to a different page (not just change this one)?"""
    def base(url: Optional[str]) -> str:
        return (url or "").split("#")[0].rstrip("/")
    return base(before.url) != base(after.url)


def _first_token(text: Optional[str]) -> Optional[str]:
    tokens = contract_tokens(text or "")
    return tokens[0] if tokens else None
