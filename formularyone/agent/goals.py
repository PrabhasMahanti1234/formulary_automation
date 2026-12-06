"""What the navigator is *trying to reach*, and how it knows it got there.

A browser agent without a goal test wanders. These are the destinations that
matter for formulary work:

    plan_roster        the list of plans offered in a ZIP (contract ids)
    drug_guide_docs    the actual drug-guide / formulary documents
    plan_documents     the drug list belonging to ONE plan, reached by opening
                       that plan's own detail page (the drill-down step that
                       turns a roster into plan-level rows)

Everything here is pure functions over a `PageSnapshot`, so the stop condition
is testable without a browser and identical whether the step that produced the
page came from an LLM or from the heuristic fallback.

The scoring in `classify_document` encodes the one distinction payer sites are
worst at signalling: a "Comprehensive" drug guide is the covered-drug list we
want, while the "Prior Authorization" and "Step Therapy" PDFs sitting next to
it in the same table are criteria documents that look formulary-ish, parse
into a handful of rows, and quietly poison a run if mistaken for the real list.
"""
from __future__ import annotations

import re
from typing import List, Optional, Sequence, Tuple

from pydantic import BaseModel, Field

from .browser_session import CapturedDoc
from .page_state import Element, PageSnapshot, contract_tokens

GOALS = ("plan_roster", "drug_guide_docs", "plan_documents")

DOC_KINDS = ("comprehensive", "prior_auth", "step_therapy", "other")

# -- document classification -------------------------------------------------

_STEP_THERAPY_RE = re.compile(r"step[\s_\-]*therapy|(?:^|[\s_\-/])st(?:[\s_\-]|\.pdf|$)", re.I)
_PRIOR_AUTH_RE = re.compile(
    r"prior[\s_\-]*auth\w*|pre[\s_\-]*auth\w*|(?:^|[\s_\-/])pa(?:[\s_\-]|\.pdf|$)", re.I)

# Positive signals: the token, and what finding it is worth.
_POSITIVE = (
    (re.compile(r"comprehensive", re.I), 0.40),
    (re.compile(r"formular(?:y|ies)", re.I), 0.35),
    (re.compile(r"drug[\s_\-]*list|druglist", re.I), 0.35),
    (re.compile(r"drug[\s_\-]*guide", re.I), 0.30),
    (re.compile(r"covered[\s_\-]*drugs?", re.I), 0.30),
    (re.compile(r"preferred[\s_\-]*drug[\s_\-]*list|\bpdl\b", re.I), 0.30),
    (re.compile(r"medication[\s_\-]*(?:list|guide)", re.I), 0.25),
    (re.compile(r"\bpart[\s_\-]*d\b", re.I), 0.10),
)

# Negative signals: documents that live next to formularies and are not one.
_NEGATIVE = (
    (re.compile(r"provider[\s_\-]*(?:directory|search|manual)", re.I), 0.95),
    (re.compile(r"pharmacy[\s_\-]*directory", re.I), 0.85),
    (re.compile(r"summary[\s_\-]*of[\s_\-]*benefits|\bsbc\b|\bsob\b", re.I), 0.85),
    (re.compile(r"evidence[\s_\-]*of[\s_\-]*coverage|\beoc\b", re.I), 0.85),
    (re.compile(r"annual[\s_\-]*notice[\s_\-]*of[\s_\-]*change|\banoc\b", re.I), 0.85),
    (re.compile(r"star[\s_\-]*ratings?|enrollment[\s_\-]*form|appeal|grievance", re.I), 0.60),
    (re.compile(r"privacy[\s_\-]*notice|non[\s_\-]*discrimination", re.I), 0.60),
)

_KIND_FLOOR = {"comprehensive": 0.25, "prior_auth": 0.05, "step_therapy": 0.05, "other": 0.0}
_KIND_CEILING = {"comprehensive": 1.0, "prior_auth": 0.35, "step_therapy": 0.35, "other": 1.0}

# `contract_tokens()` is word-boundary anchored, which is right for prose but
# misses JS-rendered cards where innerText runs together ("...H5970-031Acme
# Direct Choice..."). Same shape, boundaries relaxed to separators-or-nothing.
_CONTRACT_IN_TEXT_RE = re.compile(
    r"(?<![A-Za-z0-9])([HRS]\d{4})\s*[-–]?\s*(\d{3})(?!\d)")

