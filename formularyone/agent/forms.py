"""A general form-completion engine: treat the page as a form, not as one click.

The single-action navigator asks "which control on this page do I recognise?"
and fills that one. Payer drug-list finders answer that question badly: Aetna,
UnitedHealthcare, Cigna and most Blue plans gate their formularies behind
**cascading pickers** -- plan type, then state, then county, then plan name --
where each selection triggers a JS reload that populates the next control. A
navigator that fills the one select whose label it recognises fills exactly one
of four, never completes the form, and never sees the drug guide.

So this module inverts the question. Instead of hunting for a recognisable
control it asks "what on this page still needs a value?", fills those in DOM
order, and -- crucially -- **recomputes the frontier after every single
action**. That one property is what makes a cascade work: choosing the state
repopulates the county select, and only then does the county appear as
something that needs a value. No payer-specific knowledge is involved, so the
same loop drives a four-step Aetna cascade, a Humana plan-type + plan-year
form, and a plain state picker.

Nothing here needs an LLM. Everything is a pure function over a
``PageSnapshot`` except `fill_form`, which drives a `BrowserSession`.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .browser_session import Action
from .goals import is_placeholder_option
from .page_state import Element, PageSnapshot
from .recipe import describe_target

# Input types we are willing to type into. Everything else (file, password,
# date pickers we cannot format) is left alone rather than guessed at.
TEXT_INPUT_TYPES = ("", "text", "search", "tel", "number", "email", "url")

# Context keys, and how a control's label/name/placeholder announces them.
# Ordered: the first regex that matches wins, so `county` is tested before the
# looser `state` never fires on "County/State".
_CONTEXT_FIELDS: Tuple[Tuple[str, Any], ...] = (
    ("zip", re.compile(r"\bzip\b|zipcode|postal|post ?code", re.I)),
    ("county", re.compile(r"\bcounty\b|\bparish\b|\bborough\b", re.I)),
    ("state", re.compile(r"\bstate\b|\bprovince\b", re.I)),
    ("city", re.compile(r"\bcity\b|\btown\b", re.I)),
    ("year", re.compile(r"\byear\b", re.I)),
    ("member_id", re.compile(r"member ?id|member number", re.I)),
    ("group_number", re.compile(r"group ?(?:number|no|#)", re.I)),
)

# A checkbox is only ever "something that needs a value" when it reads like a
# gate on the form. Ticking arbitrary checkboxes opts the user into things.
_CONSENT_RE = re.compile(
    r"\bagree\b|\baccept\b|\bconsent\b|\bterms\b|acknowledge|i am|i'm a", re.I)

_REQUIRED_RE = re.compile(r"\*|\brequired\b", re.I)

_SUBMIT_WORD_RE = re.compile(
    r"\b(find|search|show|view|continue|submit|go|see|get|next|display|apply|"
    r"look ?up|start)\b", re.I)
_SUBMIT_NEGATIVE_RE = re.compile(
    r"\b(reset|clear|cancel|back|close|remove|delete|start over|sign ?in|"
    r"log ?in|log ?out|register|print|share|feedback|chat|skip)\b", re.I)
_GOAL_WORD_RE: Dict[str, Any] = {
    "drug_guide_docs": re.compile(
        r"drug guide|drug list|druglist|formular|covered drug|medication|"
        r"pharmac|prescription", re.I),
    "plan_documents": re.compile(
        r"drug guide|drug list|druglist|formular|covered drug|medication|"
        r"document", re.I),
    "plan_roster": re.compile(r"\bplans?\b|coverage", re.I),
}

# Selects whose options are product *categories* -- the axis worth sweeping,
# because a different set of formularies hides behind each one.
_CATEGORY_RE = re.compile(
    r"plan type|type of plan|coverage type|product|category|plan|"
    r"member type|who (?:is this|are you)", re.I)
_NOT_CATEGORY_RE = re.compile(
    r"\bstate\b|\bcounty\b|\bzip\b|postal|\bcity\b|\byear\b|language|"
    r"\bmonth\b|\bday\b|\bcountry\b|province", re.I)

_YEAR_TOKEN_RE = re.compile(r"\b(20\d{2})\b")


def _norm(text: Optional[str]) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip().lower()


# -- what a control is -------------------------------------------------------

@dataclass
class FormControl:
    """One thing on the page that can hold a value."""
    element: Element
    kind: str                       # "text" | "select" | "radio" | "checkbox"
    group: Optional[str] = None     # radio group key, when derivable
    filled: bool = False
    required: bool = False

    @property
    def label(self) -> str:
        return (self.element.name or self.element.selector
                or f"ref {self.element.ref}")

    def key(self) -> str:
        """Identity that survives a re-snapshot (refs do not)."""
        if self.kind == "radio" and self.group:
            return f"radio::{self.group}"
        return f"{self.kind}::{self.element.selector or self.element.ref}"


def radio_group_key(element: Element) -> str:
    """Group radios the way the browser does: by their shared ``name=``.

    The DOM name is the only correct grouping. Falling back to "every radio on
    the page is one group" (which is what a selector-only guess amounts to)
    makes the agent fight itself on a page with two radio groups; falling back
    to "each radio is its own group" makes it click every option in turn.
    """
    attr = (getattr(element, "attr_name", None) or "").strip()
    if attr:
        return f"name:{attr}"
    match = re.search(r'\[name="([^"]+)"\]', element.selector or "")
    if match:
        return f"name:{match.group(1)}"
    return f"ref:{element.ref}"


def _control_kind(element: Element) -> Optional[str]:
    if element.role == "select":
        return "select"
    if element.role == "radio":
        return "radio"
    if element.role == "checkbox":
        return "checkbox"
    if element.role == "input":
        if (element.type or "text").lower() in TEXT_INPUT_TYPES:
            return "text"
    return None


def _select_is_unfilled(element: Element) -> bool:
    """A select still needs a value while it shows its placeholder."""
    current = (element.value or "").strip()
    if not current or is_placeholder_option(current):
        return True
    for option in element.options or []:
        if _norm(option) == _norm(current) and is_placeholder_option(option):
            return True
    return False


def _holds_wrong_context(element: Element, context: Optional[Dict[str, str]]) -> bool:
    """A text field pre-filled with something other than OUR answer.

    UnitedHealthcare's ZIP box arrives pre-filled from IP geolocation (a
    Chicago-area 60000 for a Brooklyn run). Treating any non-empty field as
    answered submitted the site's guess, and the roster that came back was
    for the wrong place entirely.
    """
    if not context:
        return False
    key, value = _context_match(" ".join([element.name or "", element.selector or "",
                                          element.type or ""]), context)
    if key not in ("zip", "city") or not value:
        return False
    return _norm(element.value) != _norm(value)


def form_frontier(snapshot: PageSnapshot,
                  context: Optional[Dict[str, str]] = None) -> List[FormControl]:
    """Controls that still need a value, in DOM (ref) order.

    A select is unfilled when its value is empty or its current option is a
    placeholder; a text input when its value is empty; a radio group when none
    of its members is checked. Disabled and invisible controls are not on the
    frontier at all -- in a cascade they are the *next* step, and they turn up
    on their own once the control before them is answered.
    """
    controls = list(snapshot.interactive(include_links=False))
    radios_by_group: Dict[str, List[Element]] = {}
    for element in controls:
        if element.role == "radio":
            radios_by_group.setdefault(radio_group_key(element), []).append(element)

    out: List[FormControl] = []
    seen_groups = set()
    for element in controls:
        kind = _control_kind(element)
        if kind is None:
            continue
        required = bool(_REQUIRED_RE.search(element.name or ""))

        if kind == "radio":
            key = radio_group_key(element)
            if key in seen_groups:
                continue
            seen_groups.add(key)
            members = radios_by_group.get(key) or [element]
            if any(member.checked for member in members):
                continue
            out.append(FormControl(element=members[0], kind="radio", group=key,
                                   filled=False, required=required))
        elif kind == "select":
            if not _select_is_unfilled(element):
                continue
            out.append(FormControl(element=element, kind="select", group=None,
                                   filled=False, required=required))
        elif kind == "text":
            if (element.value or "").strip() and not _holds_wrong_context(element, context):
                continue
            out.append(FormControl(element=element, kind="text", group=None,
                                   filled=False, required=required))
        elif kind == "checkbox":
            if element.checked or not _CONSENT_RE.search(element.name or ""):
                continue
            out.append(FormControl(element=element, kind="checkbox", group=None,
                                   filled=False, required=True))

    out.sort(key=lambda control: control.element.ref)
    return out


def has_cascade_hint(snapshot: PageSnapshot) -> bool:
    """True when the page is showing selects that are *waiting* to be populated.

    A dependent picker is rendered disabled (or with nothing but a placeholder)
    until the control above it is answered, so it never shows up on the
    frontier. Its presence is the tell that answering one control will reveal
    more, and that the page deserves the full form pass rather than a single
    heuristic click.
    """
    for element in snapshot.elements:
        if element.role != "select" or not element.visible:
            continue
        real = [o for o in (element.options or []) if not is_placeholder_option(o)]
        if element.disabled or not real:
            return True
    return False


# -- choosing a value --------------------------------------------------------

def _context_match(haystack: str, context: Dict[str, str]) -> Tuple[Optional[str],
                                                                   Optional[str]]:
    """Which context key, if any, this control is asking for."""
    context = context or {}
    for key, pattern in _CONTEXT_FIELDS:
        if not pattern.search(haystack or ""):
            continue
        value = context.get(key)
        if key == "year" and not value:
            value = context.get("plan_year")
        if key == "zip" and not value:
            value = context.get("zip5") or context.get("zipcode")
        if value:
            return key, str(value)
    return None, None


def _match_option(options: Sequence[str], value: str) -> Optional[str]:
    """Match a context value against option labels, both ways round.

    Counties are the reason this is not a plain equality test: the context may
    hold a FIPS code (``36061``) while the site shows ``36061 - New York``, or
    hold ``New York`` while the site shows ``New York County``.
    """
    low = _norm(value)
    if not low:
        return None
    for option in options:
        if _norm(option) == low:
            return option
    for option in options:
        if low in _norm(option):
            return option
    for option in options:
        norm = _norm(option)
        if len(norm) >= 3 and norm in low:
            return option
    return None


def _match_place(options: Sequence[str], key: str,
                 context: Dict[str, str]) -> Optional[str]:
    """Pick the option naming this ZIP's state or county -- exactly.

    Substring matching is wrong for places: state code ``NY`` is inside
    "Albany", and county "York" is inside "New York County". So a state
    matches by full name or by code as a whole word, and a county by its
    normalised name (``"St. Louis County"`` == ``"Saint Louis"``).
    """
    from ..geo import STATE_CODE_TO_NAME, norm_county
    if key == "state":
        code = (context.get("state") or context.get("state_code") or "").strip().upper()
        name = (context.get("state_name") or STATE_CODE_TO_NAME.get(code) or "").strip()
        for option in options:
            if name and _norm(option) == _norm(name):
                return option
        for option in options:
            if code and re.fullmatch(rf"\s*{re.escape(code)}\b.*|.*\b{re.escape(code)}\s*",
                                     option, re.I) and len(option.strip()) <= 40:
                if not name or _norm(name) in _norm(option) or len(option.strip()) <= 6:
                    return option
        for option in options:
            if name and _norm(name) in _norm(option):
                return option
        return None
    wanted = [context.get("county"), context.get("county_name")]
    wanted += list((context.get("county_names_all") or "").split("|"))
    targets = {norm_county(w) for w in wanted if w} | {
        norm_county(w, keep_city=False) for w in wanted if w}
    targets.discard("")
    for option in options:
        label = re.sub(r"^\s*\d{5}\s*[-:]\s*", "", option)   # "36061 - New York"
        if norm_county(label) in targets or norm_county(label, keep_city=False) in targets:
            return option
    codes = {w.strip() for w in wanted if w and w.strip().isdigit()}
    if context.get("county_fips"):
        codes.add(str(context["county_fips"]).strip())
    for code in codes:
        for option in options:
            if re.search(rf"(?<!\d){re.escape(code)}(?!\d)", option):
                return option
    return None


def _group_members(snapshot: PageSnapshot, control: FormControl) -> List[Element]:
    key = control.group or radio_group_key(control.element)
    members = [el for el in snapshot.interactive(include_links=False)
               if el.role == "radio" and radio_group_key(el) == key]
    return members or [control.element]


def _radio_value(element: Element) -> str:
    return (element.value or "").strip() or (element.name or "").strip()


def _match_radio(members: Sequence[Element], value: str) -> Optional[Element]:
    low = _norm(value)
    if not low:
        return None
    for member in members:
        if _norm(member.value) == low or _norm(member.name) == low:
            return member
    for member in members:
        if low in _norm(f"{member.name} {member.value or ''}"):
            return member
    return None


def _newest_year(members: Sequence[Element]) -> Optional[Element]:
    dated = []
    for member in members:
        match = _YEAR_TOKEN_RE.search(f"{member.name} {member.value or ''}")
        if match:
            dated.append((match.group(1), member))
    if len(dated) < len(members) or not dated:
        return None
    return max(dated, key=lambda pair: pair[0])[1]


def choose_value(control: FormControl, context: Dict[str, str],
                 snapshot: PageSnapshot) -> Tuple[Optional[str], str]:
    """Pick a value for one control. Returns ``(value, why)``.

    Priority:

    1. a context match on the control's own label / name / placeholder;
    2. for a select, the first NON-placeholder option -- that is how you make
       progress through a "Select your plan" picker with no context hint;
    3. for a radio group, an option matching the context, else the
       newest-looking year, else the first;
    4. a text input with no context match -> ``None``. We skip it rather than
       invent a member id, a date of birth or a name.
    """
    element = control.element
    haystack = " ".join([element.name or "", element.selector or "",
                         element.type or ""])
    key, value = _context_match(haystack, context)

    if control.kind == "select":
        options = [o for o in (element.options or []) if not is_placeholder_option(o)]
        if not options:
            return None, "no real options on this select yet"
        if key in ("state", "county") and value:
            matched = _match_place(options, key, context)
            if matched:
                return matched, f"context {key}={matched!r}"
            # A state/county picker with no option for this ZIP's place is a
            # dead end, not a reason to pick Alabama: say so and let the
            # caller skip it rather than silently search the wrong state.
            return None, (f"no option matches this ZIP's {key} "
                          f"({context.get(key + '_name') or value!r})")
        if value:
            matched = _match_option(options, value)
            if matched:
                return matched, f"context {key}={value!r}"
        return options[0], "first non-placeholder option"

    if control.kind == "radio":
        members = _group_members(snapshot, control)
        if value:
            matched = _match_radio(members, value)
            if matched:
                return _radio_value(matched), f"context {key}={value!r}"
        # A plan-year group labels its members "2025"/"2026" and its <legend>
        # never reaches the accessible name, so the label test above misses it.
        year = (context or {}).get("year") or (context or {}).get("plan_year")
        if year:
            matched = _match_radio(members, str(year))
            if matched:
                return _radio_value(matched), f"plan year {year} from context"
        newest = _newest_year(members)
        if newest is not None:
            return _radio_value(newest), "newest plan year offered"
        return _radio_value(members[0]), "first option of a group that must be answered"

    if control.kind == "checkbox":
        return "on", "required acknowledgement"

    # text
    if value:
        return value, f"context {key}={value!r}"
    return None, "no context value matches this field"


# -- driving the form --------------------------------------------------------

def _action_for(control: FormControl, value: str,
                why: str, snapshot: PageSnapshot) -> Optional[Action]:
    element = control.element
    if control.kind == "select":
        return Action(kind="select", ref=element.ref, selector=element.selector,
                      value=value,
                      reason=describe_target(element.role, element.name,
                                             f"choose {value!r} -- {why}"))
    if control.kind == "text":
        return Action(kind="fill", ref=element.ref, selector=element.selector,
                      value=value,
                      reason=describe_target(element.role, element.name, why))
    if control.kind == "radio":
        member = _match_radio(_group_members(snapshot, control), value) or element
        return Action(kind="check", ref=member.ref, selector=member.selector,
                      value=_radio_value(member) or None,
                      reason=describe_target(member.role, member.name, why))
    if control.kind == "checkbox":
        return Action(kind="check", ref=element.ref, selector=element.selector,
                      reason=describe_target(element.role, element.name, why))
    return None


def fill_form(session: Any, snapshot: PageSnapshot, context: Dict[str, str],
              max_controls: int = 12,
              on_step: Optional[Callable[[Action, PageSnapshot], None]] = None
              ) -> Tuple[PageSnapshot, List[Action], List[str]]:
    """Complete the whole form, then return. Does NOT submit.

    The loop recomputes `form_frontier` on the CURRENT snapshot every single
    iteration and always takes the first unfilled control. That is the whole
    trick behind cascading pickers: selecting a state fires the site's JS,
    repopulates the county select, and the county only *then* appears as
    something that needs a value.

    Stops when the frontier is empty, when `max_controls` is hit, or when one
    control refuses a value twice in a row (a select that will not accept what
    we offer would otherwise spin until the budget runs out).

    Returns ``(snapshot, actions_taken, notes)``.
    """
    actions: List[Action] = []
    notes: List[str] = []
    skipped: set = set()
    failures: Dict[str, int] = {}

    for _ in range(max(1, int(max_controls))):
        frontier = [c for c in form_frontier(snapshot, context) if c.key() not in skipped]
        if not frontier:
            break
        control = frontier[0]
        key = control.key()
        value, why = choose_value(control, context, snapshot)
        if value is None:
            skipped.add(key)
            notes.append(f"skipped {control.label!r}: {why}")
            continue

        action = _action_for(control, value, why, snapshot)
        if action is None:
            skipped.add(key)
            notes.append(f"skipped {control.label!r}: no action for a "
                         f"{control.kind} control")
            continue

        try:
            snapshot = session.act(action, snapshot)
        except Exception as exc:  # noqa: BLE001
            skipped.add(key)
            notes.append(f"could not set {control.label!r}: "
                         f"{type(exc).__name__}: {exc}")
            continue

        actions.append(action)
        notes.append(f"set {control.label!r} = {value!r} ({why})")
        if on_step is not None:
            try:
                on_step(action, snapshot)
            except Exception:  # noqa: BLE001
                pass

        # Did it take? A control still on the frontier after we answered it is
        # a control that rejected the value.
        if any(c.key() == key for c in form_frontier(snapshot, context)):
            failures[key] = failures.get(key, 0) + 1
            if failures[key] >= 2:
                notes.append(f"{control.label!r} refused a value twice; "
                             f"stopping form completion")
                break
        else:
            failures.pop(key, None)

    return snapshot, actions, notes


# -- what to press afterwards ------------------------------------------------

def submit_candidates(snapshot: PageSnapshot, goal: str) -> List[Element]:
    """Buttons most likely to submit this form, best first."""
    goal_re = _GOAL_WORD_RE.get(goal or "")
    scored: List[Tuple[float, Element]] = []
    for element in snapshot.interactive(include_links=False):
        if element.role != "button":
            continue
        name = element.name or ""
        if not name.strip():
            continue
        if _SUBMIT_NEGATIVE_RE.search(name):
            continue
        score = 0.0
        if _SUBMIT_WORD_RE.search(name):
            score += 2.0
        if goal_re is not None and goal_re.search(name):
            score += 3.0
        if (element.type or "").lower() == "submit":
            score += 1.0
        if score <= 0.0:
            continue
        scored.append((score, element))
    scored.sort(key=lambda pair: (-pair[0], pair[1].ref))
    return [element for _, element in scored]


def option_sweep_candidates(snapshot: PageSnapshot) -> List[Tuple[Element, List[str]]]:
    """Selects whose options look like product CATEGORIES worth enumerating.

    Aetna/UHC-style pickers hide a *different* document set behind each plan
    type, so "take the first option" silently returns a fraction of the payer's
    formularies. Geography and plan-year selects are excluded: sweeping every
    county is thousands of runs for the same PDFs.
    """
    scored: List[Tuple[float, Element, List[str]]] = []
    for element in snapshot.interactive(include_links=False):
        if element.role != "select":
            continue
        options = [o for o in (element.options or []) if not is_placeholder_option(o)]
        if len(options) < 2:
            continue
        haystack = f"{element.name or ''} {element.selector or ''}"
        if _NOT_CATEGORY_RE.search(haystack):
            continue
        if all(re.fullmatch(r"\s*20\d{2}\s*", o) for o in options):
            continue                      # a plan-year select, not a category
        score = 2.0 if _CATEGORY_RE.search(haystack) else 0.5
        scored.append((score, element, options))
    scored.sort(key=lambda triple: (-triple[0], triple[1].ref))
    return [(element, options) for _, element, options in scored]


def find_matching_select(snapshot: PageSnapshot,
                         element: Element) -> Optional[Element]:
    """Re-find a select on a freshly loaded page (refs do not survive a goto)."""
    for candidate in snapshot.interactive(include_links=False):
        if candidate.role == "select" and candidate.selector == element.selector:
            return candidate
    for candidate in snapshot.interactive(include_links=False):
        if candidate.role == "select" and _norm(candidate.name) == _norm(element.name):
            return candidate
    return None
