"""Turn a raw payer-name string into a best-guess, ideally verified, domain.

This module is pure logic: ``candidate_domains`` is fully offline (string
cleaning + heuristics, no I/O of any kind), and ``resolve_domain`` takes
``verify``/``search`` as dependency-injected callables so the module itself
never performs real network I/O. The real integration wires ``verify`` to
something backed by ``formularyone.http.Fetcher`` and ``search`` to a
DuckDuckGo-style search backend -- neither of those live here, which is what
keeps this module 100% unit-testable with plain fakes.

Design summary
--------------
``candidate_domains`` cleans the payer name (stripping corporate suffixes,
plan-type qualifiers, and parenthetical asides), then produces a ranked list
of plausible bare hostnames:

  1. The fully-cleaned name concatenated with ``.com`` (top guess -- plain
     concatenation of the cleaned name is usually the most reliable guess).
  2. A "brand + qualifier" variant when a stripped qualifier looks like a
     real product distinguisher (e.g. "Better Health") rather than a generic
     corporate/plan-type word (e.g. "Dental", "Plan").
  3. State-qualified and state-unqualified variants, when the name carries a
     "X of <State>" or "X (<STATE>)" pattern.
  4. The initialism of the cleaned name's words (e.g. "bcbs", "cdphp"), since
     many health plans are commonly known by their acronym domain -- but only
     as one candidate among several, never the top guess.
  5. The parent_org's cleaned name, if supplied and different from the plan
     name, as a lower-ranked fallback (many payer entries are DBAs of a
     parent brand that actually owns the live domain).

Every candidate is a bare hostname: lowercase, no scheme, no path, no
trailing slash, deduplicated while preserving first-seen order (i.e. rank).
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Callable, List, Optional

# ---------------------------------------------------------------------------
# Cleaning vocabulary
# ---------------------------------------------------------------------------

# Corporate-form suffixes: purely legal/organizational, never part of a brand.
_CORPORATE_SUFFIXES = {
    "inc", "incorporated", "llc", "llp", "ltd", "limited", "corp",
    "corporation", "co", "company", "the",
}

# Plan-type / product-line qualifiers: describe *what kind* of plan this is,
# not the brand itself, so they get stripped before the main guess -- but a
# candidate that preserves them is still generated for cases where the
# qualifier is actually load-bearing brand text (handled separately from
# this generic-qualifier set; see _BRAND_QUALIFIER_ALLOW below for the
# opposite case).
_PLAN_TYPE_QUALIFIERS = {
    "dental", "vision", "hearing", "medicare", "supplement", "supplemental",
    "medicaid", "hmo", "ppo", "pdp", "epo", "pos", "advantage", "plan",
    "plans", "health plan", "health plans", "chip", "aso",
    "administrative services only", "rx", "pharmacy",
}

# Multi-word plan-type qualifiers, matched as phrases (checked before
# single-word tokenization so "Health Plan" as a trailing phrase is removed
# as a unit rather than leaving a dangling "Health").
_PLAN_TYPE_PHRASES = [
    "administrative services only",
    "health plans",
    "health plan",
    "medicare supplement",
    "medicare supplemental",
]

# Generic stop words dropped when forming an initialism (acronym), so e.g.
# "Blue Cross Blue Shield of Alabama" -> "bcbsa" rather than "bcbsoa".
_ACRONYM_STOPWORDS = {"of", "the", "and", "&"}

# Qualifier phrases that -- despite looking like a trailing qualifier --
# are actually real brand distinguishers for well-known plan families, so a
# candidate that preserves them is generated even though the generic-strip
# pass would otherwise remove trailing descriptive words.
_BRAND_QUALIFIER_HINTS = {
    "better health", "health choices", "senior supplemental",
    "signature administrators", "community health plan",
}

_STATE_ABBREVIATIONS = {
    "al", "ak", "az", "ar", "ca", "co", "ct", "de", "fl", "ga", "hi", "id",
    "il", "in", "ia", "ks", "ky", "la", "me", "md", "ma", "mi", "mn", "ms",
    "mo", "mt", "ne", "nv", "nh", "nj", "nm", "ny", "nc", "nd", "oh", "ok",
    "or", "pa", "ri", "sc", "sd", "tn", "tx", "ut", "vt", "va", "wa", "wv",
    "wi", "wy", "dc",
}

_STATE_NAMES = {
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado",
    "connecticut", "delaware", "florida", "georgia", "hawaii", "idaho",
    "illinois", "indiana", "iowa", "kansas", "kentucky", "louisiana",
    "maine", "maryland", "massachusetts", "michigan", "minnesota",
    "mississippi", "missouri", "montana", "nebraska", "nevada",
    "new hampshire", "new jersey", "new mexico", "new york",
    "north carolina", "north dakota", "ohio", "oklahoma", "oregon",
    "pennsylvania", "rhode island", "south carolina", "south dakota",
    "tennessee", "texas", "utah", "vermont", "virginia", "washington",
    "west virginia", "wisconsin", "wyoming",
}

_PAREN_RE = re.compile(r"\(([^)]*)\)")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9\s]")
_WS_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class DomainResolution:
    domain: Optional[str]        # bare hostname, no scheme, e.g. "aetna.com" -- or None if nothing plausible found
    method: Optional[str]        # "guess_verified" | "guess_unverified" | "search" | None
    confidence: float            # 0.0-1.0
    candidates_tried: List[str] = field(default_factory=list)  # every bare hostname considered, in the order tried


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _normalize_unicode(text: str) -> str:
    """Fold accented/unicode characters down to plain ASCII where possible."""
    try:
        decomposed = unicodedata.normalize("NFKD", text)
        ascii_text = decomposed.encode("ascii", "ignore").decode("ascii")
        return ascii_text if ascii_text.strip() else text
    except Exception:
        return text


def _extract_parenthetical_state(name: str) -> Optional[str]:
    """Return a state abbreviation/name found inside parens, if any."""
    for match in _PAREN_RE.finditer(name):
        inner = match.group(1).strip().lower()
        if inner in _STATE_ABBREVIATIONS or inner in _STATE_NAMES:
            return inner
    return None


def _strip_parentheticals(name: str) -> str:
    return _PAREN_RE.sub(" ", name)


def _strip_of_state_suffix(name: str) -> (str, Optional[str]):
    """Handle 'X of <State>' patterns, returning (name_without_suffix, state)."""
    lowered = name.lower()
    for state in sorted(_STATE_NAMES, key=len, reverse=True):
        suffix = f" of {state}"
        idx = lowered.rfind(suffix)
        if idx != -1 and idx + len(suffix) >= len(lowered) - 1:
            # trailing (allow a trailing period/space after it)
            trailing = lowered[idx + len(suffix):].strip()
            if trailing == "" or trailing in (".",):
                return name[:idx].strip(), state
    return name, None


def _tokenize(name: str) -> List[str]:
    """Lowercase, strip accents/punctuation, split into word tokens."""
    if not name:
        return []
    text = _normalize_unicode(name).lower()
    text = _NON_ALNUM_RE.sub(" ", text)
    text = _WS_RE.sub(" ", text).strip()
    if not text:
        return []
    return text.split(" ")


def _strip_plan_type_phrases(text: str) -> str:
    lowered = text.lower()
    for phrase in _PLAN_TYPE_PHRASES:
        lowered = re.sub(r"\b" + re.escape(phrase) + r"\b", " ", lowered)
    return lowered


def _has_brand_qualifier_hint(name: str) -> Optional[str]:
    lowered = _strip_parentheticals(name).lower()
    lowered = _NON_ALNUM_RE.sub(" ", lowered)
    lowered = _WS_RE.sub(" ", lowered).strip()
    for hint in _BRAND_QUALIFIER_HINTS:
        if hint in lowered:
            return hint
    return None


def _clean_tokens(name: str, *, drop_plan_qualifiers: bool) -> List[str]:
    """Core cleaning pipeline: strip parens, corporate suffixes, and
    (optionally) plan-type qualifiers, returning the remaining tokens."""
    text = _strip_parentheticals(name)
    if drop_plan_qualifiers:
        text = _strip_plan_type_phrases(text)
    tokens = _tokenize(text)
    out: List[str] = []
    for tok in tokens:
        if tok in _CORPORATE_SUFFIXES:
            continue
        if drop_plan_qualifiers and tok in _PLAN_TYPE_QUALIFIERS:
            continue
        out.append(tok)
    return out


def _acronym(tokens: List[str]) -> str:
    letters = [t[0] for t in tokens if t and t not in _ACRONYM_STOPWORDS]
    return "".join(letters)


def _hostname(tokens: List[str]) -> str:
    return "".join(tokens)


def _dedupe_preserve_order(items: List[str]) -> List[str]:
    seen = set()
    out = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def candidate_domains(name: str, parent_org: Optional[str] = None) -> List[str]:
    """Pure, offline. Clean the name and produce a ranked list of plausible
    bare hostnames (no scheme, no path), most-likely-first, deduplicated."""
    try:
        if not name or not isinstance(name, str):
            return []
        raw = name.strip()
        if not raw:
            return []

        state = _extract_parenthetical_state(raw)
        name_without_state_suffix, of_state = _strip_of_state_suffix(raw)
        if of_state and not state:
            state = of_state
            raw_for_main = name_without_state_suffix
        else:
            raw_for_main = raw

        brand_qualifier_hint = _has_brand_qualifier_hint(raw)

        candidates: List[str] = []

        # 1. Fully-cleaned main guess (strip corporate suffixes + plan-type
        #    qualifiers + parentheticals).
        main_tokens = _clean_tokens(raw_for_main, drop_plan_qualifiers=True)
        if main_tokens:
            candidates.append(_hostname(main_tokens) + ".com")

        # 2. Brand + qualifier variant, when a stripped qualifier looks like
        #    a genuine product distinguisher (e.g. "Better Health") rather
        #    than a purely generic word (e.g. "Dental").
        if brand_qualifier_hint:
            preserved_tokens = _clean_tokens(raw_for_main, drop_plan_qualifiers=False)
            if preserved_tokens:
                candidates.append(_hostname(preserved_tokens) + ".com")

        # 3. State-qualified / state-unqualified variants.
        if state:
            base_tokens = main_tokens if main_tokens else _clean_tokens(
                raw_for_main, drop_plan_qualifiers=True
            )
            if base_tokens:
                candidates.append(_hostname(base_tokens) + state + ".com")
        # (the plain unqualified variant is already candidate #1 above)

        # 4. Initialism / acronym candidate -- one among several, never top.
        # Built from tokens with only corporate suffixes/parentheticals
        # stripped (NOT plan-type qualifiers), since acronyms like "CDPHP"
        # or "BCBS" are formed from the full brand name including words
        # like "Health"/"Plan" that the main-guess pass treats as generic
        # qualifiers to drop.
        acronym_source_tokens = _clean_tokens(raw_for_main, drop_plan_qualifiers=False)
        if len(acronym_source_tokens) >= 2:
            acro = _acronym(acronym_source_tokens)
            if len(acro) >= 2:
                candidates.append(acro + ".com")

        # 5. Parent org fallback, if it differs from the plan name.
        if parent_org and parent_org.strip().lower() != raw.strip().lower():
            parent_tokens = _clean_tokens(parent_org, drop_plan_qualifiers=True)
            if parent_tokens:
                candidates.append(_hostname(parent_tokens) + ".com")
            parent_acro_tokens = parent_tokens
            if len(parent_acro_tokens) >= 2:
                acro = _acronym(parent_acro_tokens)
                if len(acro) >= 2:
                    candidates.append(acro + ".com")

        # 6. Last-resort: if cleaning fully hollowed out the name (all tokens
        #    were stop/qualifier words), fall back to the raw tokenized name
        #    without qualifier-stripping, so we still emit *something*.
        if not candidates:
            fallback_tokens = _clean_tokens(raw, drop_plan_qualifiers=False)
            if fallback_tokens:
                candidates.append(_hostname(fallback_tokens) + ".com")

        return _dedupe_preserve_order([c.lower() for c in candidates if c and c != ".com"])
    except Exception:
        return []


def resolve_domain(
    name: str,
    parent_org: Optional[str] = None,
    verify: Optional[Callable[[str], bool]] = None,
    search: Optional[Callable[[str], Optional[str]]] = None,
) -> DomainResolution:
    """Resolve a payer name to a best-guess/verified domain.

    See module docstring for the algorithm; briefly: try verifying ranked
    guesses in order, fall back to a search callable, and finally fall back
    to the top guess unverified. Never raises, never over-calls verify/search
    beyond what candidate_domains produced.
    """
    try:
        candidates = candidate_domains(name, parent_org=parent_org)
    except Exception:
        candidates = []

    if not candidates:
        return DomainResolution(
            domain=None, method=None, confidence=0.0, candidates_tried=[]
        )

    # Step 2: verification pass.
    if verify is not None:
        n = len(candidates)
        for idx, cand in enumerate(candidates):
            try:
                is_live = bool(verify(cand))
            except Exception:
                is_live = False
            if is_live:
                # Highest confidence for the first candidate, decaying but
                # staying reasonably high for later ones since they were
                # still actually verified live.
                confidence = max(0.6, 1.0 - 0.1 * idx)
                confidence = min(confidence, 1.0)
                return DomainResolution(
                    domain=cand,
                    method="guess_verified",
                    confidence=round(confidence, 3),
                    candidates_tried=list(candidates),
                )

    # Step 3: search fallback.
    if search is not None:
        try:
            found = search(name)
        except Exception:
            found = None
        if found:
            found_domain = found.strip().lower()
            found_domain = re.sub(r"^https?://", "", found_domain)
            found_domain = found_domain.split("/", 1)[0]
            found_domain = found_domain.lstrip(".")
            if found_domain:
                return DomainResolution(
                    domain=found_domain,
                    method="search",
                    confidence=0.55,
                    candidates_tried=list(candidates),
                )

    # Step 4: unverified top guess.
    top = candidates[0]
    return DomainResolution(
        domain=top,
        method="guess_unverified",
        confidence=0.2,
        candidates_tried=list(candidates),
    )