_GROUP_RE = re.compile(
    r"\b(?:GRP|GROUP|PLAN)\.?\s*#?\s*\d{1,4}\b|\b[HRS]\d{4}\s*[-–]?\s*\d{3}\b", re.I)
_GROUP_IN_URL_RE = re.compile(r"\b(?:grp|group)[\s_\-]*(\d{1,4})\b", re.I)
_PREMIUM_RE = re.compile(r"\$\s?\d[\d,]*(?:\.\d{2})?")
_PLAN_TYPE_RE = re.compile(
    r"(Medicare\s+Advantage(?:\s+Prescription\s+Drug)?(?:\s+Plan)?|"
    r"Prescription\s+Drug\s+Plan|Dual[\s\-]?Eligible[\w\s]*|"
    r"HMO[\-\s]?POS|PPO|HMO|PDP|SNP|EPO|POS)\b", re.I)
_PLACEHOLDER_OPTION_RE = re.compile(
    r"^\s*[-–—\s]*(?:(?:please\s+)?(?:select|choose|pick)\b[\w\s]*)?[-–—\s.]*$", re.I)


class DiscoveredPlan(BaseModel):
    contract_plan: Optional[str] = None
    name: Optional[str] = None
    plan_type: Optional[str] = None
    premium: Optional[str] = None
    detail_url: Optional[str] = None
    # True when the site never listed this plan and its detail URL was
    # *inferred* from the pattern of plans it did list. Documents found on an
    # inferred page are kept only if that page actually names the plan.
    inferred: bool = False


class DiscoveredDoc(BaseModel):
    url: str
    label: Optional[str] = None
    group: Optional[str] = None
    kind: str = "other"
    score: float = 0.0
    # Set only when the document was found by drilling into one plan's own
    # detail page (`plan_documents`), so a downstream row can say *which* plan
    # this drug list belongs to. Both stay None for site-wide document sweeps.
    contract_plan: Optional[str] = None
    plan_name: Optional[str] = None
    # Other plans (by name or id) the same document was found for -- many
    # plans share one formulary PDF, and each of them must keep it.
    also_plans: List[str] = Field(default_factory=list)


class GoalStatus(BaseModel):
    goal: str
    satisfied: bool = False
    plans: List[DiscoveredPlan] = Field(default_factory=list)
    docs: List[DiscoveredDoc] = Field(default_factory=list)
    note: str = ""


# The minimum classify_document() score a document must reach before it can be
# treated as a drug list. Calibrated against real pages: a genuine
# "Comprehensive Formulary (PDF)" link scores ~0.7-1.0, while incidental
# pharmacy-page documents (claim forms, PA metrics reports) score 0.05-0.10.
MIN_FORMULARY_SCORE = 0.35


def classify_document(url: str, label: Optional[str] = None) -> Tuple[str, float]:
    """Return ``(kind, score)`` -- how likely this URL is THE covered-drug list.

    The label is weighted the same as the URL because payers are inconsistent
    about which one carries the meaning: Humana's filename is an opaque asset
    id (``GRP002PDG2680026Cpdf``) while the anchor text says "Comprehensive -
    English"; other payers do the reverse.
    """
    hay = f"{url or ''} {label or ''}"

    if _STEP_THERAPY_RE.search(hay):
        kind = "step_therapy"
    elif _PRIOR_AUTH_RE.search(hay):
        kind = "prior_auth"
    elif any(rx.search(hay) for rx, _ in _POSITIVE[:6]):
        kind = "comprehensive"
    else:
        kind = "other"

    score = _KIND_FLOOR[kind]
    for rx, weight in _POSITIVE:
        if rx.search(hay):
            score += weight
    if re.search(r"\.pdf(?:$|[?#])", (url or "").lower()):
        score += 0.05

    penalty = 0.0
    for rx, weight in _NEGATIVE:
        if rx.search(hay):
            penalty = max(penalty, weight)
    if penalty:
        # A provider directory is not "a slightly worse formulary" -- it is the
        # wrong document, so the penalty collapses the score rather than
        # nudging it.
        score = max(0.0, min(score - penalty, 0.05))

    score = min(score, _KIND_CEILING[kind])
    return kind, round(max(0.0, min(1.0, score)), 3)


