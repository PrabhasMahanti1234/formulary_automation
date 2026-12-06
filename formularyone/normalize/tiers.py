"""Formulary tier and utilization-requirement normalization.

Two independent, deliberately conservative normalizers:

* :func:`normalize_tier` maps the wide variety of ways plans spell a cost
  share tier ("3", "TIER 3", "T3", "Preferred Brand", "NF"...) onto a
  canonical ``(ordinal, label)`` pair *only* when the mapping is one every
  reader would agree on. ACA ``drug_tier`` is issuer-defined free text
  (45 CFR 156.122's machine-readable schema does not standardize tier names),
  so a string that does not match a known pattern gets ``(None, cleaned)``
  rather than an invented ordinal -- guessing "Basic" is tier 2 would be a
  silent fabrication that downstream cost-share logic could not tell from a
  real one.
* :func:`normalize_requirements` turns a free-text utilization-management
  column ("PA; QL (30 tablets / 30 days)") into structured booleans plus the
  parsed quantity-limit amount/days, using a document's own legend when one
  is available and a built-in default code set otherwise.
"""
from __future__ import annotations

import re
from typing import Dict, Optional, Tuple

__all__ = ["TIER_LABELS", "normalize_tier", "normalize_requirements"]

# ---------------------------------------------------------------------------
# Tier canon
# ---------------------------------------------------------------------------
#: canonical key (cleaned, upper-cased) -> (ordinal, canonical label).
#: Ordinals follow the common Part D / commercial 5-8 tier convention; keys
#: not present here are never guessed at, only cleaned and passed through.
TIER_LABELS: Dict[str, Tuple[Optional[int], str]] = {
    "1": (1, "Tier 1"),
    "2": (2, "Tier 2"),
    "3": (3, "Tier 3"),
    "4": (4, "Tier 4"),
    "5": (5, "Tier 5"),
    "6": (6, "Tier 6"),
    "7": (7, "Tier 7"),
    "8": (8, "Tier 8"),
    "PREFERRED GENERIC": (1, "Preferred Generic"),
    "GENERIC": (2, "Generic"),
    "NON PREFERRED GENERIC": (2, "Non-Preferred Generic"),
    "PREFERRED BRAND": (3, "Preferred Brand"),
    "BRAND": (3, "Brand"),
    "NON PREFERRED BRAND": (4, "Non-Preferred Brand"),
    "NON PREFERRED DRUG": (4, "Non-Preferred Drug"),
    "PREFERRED SPECIALTY": (5, "Preferred Specialty"),
    "SPECIALTY": (5, "Specialty"),
    "SP": (5, "Specialty"),
    "NON PREFERRED SPECIALTY": (6, "Non-Preferred Specialty"),
    "NON FORMULARY": (7, "Non-Formulary"),
    "NF": (7, "Non-Formulary"),
    "OTC": (0, "Over-the-Counter"),
}

_TIER_N_RE = re.compile(r"^(?:TIER|T)\s*0*(\d+)$")


def _clean(text: Optional[str]) -> Optional[str]:
    if text is None:
        return None
    cleaned = re.sub(r"[\s\-_/]+", " ", str(text)).strip()
    return cleaned or None


def normalize_tier(tier_raw: Optional[str],
                    tier_label: Optional[str] = None
                    ) -> Tuple[Optional[int], Optional[str]]:
    """Map a raw tier code/label to ``(ordinal, canonical_label)``.

    Tries ``tier_raw`` then ``tier_label`` against :data:`TIER_LABELS`
    (directly, and as ``TIER 3`` / ``T3`` style numeric spellings). Falls
    back to ``(None, cleaned_text)`` -- never an invented ordinal -- when
    neither matches a known pattern.
    """
    for candidate in (tier_raw, tier_label):
        cleaned = _clean(candidate)
        if cleaned is None:
            continue
        key = cleaned.upper()
        if key in TIER_LABELS:
            return TIER_LABELS[key]
        m = _TIER_N_RE.match(key)
        if m and m.group(1) in TIER_LABELS:
            return TIER_LABELS[m.group(1)]

    fallback = _clean(tier_label) or _clean(tier_raw)
    if fallback is None:
        return (None, None)
    return (None, fallback)


