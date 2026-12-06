"""The formulary abbreviation dialect -> canonical RxNorm-ish drug strings.

Formulary PDFs speak a terse, remarkably consistent dialect:

    ATORVASTATIN CALCIUM TAB 10MG
    METFORMIN HCL ER TAB 500MG
    AMOXICILLIN/CLAVULANATE POT TAB 875-125MG

RxNorm speaks a different one:

    atorvastatin calcium 10 MG Oral Tablet
    metformin hydrochloride 500 MG Extended Release Oral Tablet
    amoxicillin 875 MG / clavulanate potassium 125 MG Oral Tablet

This module maps *both* onto a single canonical form so that the overwhelming
majority of comparisons become string equality instead of fuzzy matching.
The canonical form is::

    <ingredient> <strength> [/ <ingredient> <strength> ...] <dose form phrase>

with the dose form phrase built as ``<modifiers> <route> <form>``.

Two properties matter and are tested:
  * ``normalize_drug_string`` is *idempotent* on already-canonical text, so an
    RxNorm dictionary entry and a formulary string land on the same key.
  * ``blocking_key`` returns the first ingredient token, which is the join key
    that makes fuzzy matching ~4 orders of magnitude cheaper (never scan the
    whole dictionary).
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

__all__ = [
    "ABBREVIATIONS", "normalize_drug_string", "parse_drug_string",
    "blocking_key", "blocking_keys", "equivalence_key",
]

# ---------------------------------------------------------------------------
# The dialect
# ---------------------------------------------------------------------------
#: Formulary abbreviation -> canonical expansion (may expand to several words).
ABBREVIATIONS: Dict[str, str] = {
    # ---- dose forms -------------------------------------------------------
    "TAB": "oral tablet", "TABS": "oral tablet", "TABLET": "tablet",
    "TB": "oral tablet", "TBS": "oral tablet", "TABLETS": "oral tablet",
    "CAP": "oral capsule", "CAPS": "oral capsule", "CP": "oral capsule",
    "CPS": "oral capsule", "CAPSULES": "oral capsule",
    "TBEC": "delayed release oral tablet",
    "TBDP": "disintegrating oral tablet",
    "TBCR": "extended release oral tablet",
    "CPEP": "delayed release oral capsule",
    "CPDR": "delayed release oral capsule",
    "CPCR": "extended release oral capsule",
    "SOLN": "solution", "SOL": "solution", "SOLU": "solution",
    "SUSP": "suspension", "SUS": "suspension",
    "SYRP": "syrup", "SYR": "syrup", "ELIX": "elixir",
    "CREA": "cream", "CRM": "cream", "CRE": "cream",
    "OINT": "ointment", "OIN": "ointment", "LOTN": "lotion", "LOT": "lotion",
    "PWDR": "powder", "PWD": "powder", "POWD": "powder",
    "AERO": "aerosol", "AERS": "aerosol", "AER": "aerosol",
    "SUPP": "suppository", "SUP": "suppository",
    "GRAN": "granules", "LIQD": "liquid", "LIQ": "liquid",
    "CONC": "concentrate", "EMUL": "emulsion", "FOAM": "foam",
    "PACK": "pack", "KIT": "kit", "PTCH": "patch", "PAT": "patch",
    "MISC": "", "DEVI": "", "DEVICE": "",
    "SYRINGE": "syringe", "PEN": "pen", "VIAL": "vial",
    "DROPS": "drops", "DROP": "drops", "SPRY": "spray", "SPR": "spray",
    "LOZ": "lozenge", "WAF": "wafer", "FILM": "film", "GEL": "gel",
    "SHAM": "shampoo", "PSTE": "paste", "IMPL": "implant", "INHR": "inhaler",
    # ---- release / form modifiers ----------------------------------------
    "ER": "extended release", "XR": "extended release",
    "XL": "extended release", "SR": "extended release",
    "SA": "extended release", "CR": "extended release",
    "LA": "extended release", "ERT": "extended release",
    "XT": "extended release", "TR": "extended release",
    "DR": "delayed release", "EC": "delayed release",
    "ODT": "disintegrating oral tablet",
    "CHEW": "chewable", "CHEWABLE": "chewable",
    "EFF": "effervescent", "SCORED": "",
    # ---- routes -----------------------------------------------------------
    "PO": "oral", "ORAL": "oral",
    "OPHTH": "ophthalmic", "OPH": "ophthalmic", "OP": "ophthalmic",
    "OTIC": "otic", "OT": "otic",
    "NAS": "nasal", "NASAL": "nasal",
    "TOP": "topical", "TP": "topical",
    "VAG": "vaginal", "VG": "vaginal",
    "RECT": "rectal", "RE": "rectal",
    "INJ": "injectable", "SUBCUT": "injectable", "SUBQ": "injectable",
    "SQ": "injectable", "INJECTION": "injectable",
    "IV": "intravenous", "IM": "intramuscular",
    "SL": "sublingual", "SUBL": "sublingual", "BUCC": "buccal",
    "TD": "transdermal", "TRANSDERM": "transdermal",
    "INH": "inhalation", "INHAL": "inhalation", "NEB": "inhalation",
    "IRRIG": "irrigation",
    # ---- salts & common contractions -------------------------------------
    "HCL": "hydrochloride", "HCI": "hydrochloride",
    "HBR": "hydrobromide", "HYDROCHLORID": "hydrochloride",
    "SO4": "sulfate", "SULF": "sulfate",
    "NA": "sodium", "POT": "potassium", "POTASS": "potassium",
    "CALC": "calcium", "MAG": "magnesium",
    "SUCC": "succinate", "TART": "tartrate", "TARTR": "tartrate",
    "FUM": "fumarate", "MESYL": "mesylate", "MES": "mesylate",
    "PHOS": "phosphate", "CITR": "citrate", "CARB": "carbonate",
    "GLUC": "gluconate", "BESY": "besylate", "BITART": "bitartrate",
    "HCTZ": "hydrochlorothiazide", "APAP": "acetaminophen",
    "ASA": "aspirin", "NTG": "nitroglycerin",
    # ---- units ------------------------------------------------------------
    "GM": "g", "GMS": "g", "MGS": "mg", "MCGS": "mcg", "UNITS": "unit",
    "U": "unit",
}

MODIFIER_WORDS = {
    "chewable", "disintegrating", "effervescent", "prefilled", "coated",
    "buffered", "sugar-free", "biphasic",
}
MODIFIER_BIGRAMS = {
    ("extended", "release"): "extended release",
    ("delayed", "release"): "delayed release",
    ("sustained", "release"): "extended release",
    ("controlled", "release"): "extended release",
    ("metered", "dose"): "metered dose",
    ("orally", "disintegrating"): "disintegrating",
    ("dry", "powder"): "dry powder",
    ("film", "coated"): "coated",
}
#: canonical ordering of modifiers inside the dose form phrase
MODIFIER_ORDER = [
    "extended release", "delayed release", "dry powder", "metered dose",
    "chewable", "disintegrating", "effervescent", "coated", "buffered",
    "prefilled", "biphasic",
]

ROUTE_WORDS = {
    "oral", "ophthalmic", "otic", "nasal", "topical", "vaginal", "rectal",
    "injectable", "inhalation", "transdermal", "sublingual", "buccal",
    "intravenous", "intramuscular", "irrigation", "urethral", "epidural",
    "intraocular", "mucosal", "dental",
}
FORM_WORDS = {
    "tablet", "capsule", "solution", "suspension", "syrup", "elixir", "cream",
    "ointment", "gel", "lotion", "suppository", "patch", "aerosol", "powder",
    "spray", "film", "granules", "kit", "pack", "foam", "shampoo", "paste",
    "wafer", "lozenge", "implant", "inhaler", "syringe", "pen", "vial",
    "drops", "emulsion", "liquid", "concentrate", "system", "shell", "device",
}
#: routes suppressed when one of these modifiers is present (RxNorm writes
#: "Chewable Tablet", never "Chewable Oral Tablet")
SUPPRESS_ROUTE_WITH = {"chewable"}

UNIT_WORDS = {
    "mg", "mcg", "g", "kg", "ml", "l", "unit", "meq", "mmol", "iu", "%",
    "act", "actuat", "actuation", "dose", "hr", "hour", "mg/ml",
}
#: units that describe duration/packaging rather than potency -- dropped from
#: the canonical string so that RxNorm's "24 HR ..." prefix does not block a
#: match against a formulary string that omits it.
NON_POTENCY_UNITS = {"hr", "hour"}
UNIT_ALIASES = {"units": "unit", "gm": "g", "gms": "g", "u": "unit",
                "actuat": "act", "actuation": "act", "iu": "unit"}

NOISE_WORDS = {
    "and", "of", "the", "in", "with", "for", "a", "an", "per", "brand",
    "generic", "product", "products", "ea", "each", "-", "", "misc",
}

_NUM_RE = re.compile(r"^\d+(?:\.\d+)?$")
_HYPHEN_KEEP = {
    "extended-release": " extended release ",
    "delayed-release": " delayed release ",
    "sustained-release": " extended release ",
    "controlled-release": " extended release ",
    "immediate-release": " ",
    "film-coated": " coated ",
    "enteric-coated": " delayed release ",
    "sugar-free": " ",
    "long-acting": " extended release ",
    "orally-disintegrating": " disintegrating ",
}


def _fmt_number(value: str) -> str:
    """`10.0` -> `10`, `0.500` -> `0.5`, `.5` -> `0.5`."""
    try:
        num = float(value)
    except ValueError:
        return value
    if num == int(num):
        return str(int(num))
    return ("%f" % num).rstrip("0").rstrip(".")


def _split_numeric_ranges(text: str) -> str:
    """`875-125MG` -> `875 mg 125 mg` (combination-product strengths)."""
    pattern = re.compile(
        r"\b(\d+(?:\.\d+)?(?:-\d+(?:\.\d+)?)+)\s*(mg|mcg|g|ml|unit|units|meq|iu|%)\b")

    def repl(m: re.Match) -> str:
        parts = m.group(1).split("-")
        unit = m.group(2)
        return " " + " ".join(f"{p} {unit}" for p in parts) + " "

    return pattern.sub(repl, text)


def _pretokenize(raw: str) -> Tuple[List[str], Optional[str]]:
    """Lowercase, de-punctuate, split units, expand abbreviations."""
    text = str(raw or "")
    brand: Optional[str] = None
    m = re.search(r"\[([^\]]+)\]", text)
    if m:
        brand = m.group(1).strip() or None
        text = text[:m.start()] + " " + text[m.end():]
    text = text.lower()
    for ch in "®™©*†‡“”‘’'\"":
        text = text.replace(ch, " ")
    text = re.sub(r"[‐-―−]", "-", text)
    text = re.sub(r"[(),;:!?+]", " ", text)
    text = text.replace("[", " ").replace("]", " ")
    for phrase, repl in _HYPHEN_KEEP.items():
        text = text.replace(phrase, repl)
    text = _split_numeric_ranges(text)
    # 10mg -> 10 mg  (never letter->digit: `b12` must stay `b12`)
    text = re.sub(r"(?<=\d)(?=[a-z%])", " ", text)
    # remaining alpha-alpha hyphens separate combination ingredients
    text = re.sub(r"(?<=[a-z])-(?=[a-z])", " / ", text)
    text = text.replace("%", " % ")
    text = re.sub(r"\s*/\s*", " / ", text)
    text = re.sub(r"[-–]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()

    tokens: List[str] = []
    for tok in text.split(" "):
        if not tok:
            continue
        expansion = ABBREVIATIONS.get(tok.upper())
        if expansion is not None:
            tokens.extend(expansion.split())
        else:
            tokens.append(UNIT_ALIASES.get(tok, tok))
    return tokens, brand


def _is_ingredient_word(tok: str) -> bool:
    return not (
        _NUM_RE.match(tok) or tok in UNIT_WORDS or tok in ROUTE_WORDS
        or tok in FORM_WORDS or tok in MODIFIER_WORDS or tok in NOISE_WORDS
        or tok == "/"
    )


def parse_drug_string(raw: str) -> Dict[str, Any]:
    """Structured view of a drug string in either dialect.

    Returns ``{'ingredients', 'strengths', 'dose_form', 'route', 'brand',
    'normalized', 'tokens'}``.
    """
    tokens, brand = _pretokenize(raw)
    segments: List[Dict[str, List[str]]] = [{"words": [], "strengths": []}]
    modifiers: List[str] = []
    route: Optional[str] = None
    form: Optional[str] = None
    n = len(tokens)
    i = 0
    while i < n:
        tok = tokens[i]
        if i + 1 < n and (tok, tokens[i + 1]) in MODIFIER_BIGRAMS:
            mod = MODIFIER_BIGRAMS[(tok, tokens[i + 1])]
            if mod not in modifiers:
                modifiers.append(mod)
            i += 2
            continue
        if _NUM_RE.match(tok):
            j = i + 1
            unit = None
            if j < n and tokens[j] in UNIT_WORDS:
                unit = tokens[j]
                j += 1
            if unit is None:
                segments[-1]["words"].append(tok)
                i += 1
                continue
            parts = [f"{_fmt_number(tok)} {unit}"]
            # composite units: 50 mg/ml, 250 mg/5 ml, 90 mcg/act
            while j < n and tokens[j] == "/":
                k = j + 1
                if k < n and tokens[k] in UNIT_WORDS:
                    parts.append(tokens[k])
                    j = k + 1
                elif k + 1 < n and _NUM_RE.match(tokens[k]) and tokens[k + 1] in UNIT_WORDS:
                    parts.append(f"{_fmt_number(tokens[k])} {tokens[k + 1]}")
                    j = k + 2
                else:
                    break
            if unit not in NON_POTENCY_UNITS:
                segments[-1]["strengths"].append("/".join(parts))
            i = j
            continue
        if tok == "/":
            nxt = tokens[i + 1] if i + 1 < n else None
            if nxt and _is_ingredient_word(nxt):
                segments.append({"words": [], "strengths": []})
            i += 1
            continue
        if tok in MODIFIER_WORDS:
            if tok not in modifiers:
                modifiers.append(tok)
            i += 1
            continue
        if tok in ROUTE_WORDS:
            route = route or tok
            i += 1
            continue
        if tok in FORM_WORDS:
            form = form or tok
            i += 1
            continue
        if tok in NOISE_WORDS:
            i += 1
            continue
        segments[-1]["words"].append(tok)
        i += 1

    segments = [s for s in segments if s["words"] or s["strengths"]]
    strengths_all = [s for seg in segments for s in seg["strengths"]]

    # combination products often list every ingredient then every strength;
    # rebalance so each ingredient carries its own strength (RxNorm's shape).
    word_segs = [s for s in segments if s["words"]]
    if (len(word_segs) > 1 and len(strengths_all) == len(word_segs)
            and any(not s["strengths"] for s in word_segs)):
        for seg, strength in zip(word_segs, strengths_all):
            seg["strengths"] = [strength]
        segments = word_segs

    ingredients = [" ".join(s["words"]) for s in segments if s["words"]]

    ordered_mods = [m for m in MODIFIER_ORDER if m in modifiers]
    ordered_mods += [m for m in modifiers if m not in ordered_mods]
    parts: List[str] = list(ordered_mods)
    if route and not (set(ordered_mods) & SUPPRESS_ROUTE_WITH):
        parts.append(route)
    if form:
        parts.append(form)
    dose_form = " ".join(parts) if parts else None

    body = " / ".join(
        " ".join(s["words"] + s["strengths"]).strip()
        for s in segments if (s["words"] or s["strengths"])
    )
    normalized = " ".join(x for x in (body, dose_form) if x)
    normalized = re.sub(r"\s+", " ", normalized).strip()

    return {
        "ingredients": ingredients,
        "strengths": [s for seg in segments for s in seg["strengths"]],
        "dose_form": dose_form,
        "route": route,
        "brand": brand,
        "normalized": normalized,
        "tokens": tokens,
    }


def normalize_drug_string(raw: str) -> str:
    """Canonical, comparable form of a drug string (idempotent)."""
    return parse_drug_string(raw)["normalized"]


def blocking_key(raw_or_normalized: str) -> str:
    """First ingredient token -- the blocking key for fuzzy matching.

    Blocking on this before running rapidfuzz is worth about four orders of
    magnitude; see ``RxNormIndex.lookup_fuzzy``.
    """
    keys = blocking_keys(raw_or_normalized)
    return keys[0] if keys else ""


def blocking_keys(raw_or_normalized: str) -> List[str]:
    """Every ingredient's first token, plus the brand token when present.

    Combination products are written in either order across sources
    (``HYDROCODONE-ACETAMINOPHEN`` vs RxNorm's ``acetaminophen ... /
    hydrocodone ...``) so every ingredient head is a legitimate join key.
    """
    parsed = parse_drug_string(raw_or_normalized)
    keys: List[str] = []
    for ingredient in parsed["ingredients"]:
        head = ingredient.split(" ")[0] if ingredient else ""
        if head and head not in keys:
            keys.append(head)
    brand = parsed.get("brand")
    if brand:
        head = str(brand).lower().split(" ")[0].strip("[]")
        if head and head not in keys:
            keys.append(head)
    return keys


def equivalence_key(parsed_or_raw) -> str:
    """Order-insensitive key: ingredient words + strengths + dose form.

    Catches ``TAB ATORVASTATIN CALCIUM 10MG`` == ``atorvastatin calcium 10 MG
    Oral Tablet`` without paying for fuzzy matching.
    """
    parsed = (parsed_or_raw if isinstance(parsed_or_raw, dict)
              else parse_drug_string(parsed_or_raw))
    words = sorted(w for ing in parsed["ingredients"] for w in ing.split(" ") if w)
    strengths = sorted(parsed["strengths"])
    return "|".join(words) + "||" + "|".join(strengths) + "||" + (parsed["dose_form"] or "")