# -- plan extraction ---------------------------------------------------------

def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip(" \t\n\r•|,;-–—")


def _detail_url_for(token: str, elements: Sequence[Element]) -> Optional[str]:
    """Find the 'View plan details' link that belongs to this contract id."""
    squashed = re.sub(r"[^a-z0-9]", "", token.lower())
    for el in elements:
        if not el.href:
            continue
        if squashed in re.sub(r"[^a-z0-9]", "", el.href.lower()):
            return el.href
    return None


def extract_plans(snapshot: PageSnapshot) -> List[DiscoveredPlan]:
    """Plan cards, read out of the rendered text plus the links beside them.

    JS-rendered plan cards flatten into one run-on string in `innerText`, so we
    anchor on the contract id (the only reliably-shaped token on the page) and
    read the surrounding slice for the marketing name, plan type and premium.
    """
    text = snapshot.text or ""
    matches = list(_CONTRACT_IN_TEXT_RE.finditer(text))
    out: List[DiscoveredPlan] = []
    seen = set()

    for i, match in enumerate(matches):
        token = f"{match.group(1).upper()}-{match.group(2)}"
        if token in seen:
            continue
        seen.add(token)

        before = text[max(0, match.start() - 120):match.start()]
        after_end = matches[i + 1].start() if i + 1 < len(matches) else min(
            len(text), match.end() + 220)
        after = text[match.end():after_end]

        plan_type = None
        type_hits = list(_PLAN_TYPE_RE.finditer(before))
        if type_hits:
            plan_type = _clean(type_hits[-1].group(0))

        premium = None
        prem = _PREMIUM_RE.search(after) or _PREMIUM_RE.search(before)
        if prem:
            premium = _clean(prem.group(0)).replace(" ", "")

        name_chunk = re.split(
            r"monthly premium|premium|view plan details|see plan|\$", after,
            maxsplit=1, flags=re.I)[0]
        name = _clean(name_chunk) or None
        if name and len(name) > 120:
            name = name[:120].rstrip()

        out.append(DiscoveredPlan(
            contract_plan=token,
            name=name,
            plan_type=plan_type,
            premium=premium,
            detail_url=_detail_url_for(token, snapshot.elements),
        ))

    # Some rosters carry the contract id only in the detail link, not the text.
    for el in snapshot.elements:
        if not el.href:
            continue
        for token in contract_tokens(el.href.replace("/", " ")):
            if token in seen:
                continue
            seen.add(token)
            out.append(DiscoveredPlan(
                contract_plan=token, name=_clean(el.name) or None,
                plan_type=None, premium=None, detail_url=el.href))
    return out


# -- document extraction -----------------------------------------------------

def _group_from_url(url: str) -> Optional[str]:
    match = _GROUP_IN_URL_RE.search(url or "")
    if match:
        return f"GRP {match.group(1)}"
    tokens = contract_tokens((url or "").replace("/", " ").replace("-", " "))
    return tokens[0] if tokens else None


class _GroupScanner:
    """Walks the page text once, handing each document its row/section label.

    Table rows flatten to ``...GRP 02Comprehensive - EnglishPrior Auth...`` in
    `innerText`, so "nearest preceding label" is a position problem, not a DOM
    problem: consume the text left to right in document order and remember the
    last group-shaped token seen before each anchor.
    """

    def __init__(self, text: str):
        self.text = text or ""
        self.cursor = 0
        self.marks = [(m.start(), _clean(m.group(0)).upper())
                      for m in _GROUP_RE.finditer(self.text)]

    def group_for(self, label: Optional[str]) -> Optional[str]:
        if not label:
            return None
        pos = self.text.find(label, self.cursor)
        if pos < 0:
            pos = self.text.find(label)
            if pos < 0:
                return None
        else:
            self.cursor = pos + len(label)
        current = None
        for start, value in self.marks:
            if start <= pos:
                current = value
            else:
                break
        return re.sub(r"\s+", " ", current) if current else None