# ---------------------------------------------------------------------------
# Utilization-management requirements
# ---------------------------------------------------------------------------
#: built-in code -> DrugRecord boolean field, used when a document supplies
#: no legend of its own. ``NDS`` (non-extended day supply) has no boolean
#: field of its own -- it is still recorded in ``codes``.
_DEFAULT_CODE_FIELDS: Dict[str, Optional[str]] = {
    "PA": "prior_auth",
    "QL": "quantity_limit",
    "ST": "step_therapy",
    "B/D": "part_b_vs_d",
    "LA": "limited_access",
    "SP": "specialty",
    "NDS": None,
}

#: phrase -> field, used to interpret a document's own legend text (the
#: definition behind whatever abbreviation *that* document happens to use)
#: and as a direct scan of the free-text requirements column itself.
_KEYWORD_FIELDS = [
    (re.compile(r"prior\s*auth", re.I), "prior_auth"),
    (re.compile(r"step\s*therapy", re.I), "step_therapy"),
    (re.compile(r"quantity\s*limit", re.I), "quantity_limit"),
    (re.compile(r"part\s*b\s*(?:vs\.?|or|/)\s*part\s*d|part\s*b\s*/\s*d", re.I),
     "part_b_vs_d"),
    (re.compile(r"limited\s*(?:access|distribution)", re.I), "limited_access"),
    (re.compile(r"specialty", re.I), "specialty"),
]

_QTY_RE = re.compile(
    r"\(?\s*(\d+(?:\.\d+)?)\s*(?:tablets?|capsules?|units?|ml|doses?|each|tabs?)?"
    r"\s*/\s*(\d+)\s*days?\s*\)?", re.I)


def _empty_requirements() -> Dict[str, object]:
    return {
        "prior_auth": False, "step_therapy": False, "quantity_limit": False,
        "part_b_vs_d": False, "limited_access": False, "specialty": False,
        "quantity_limit_amount": None, "quantity_limit_days": None, "codes": [],
    }


def normalize_requirements(text: Optional[str],
                            legend: Optional[Dict[str, str]] = None) -> Dict[str, object]:
    """Parse a free-text utilization-management column into structured flags.

    With a ``legend`` (a document's own abbreviation -> definition map, e.g.
    :class:`~formularyone.models.LayoutTemplate.legend`), codes are detected
    by a word-boundary match against the legend's keys and classified by
    scanning each *definition* for known phrases -- the document's own
    vocabulary is trusted, not assumed to equal ours. Without a legend, codes
    are detected against the built-in default set (PA, QL, ST, B/D, LA, NDS,
    SP). Either way, the free text itself is also scanned directly for
    spelled-out phrases, and a ``(amount / days)`` quantity-limit pattern is
    extracted when present.
    """
    result = _empty_requirements()
    if not text:
        return result
    raw = str(text)
    upper = raw.upper()

    if legend:
        code_map = {str(code).strip().upper(): (meaning or "")
                    for code, meaning in legend.items() if str(code).strip()}
    else:
        code_map = {code: "" for code in _DEFAULT_CODE_FIELDS}

    for code in sorted(code_map, key=len, reverse=True):
        pattern = r"(?<![A-Za-z0-9])" + re.escape(code) + r"(?![A-Za-z0-9])"
        if not re.search(pattern, upper):
            continue
        result["codes"].append(code)
        field = None
        if legend:
            meaning = code_map[code]
            for rex, fld in _KEYWORD_FIELDS:
                if rex.search(meaning):
                    field = fld
                    break
        else:
            field = _DEFAULT_CODE_FIELDS.get(code)
        if field:
            result[field] = True

    for rex, fld in _KEYWORD_FIELDS:
        if rex.search(raw):
            result[fld] = True

    qty = _QTY_RE.search(raw)
    if qty:
        result["quantity_limit"] = True
        result["quantity_limit_amount"] = qty.group(1)
        result["quantity_limit_days"] = qty.group(2)

    return result
