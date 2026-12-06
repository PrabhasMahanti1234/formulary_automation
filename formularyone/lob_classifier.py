"""Line-of-business classifier for raw payer/carrier names.

This module is intentionally pure, offline, and stdlib-only: it looks only at
the text of a payer name (and an optional parent-org string) and decides
whether pursuing a Medicare Part D / Medicare Advantage (MA) drug formulary
for that entity makes sense at all.

Background: the claims-clearinghouse master payer list this classifier feeds
(`config/payer_master_list_raw.txt`) is a general EDI payer directory of
~600 names. The overwhelming majority are NOT Medicare Part D/MA health
plans -- they are dental plans, vision plans, Medicare Supplement/Medigap
carriers, workers' comp, life/disability/annuity insurers, TPA/ASO
claims-administration shells, union welfare funds, provider groups/IPAs, and
internal "-BO" back-office EDI aliases that are not distinct payer entities
at all. Running formulary discovery against those wastes budget hunting for
a document that structurally cannot exist. This classifier is the cheap,
offline first pass that flags those cases before any live discovery runs.

Public interface (must not change without updating every caller):

    LobClassification(category, confidence, reasons)
    classify_payer_name(name, parent_org=None) -> LobClassification
    CATEGORIES = ("medicare_part_d", "medicaid_mco", "no_formulary", "ambiguous")

Design notes
------------
Signals are grouped into small, independently-testable buckets rather than a
single if/elif chain, so each rule's provenance is visible in `reasons` and
new signals can be added to one bucket without touching the others.

Two signal shapes are used:

* Multi-word PHRASES (e.g. "medicare supplement", "third party administrator")
  are specific enough that plain regex-escaped substring matching is safe --
  no short token inside them collides with unrelated words.
* Short tokens/abbreviations (e.g. "ipa", "tpa", "aso", "dmo", "bo", "chip")
  MUST use \\b word-boundary regexes, or they would match as substrings of
  unrelated words (e.g. "BO" inside "Boston", "IPA" inside "principal").

Every entry below is a (compiled_pattern, short_label) pair. `short_label` is
used to build a human-readable reason string that also names the exact
matched substring, e.g. "matched dental keyword: 'Dental'".
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

Pattern = "re.Pattern[str]"
SignalList = List[Tuple[Pattern, str]]


@dataclass(frozen=True)
class LobClassification:
    category: str      # one of: "medicare_part_d", "medicaid_mco", "no_formulary", "ambiguous"
    confidence: float   # 0.0-1.0
    reasons: List[str]  # human-readable matched signals


CATEGORIES = ("medicare_part_d", "medicaid_mco", "no_formulary", "ambiguous")


def _compile(patterns: List[Tuple[str, str]]) -> SignalList:
    return [(re.compile(p, re.IGNORECASE), label) for p, label in patterns]


# ---------------------------------------------------------------------------
# "no_formulary" sub-taxonomy: each bucket is a distinct real-world reason a
# line of business can never have a Medicare Part D / MA drug formulary.
# ---------------------------------------------------------------------------

# Dental plans and dental-only TPAs/underwriters. Dental benefit administration
# never carries a Medicare Part D drug formulary, no matter what else is in
# the name (see DENTAL_OVERRIDES_EVERYTHING note near classify_payer_name).
DENTAL_SIGNALS: SignalList = _compile([
    (r"\bdental\b", "dental keyword"),
    (r"\bdhmo\b", "DHMO (dental HMO) keyword"),
    (r"\bdmo\b", "DMO (dental HMO) keyword"),
    (r"\boral\s+health\b", "oral health keyword"),
    (r"\bdeltacare\b", "DeltaCare (dental) brand"),
    (r"\bdentaquest\b", "DentaQuest (dental) brand"),
])

# Vision plans/administrators.
VISION_SIGNALS: SignalList = _compile([
    (r"\bvision\b", "vision keyword"),
    (r"\beyemed\b", "EyeMed (vision) brand"),
    (r"\beyefinity\b", "Eyefinity (vision) brand"),
    (r"\beye\s*quest\b", "EyeQuest (vision) brand"),
])

# Medicare SUPPLEMENT / Medigap: by law these explicitly exclude Part D drug
# coverage (Medigap plans do not bundle Rx benefits), so they are a hard
# no_formulary signal even though the word "Medicare" is right there.
MEDICARE_SUPPLEMENT_SIGNALS: SignalList = _compile([
    (r"\bmedicare\s+supplement\w*\b", "Medicare Supplement/Medigap keyword"),
    (r"\bmedigap\b", "Medigap keyword"),
    (r"\bmedicare\s+select\b", "Medicare SELECT keyword (standardized Medigap+network product)"),
    (r"\bsenior\s+supplemental\b", "senior supplemental keyword (Medigap-style product)"),
])

# Workers' compensation claims -- a P&C line, not a health-plan Rx benefit.
WORKERS_COMP_SIGNALS: SignalList = _compile([
    (r"\bworkers?['’]?\s*comp(?:ensation)?\b", "workers' comp keyword"),
    (r"\bwork\s*comp\b", "work comp keyword"),
    (r"\bwc\s+claims\b", "WC (workers comp) claims keyword"),
    (r"\bfirst\s+comp\b", "known workers'-comp carrier brand (First Comp)"),
    (r"\bcompwest\b", "known workers'-comp carrier brand (CompWest)"),
])

# Life insurance / annuities / accident-only lines. These entities sell
# financial/indemnity products, not major-medical drug coverage.
LIFE_INSURANCE_SIGNALS: SignalList = _compile([
    (r"\blife\s+insurance\b", "life insurance keyword"),
    (r"\blife\s+assurance\b", "life assurance keyword"),
    (r"\blife\s+ins\b", "life ins. (abbreviated) keyword"),
    (r"\blife\s+and\s+accident\b", "life and accident keyword"),
    (r"\blife\s+and\s+casualty\b", "life and casualty keyword"),
    (r"\bannuity\b", "annuity keyword"),
    (r"\baccident\s+ins\w*\b", "accident insurance keyword"),
    (r"\bhealth\s*(?:&|and)\s*life\b", "'Health & Life' naming pattern (life insurer branding)"),
])

# Non-health financial/fraternal lines that are unrelated to prescription
# drug coverage entirely (railroad retirement associations, church/fraternal
# mutual insurers that only sell life/annuity products, etc).
NONHEALTH_FINANCIAL_SIGNALS: SignalList = _compile([
    (r"\bchurch\s+mutual\s+insurance\b", "Church Mutual Insurance (fraternal, non-health) brand"),
    (r"\bcatholic\s+united\s+financial\b", "Catholic United Financial (fraternal life/annuity) brand"),
    (r"\bgreek\s+catholic\s+union\b", "Greek Catholic Union (fraternal life/annuity) brand"),
    (r"\brailroad\b", "railroad retirement association (non-health financial line)"),
])

# TPA / ASO / claims-administration shells: they process claims for someone
# else's health plan and have no drug formulary of their own to find.
TPA_ADMIN_SIGNALS: SignalList = _compile([
    (r"\badministrat\w*\b", "administrator/administrative/administration keyword"),
    (r"\bthird[\s-]party\s+administrator\b", "third-party administrator (TPA) keyword"),
    (r"\btpa\b", "TPA abbreviation"),
    (r"\baso\b", "ASO (administrative services only) abbreviation"),
    (r"\bbenefit\s+administrators?\b", "benefit administrators keyword"),
    (r"\bclaims?\s+management\b", "claims management keyword"),
    (r"\bclaims?\s+solutions?\b", "claims solutions keyword"),
    (r"\bbenefit\s+plan\s+management\b", "benefit plan management keyword"),
    (r"\bbenefit\s+services?\b", "benefit services keyword"),
    # Known TPA/ASO/EDI-clearinghouse brand names that don't spell out
    # "administrator" in their own name.
    (r"\bgallagher\s+bassett\b", "known TPA brand (Gallagher Bassett)"),
    (r"\bcorvel\b", "known TPA/claims-management brand (CorVel)"),
    (r"\bhealthscope\b", "known TPA brand (HealthScope)"),
    (r"\bmeritain\s+health\b", "known TPA brand (Meritain Health)"),
    (r"\bameriben\b", "known TPA brand (AmeriBen)"),
    (r"\bebms\b", "known TPA brand (EBMS)"),
    (r"\bauxiant\b", "known TPA brand (Auxiant)"),
    (r"\bhealthcomp\b", "known TPA brand (HealthComp)"),
    (r"\bhealthez\b", "known TPA brand (HealthEZ)"),
    (r"\bboon[\s-]?(?:chapman|group)\b", "known TPA/benefits-admin brand (Boon Group/Boon-Chapman)"),
])

# Behavioral-health-only carve-outs: a distinct, non-Medicare-Rx benefit line.
BEHAVIORAL_HEALTH_SIGNALS: SignalList = _compile([
    (r"\bbehavioral\s+health\b", "behavioral health carve-out keyword"),
    (r"\bmental\s+health\b", "mental health carve-out keyword"),
    (r"\bcompsych\b", "CompSych (behavioral health/EAP) brand"),
])

# Pure provider groups / IPAs / physician networks: these are providers, not
# payers, and publish no formulary of their own.
PROVIDER_GROUP_SIGNALS: SignalList = _compile([
    (r"\bipa\b", "IPA (independent practice association) keyword"),
    (r"\bmedical\s+group\b", "medical group keyword"),
    (r"\bmedical\s+associates\b", "medical associates keyword"),
    (r"\bphysician\s+network\b", "physician network keyword"),
    (r"\bphysician\s+ntwrk\b", "physician network (abbreviated) keyword"),
    (r"\bpcn\b", "PCN (physician/provider care network) abbreviation"),
    (r"\bhealth\s+network\b", "health (provider) network keyword"),
    (r"\bhealthcare\s+partners\b", "known IPA/medical-group brand (HealthCare Partners)"),
])

# Non-emergency medical transportation riders -- a transport benefit, not Rx.
NEMT_SIGNALS: SignalList = _compile([
    (r"non[\s-]?emerg\w*\s+transportation", "non-emergency medical transportation (NEMT) rider keyword"),
    (r"\bblueride\b", "BlueRide (NEMT) brand"),
])

# System/claims-feed aliases: these denote a claims-routing or eligibility
# status flag for an ALREADY-classified payer, not a distinct line of
# business with its own formulary.
ALIAS_SYSTEM_SIGNALS: SignalList = _compile([
    (r"\bedi\b", "EDI claims-feed alias suffix"),
    (r"\bpending(?:\s+eligibility)?\b", "pending-eligibility system-alias suffix"),
    (r"real\s*time\b", "real-time-lookup system-alias suffix"),
    (r"\(?\s*claims\s*only\s*\)?", "claims-only system-alias suffix"),
    (r"\(\s*claims\s*\)", "claims-only system-alias suffix"),
])

# Federal programs that are explicitly NOT Medicare (VA/TRICARE).
VA_TRICARE_SIGNALS: SignalList = _compile([
    (r"\bcham+p\s*va\b", "CHAMPVA (VA program, not Medicare) keyword"),
    (r"\btricare\b", "TRICARE (DoD program, not Medicare) keyword"),
])

# Internal EDI/back-office aliases: these are not real, distinct payer
# entities at all -- just an internal routing label for another entry.
BO_ALIAS_SIGNALS: SignalList = _compile([
    (r"[\s_-]bo\s*$", "ends in -BO/_BO suffix (internal back-office/EDI alias)"),
    (r"do\s*not\s*use", "'(DO NOT USE)' marker (deprecated/internal alias)"),
])

# All no_formulary sub-buckets, name -> signal list. Order doesn't affect the
# outcome (all map to the same category) but does affect which reasons are
# listed first.
NO_FORMULARY_GROUPS: Dict[str, SignalList] = {
    "dental": DENTAL_SIGNALS,
    "vision": VISION_SIGNALS,
    "medicare_supplement": MEDICARE_SUPPLEMENT_SIGNALS,
    "workers_comp": WORKERS_COMP_SIGNALS,
    "life_insurance": LIFE_INSURANCE_SIGNALS,
    "nonhealth_financial": NONHEALTH_FINANCIAL_SIGNALS,
    "tpa_admin": TPA_ADMIN_SIGNALS,
    "behavioral_health": BEHAVIORAL_HEALTH_SIGNALS,
    "provider_group": PROVIDER_GROUP_SIGNALS,
    "nemt": NEMT_SIGNALS,
    "alias_system": ALIAS_SYSTEM_SIGNALS,
    "va_tricare": VA_TRICARE_SIGNALS,
    "bo_alias": BO_ALIAS_SIGNALS,
}

# ---------------------------------------------------------------------------
# Medicaid managed-care signals.
# ---------------------------------------------------------------------------
MEDICAID_SIGNALS: SignalList = _compile([
    (r"\bmedicaid\b", "Medicaid keyword"),
    (r"\bmedi-cal\b", "Medi-Cal (California Medicaid) keyword"),
    (r"\bchip\b", "CHIP (Children's Health Insurance Program) keyword"),
    (r"\bmedical\s+assistance\s+program\b", "Medical Assistance Program (state Medicaid alias) keyword"),
    (r"\bambetter\b", "Ambetter (Centene ACA marketplace/Medicaid-adjacent brand)"),
    (r"\bcoventrycares\b", "CoventryCares (known Coventry Medicaid MCO brand)"),
])

# ---------------------------------------------------------------------------
# Medicare Part D / Medicare Advantage signals.
# ---------------------------------------------------------------------------
# "Strong" signals name an actual MA/PDP product explicitly.
MEDICARE_STRONG_SIGNALS: SignalList = _compile([
    (r"\bmedicare\s+advantage\b", "'Medicare Advantage' keyword"),
    (r"\bmedicare\s+adantage\b", "'Medicare Adantage' (source-data typo for Advantage) keyword"),
    (r"\bmedicare\s+part\s*d\b", "'Medicare Part D' keyword"),
    (r"\bmapd\b", "MAPD (Medicare Advantage Prescription Drug) abbreviation"),
    (r"\bpdp\b", "PDP (Prescription Drug Plan) abbreviation"),
    (r"\bmedicare\s+plans?\b", "'Medicare Plan(s)' keyword"),
    (r"^advantage\s+by\b", "'Advantage by <plan>' known Centene D-SNP Medicare Advantage brand pattern"),
    (r"\badvantra\b", "Advantra (known Coventry Medicare Advantage brand)"),
    # Dual-eligible Medicare-Medicaid plan naming (MMAI/MMP/D-SNP): these are
    # still MA-PD products with their own Part D formulary, so treat the
    # explicit dual-eligible phrasing itself as a strong Medicare signal
    # rather than falling through to medicaid_mco.
    (r"\bmedicare[\s-]medicaid\b", "'Medicare-Medicaid' dual-eligible plan keyword"),
    (r"\bmmai\b", "MMAI (Medicare-Medicaid Alignment Initiative) abbreviation"),
    (r"\bd-?snp\b", "D-SNP (dual-eligible special needs plan) abbreviation"),
])

# "Weak" signal: the bare word Medicare with no qualifying product term. Used
# only when nothing stronger (and no no_formulary/medicaid signal) matched.
MEDICARE_WEAK_SIGNAL = re.compile(r"\bmedicare\b", re.IGNORECASE)


def _scan(text: str, signals: SignalList) -> List[str]:
    """Return human-readable reason strings for every signal that matched."""
    reasons: List[str] = []
    for pattern, label in signals:
        m = pattern.search(text)
        if m:
            matched_text = m.group(0).strip()
            reasons.append(f"matched {label}: '{matched_text}'")
    return reasons


def _clamp(value: float, low: float = 0.05, high: float = 0.99) -> float:
    return max(low, min(high, value))


def classify_payer_name(name: str, parent_org: Optional[str] = None) -> LobClassification:
    """Classify a raw payer/carrier name for Medicare Part D/MA formulary applicability.

    Parameters
    ----------
    name:
        The raw payer/carrier name string, as it appears in a payer master
        list (e.g. ``config/payer_master_list_raw.txt``).
    parent_org:
        Optional additional context (e.g. a known parent organization name)
        that is scanned alongside `name` for the same signals. Useful when
        the qualifying signal (a "Dental" or "Medicare Advantage" marker)
        lives on the parent brand rather than the specific line entry.

    Returns
    -------
    LobClassification
        category is one of CATEGORIES. confidence is 0.0-1.0. reasons lists
        every matched signal (and any conflicts) in human-readable form.
    """
    raw_name = name or ""
    stripped = raw_name.strip()

    if not stripped:
        return LobClassification(
            category="ambiguous",
            confidence=0.0,
            reasons=["empty or whitespace-only input; nothing to classify"],
        )

    # Scan the name plus optional parent-org context together. All of our
    # phrase/token patterns are specific enough that combining the two
    # strings with a separator cannot create a spurious cross-boundary match.
    text = stripped
    if parent_org and parent_org.strip():
        text = f"{stripped} :: {parent_org.strip()}"

    # --- collect all signal hits -------------------------------------------------
    no_formulary_hits: Dict[str, List[str]] = {}
    for group_name, signals in NO_FORMULARY_GROUPS.items():
        hits = _scan(text, signals)
        if hits:
            no_formulary_hits[group_name] = hits

    medicaid_hits = _scan(text, MEDICAID_SIGNALS)
    medicare_strong_hits = _scan(text, MEDICARE_STRONG_SIGNALS)
    weak_match = MEDICARE_WEAK_SIGNAL.search(text)
    medicare_weak_hits = [f"matched bare 'Medicare' keyword: '{weak_match.group(0)}'"] if weak_match else []

    total_no_formulary_signals = sum(len(v) for v in no_formulary_hits.values())
    n_no_formulary_groups = len(no_formulary_hits)

    # --- decide ------------------------------------------------------------------
    reasons: List[str] = []

    if no_formulary_hits:
        # A no_formulary signal (dental, vision, Medigap, TPA/ASO, BO-alias,
        # etc.) is the most specific and safest signal available: e.g. a
        # dental or vision *plan* structurally cannot have a Part D drug
        # formulary, full stop, even if "Medicare Advantage" also appears in
        # the same name (see "Care1st Health Plan Medicare Advantage Dental"
        # and "Aetna Medicare Dental" in the test suite -- the dental signal
        # wins because Aetna/Care1st's dental *product* has no Rx formulary
        # regardless of which Medicare product it rides alongside).
        for group_hits in no_formulary_hits.values():
            reasons.extend(group_hits)

        conflict_count = 0
        if medicare_strong_hits or medicare_weak_hits:
            conflict_count += 1
            conflicting = medicare_strong_hits or medicare_weak_hits
            reasons.append(
                "conflict: also " + conflicting[0].replace("matched ", "") +
                " -- no_formulary sub-signal takes precedence (this line of "
                "business structurally has no Part D/MA drug formulary "
                "regardless of the Medicare-sounding name)"
            )
        if medicaid_hits:
            conflict_count += 1
            reasons.append(
                "conflict: also " + medicaid_hits[0].replace("matched ", "") +
                " -- no_formulary sub-signal takes precedence"
            )

        base = 0.85 + 0.03 * min(total_no_formulary_signals - 1, 3) + 0.02 * min(n_no_formulary_groups - 1, 2)
        confidence = _clamp(base - 0.15 * conflict_count)
        return LobClassification(category="no_formulary", confidence=confidence, reasons=reasons)

    if medicare_strong_hits:
        # A genuine MA/Part D/PDP product signal, with no no_formulary
        # override. If a Medicaid signal is *also* present this is very
        # likely a dual-eligible Medicare-Medicaid Plan (MMP/D-SNP), which
        # still carries its own Part D formulary, so we keep medicare_part_d
        # but note the dual-eligible angle for a human reviewer.
        reasons.extend(medicare_strong_hits)
        conflict_count = 0
        if medicaid_hits:
            conflict_count += 1
            reasons.extend(medicaid_hits)
            reasons.append(
                "note: Medicaid signal also present -- likely a dual-eligible "
                "Medicare-Medicaid plan (D-SNP/MMP); such plans still carry "
                "their own Part D formulary, so medicare_part_d is kept"
            )
        base = 0.9 + 0.03 * min(len(medicare_strong_hits) - 1, 3)
        confidence = _clamp(base - 0.1 * conflict_count)
        return LobClassification(category="medicare_part_d", confidence=confidence, reasons=reasons)

    if medicaid_hits:
        # Explicit Medicaid managed-care signal with no Medicare/no_formulary
        # override: a state Medicaid Preferred Drug List is a different (but
        # related) data source from Part D, so keep it in its own bucket
        # rather than folding it into no_formulary or ambiguous.
        reasons.extend(medicaid_hits)
        base = 0.85 + 0.03 * min(len(medicaid_hits) - 1, 3)
        return LobClassification(category="medicaid_mco", confidence=_clamp(base), reasons=reasons)

    if medicare_weak_hits:
        # Only a bare "Medicare" word matched -- e.g. "Cigna Medicare",
        # "CENTENE MEDICARE", "Affinity Health Plan Medicare". No explicit
        # "Advantage"/"Part D"/"PDP"/"MAPD" qualifier, but also no
        # no_formulary or Medicaid override, so this reads as a real (if
        # loosely named) Medicare product line. Lower confidence than a
        # strong-phrase match.
        reasons.extend(medicare_weak_hits)
        return LobClassification(category="medicare_part_d", confidence=0.6, reasons=reasons)

    # Nothing conclusive either way -- a bare brand with no qualifying
    # signal. Per spec: do NOT guess no_formulary or medicare_part_d here;
    # this needs live domain discovery to resolve.
    return LobClassification(
        category="ambiguous",
        confidence=0.3,
        reasons=["no qualifying signal matched; bare brand/name requires live domain discovery"],
    )