def extract_docs(snapshot: PageSnapshot,
                 captured: Sequence[CapturedDoc] = ()) -> List[DiscoveredDoc]:
    """Every document reachable from this page, ranked best-first.

    Two sources: the anchors we can see, and anything document-shaped that flew
    past on the wire (payers that hand a PDF to a JS viewer never expose an
    <a href> for it at all).
    """
    scanner = _GroupScanner(snapshot.text or "")
    out: List[DiscoveredDoc] = []
    seen = set()

    for el in snapshot.document_links():
        url = el.href or ""
        if not url or url in seen:
            continue
        seen.add(url)
        label = _clean(el.name) or None
        kind, score = classify_document(url, label)
        out.append(DiscoveredDoc(
            url=url, label=label,
            group=scanner.group_for(label) or _group_from_url(url),
            kind=kind, score=score))

    for doc in captured or ():
        url = getattr(doc, "url", "") or ""
        if not url or url in seen:
            continue
        if hasattr(doc, "looks_like_document") and not doc.looks_like_document():
            continue
        if getattr(doc, "status", 200) >= 400:
            continue
        seen.add(url)
        kind, score = classify_document(url, None)
        out.append(DiscoveredDoc(url=url, label=None, group=_group_from_url(url),
                                 kind=kind, score=score))

    out.sort(key=lambda d: (-d.score, d.url))
    return out


# -- goal evaluation ---------------------------------------------------------

def evaluate(goal: str, snapshot: PageSnapshot,
             captured: Sequence[CapturedDoc] = ()) -> GoalStatus:
    """Are we there yet?"""
    goal = (goal or "").strip()
    if goal == "plan_roster":
        plans = extract_plans(snapshot)
        with_id = [p for p in plans if p.contract_plan]
        satisfied = len(with_id) >= 1
        note = (f"{len(with_id)} plan(s) with a contract id" if satisfied
                else "no contract-shaped plan ids on this page yet")
        return GoalStatus(goal=goal, satisfied=satisfied, plans=plans, note=note)

    if goal == "drug_guide_docs":
        docs = extract_docs(snapshot, captured)
        # "Any two PDFs on a pharmacy page" is not evidence of a drug list.
        # Aetna's pharmacy page offers a prior-authorization metrics report and
        # two claim forms (scores 0.10, 0.05, 0.05); accepting those ended the
        # search on the wrong documents and reported them as formularies.
        # A document has to clear the bar on its own merits to count.
        credible = [d for d in docs if d.score >= MIN_FORMULARY_SCORE]
        comprehensive = [d for d in credible if d.kind == "comprehensive"]
        satisfied = bool(comprehensive) or len(credible) >= 2
        if docs and not credible:
            best = max(d.score for d in docs)
            note = (f"{len(docs)} document(s) found but none look like a drug "
                    f"list (best score {best:.2f} < {MIN_FORMULARY_SCORE})")
        elif docs:
            note = (f"{len(docs)} document(s), {len(credible)} credible, "
                    f"{len(comprehensive)} comprehensive")
        else:
            note = "no documents on this page yet"
        return GoalStatus(goal=goal, satisfied=satisfied, docs=docs, note=note)

    if goal == "plan_documents":
        # The drill-down goal: we are already standing on ONE plan's page, so
        # a single credible drug list is the whole prize. There is no
        # "two weak documents count as one strong one" rule here -- a plan
        # detail page is exactly where a claim form or an enrollment PDF sits
        # next to the formulary, and pairing two of those is not a drug list.
        docs = extract_docs(snapshot, captured)
        credible = [d for d in docs if d.score >= MIN_FORMULARY_SCORE]
        satisfied = bool(credible)
        if satisfied:
            best = credible[0]
            note = (f"{len(credible)} of {len(docs)} document(s) look like a drug "
                    f"list; best {best.label or best.url} ({best.score:.2f})")
        elif docs:
            note = (f"{len(docs)} document(s) on this plan page but none look like "
                    f"a drug list (best score {max(d.score for d in docs):.2f} < "
                    f"{MIN_FORMULARY_SCORE})")
        else:
            note = "no documents on this plan page yet"
        return GoalStatus(goal=goal, satisfied=satisfied, docs=docs, note=note)

    return GoalStatus(goal=goal, satisfied=False,
                      note=f"unknown goal {goal!r}; known goals: {', '.join(GOALS)}")


def is_placeholder_option(option: str) -> bool:
    """`- Select -`, `Choose one`, `--`, '' ... never a real answer."""
    return not option or bool(_PLACEHOLDER_OPTION_RE.match(option))
