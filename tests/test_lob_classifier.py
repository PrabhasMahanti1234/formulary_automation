"""Tests for formularyone.lob_classifier.

The classifier decides, offline and from name text alone, whether a raw
payer/carrier name from config/payer_master_list_raw.txt is worth pursuing
for Medicare Part D / MA formulary discovery at all. These tests exercise:

1. A large parametrized sample of real names from the master list, across
   all four categories, including the adversarial cases called out in the
   design spec (dental overriding "Medicare Advantage" in the name, etc).
2. Edge cases: empty/whitespace input, unicode/punctuation-heavy names,
   very long names, and case-insensitivity.
3. A meta-test over every line of the actual master list file, asserting it
   never raises and that the resulting distribution is roughly sane.
4. Dataclass invariants: frozen/immutable, category always in CATEGORIES.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

from formularyone.lob_classifier import (
    CATEGORIES,
    LobClassification,
    classify_payer_name,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
MASTER_LIST_PATH = REPO_ROOT / "config" / "payer_master_list_raw.txt"


# ---------------------------------------------------------------------------
# 1. Large parametrized sample of real names, covering every category.
# ---------------------------------------------------------------------------

# fmt: off
DENTAL_CASES = [
    "AARP Dental",
    "Aetna Dental",
    "Aetna Dmo",
    "AFLAC - Dental",
    "Alameda Alliance Dental",
    "All Smiles Community Oral Health",
    "Altus Dental",
    "American Medical Security (AMS) Dental",
    "Avesis Dental",
    "CIGNA Dental",
    "Cigna Dental (HMO)",
    "Cigna (DHMO) Dental",
    "Delta Dental of California",
    "Delta Dental of Texas (DDIC)",
    "Delta Dental of New York",
    "DeltaCare USA - Claims",
    "Deltacare USA / PMI - Encounters",
    "Dentaquest (Commercial)",
    "Dentaquest (Government)",
    "Humana Dental",
    "Aultcare Dental",
    "Golden West Dental",
    "Guardian Life Insurance Company of America Dental",  # dental wins over "life insurance"
    "Alabama Medicaid Dental",  # dental wins over Medicaid (carve-out, not the MCO itself)
    "Colorado Medicaid Dental",
    "Idaho Medicaid Dental",
]

VISION_CASES = [
    "Davis Vision BO",
    "EYEMED CLAIMS BO",
    "Eyefinity-BO",
    "Eye Quest-BO",
    "IEHP VISION-BO",
    "Avesis Vision BO",
]

MEDICARE_SUPPLEMENT_CASES = [
    "ACE Property and Casualty Medicare Supplement",
    "AFLAC - Medicare Supplemental",
    "American Network Ins. Medicare Supplement",
    "American Retirement Life Insurance Company Medicare Supplement",
    "Central Reserve Life Insurance Company Medicare Supplement",
    "Continental General Insurance Company Medicare Supplement",
    "Great American Life Assurance Company Medicare Supplement",
    "Great American Life Insurance Company Medicare Supplement",
    "American Family Insurance Group - Medicare Supplemental and PPO Policies",
    "Aetna Senior Supplemental",
    "Arise Health Plan Medicare Select Policy",
    "CSA Fraternal Live Medicare Supplement",
]

WORKERS_COMP_CASES = [
    "ESIS CENTRAL WC CLAIMS",
    "FIRST COMP INSURANCE",
    "COMPWEST",
]

LIFE_INSURANCE_CASES = [
    "All Savers Life Insurance",
    "American General Life and Accident",
    "American Income Life Ins.Co.",
    "American National Life Insurance Company of Texas",
    "Americo Financial Life Annuity (Great Southern Life)",
    "Bankers Fidelity Life Insurance Company",
    "CATHOLIC LIFE INSURANCE",
    "CMFG Life Insurance",
    "Country Life Insurance Company",
    "CSI Life Insurance Company",
    "Elips Life Insurance Company",
    "Erie Family Life Insurance Company",
    "Globe Life Accident Ins Co",
    "Heartland National Life Ins Co",
    "Ideal Life Insurance",
    "CENTRAL RESERVE LIFE INSURANCE COMPANY",
    "CENTRAL STATES HEALTH AND LIFE (TEAMCARE)",
    "Central States Health & Life Co. of Omaha",
]

NONHEALTH_FINANCIAL_CASES = [
    "CHURCH MUTUAL INSURANCE CO",
    "CATHOLIC UNITED FINANCIAL",
    "Greek Catholic Union of the USA",
    "CONSOLIDATED ASSOCIATES RAILROAD",
]

TPA_ADMIN_CASES = [
    "Administrative Concepts",
    "Administrative Services Inc",
    "Administrative Services Only (ASO)",
    "Aetna Retiree Medical Plan - Administrator",
    "Aetna Signature Administrators",
    "AmeriHealth Administrators",
    "American Insurance Administrators",
    "Avalon Administrative Services",
    "Carefirst Administrators",
    "Claims Management Service Inc",
    "Cooperative Benefit Administrators (CBA)",
    "Covenant Administrators (TPA)",
    "Diversified Administration Corp",
    "FCE Benefit Administrators",
    "Independence Administrators",
    "Insurers Administrative Corporation (IAC)",
    "INTEGRA Administrative Group",
    "Key Benefit Administrators (KBA)",
    "GALLAGHER BASSETT",
    "CORVEL CORPORATION",
    "HealthScope",
    "Ameriben",
    "EBMS",
    "Auxiant",
    "HealthEZ",
    "Boon Group",
    "Boon-Chapman Benefit Admin",
]

BEHAVIORAL_HEALTH_CASES = [
    "Cenpatico Behavioral Health",
    "Cenpatico Behavioral Health Texas",
    "CARELON BEHAVIORAL HEALTH",
    "Behavioral Health Systems, Inc.",
    "Compsych",
    "Integrated Mental Health Services",
]

PROVIDER_GROUP_CASES = [
    "ACCESS IPA BO",
    "CENTER IPA",
    "EHS MEDICAL GROUP IPA",
    "FUTURE CARE MEDICAL ASSOCIATES IPA",
    "GLOBAL CARE MEDICAL GROUP",
    "HANKOOK IPA",
    "HEALTH CARE LA IPA",
    "Katy Medical Group",
    "Cook Medical Group",
    "Childrens Mercy PCN",
    "FIRST CHOICE HEALTH NETWORK",
    "INDIANA PRO HEALTH NETWORK",
    "COASTAL COMMUNITIES PHYSICIAN NTWRK",
    "HEALTHCARE PARTNERS/HERITAGE",
]

NEMT_CASES = [
    "BLUERIDE NON-EMERG TRANSPORTATION",
    "BCBSMN BLUE PLUS MEDICAID NON-EMERG TRANSPORTATION",
]

ALIAS_SYSTEM_CASES = [
    "Blue Shield of CA - Pending Eligibility",
    "Blue Shield of CA - Real time",
    "CalOptima Pending Eligibility",
    "Capitol Administrators - EDI",
    "Care N Care-EDI",
    "Care1st of California-EDI",
    "Brand New Day-EDI",
    "AMERIGROUP (CLAIMS)",
    "Central Health Plan Pending",
    "Community Health Group Pending",
]

VA_TRICARE_CASES = [
    "CHAMP VA",
    "CHAMPVA/Spina Bifida/Children of Women Vietnam Vets",
]

BO_ALIAS_CASES = [
    "ADOC aka ADVANCED DOCTORS OF ORANGE COUNTY BO",
    "ADVANCED MEDICAL DOCTORS OF CA BO",
    "Adavanced Primary Care Network BO",
    "Advantica BO",
    "AHMC HEALTHCARE BO",
    "Affinity BO",
    "Alicare Multiplan-BO",
    "ALTAMED HEALTH SERVICES-BO",
    "AMERICAN PROGRESSIVE LIFE & HLTH INS COMPANY OF NY_adv_BO",
    "Angeles IPA-BO",
    "ARCADIAN HEALTH PLAN, INC._BO",
    "AVESIS INCORPORATED BO",
    "Care1st of California - BO",
    "CBCA Administrators-BO",
    "CNIC-BO",
    "COMMUNITY INSURANCE COMPANY_BO",
    "Delaware MAP-BO",
    "Easy Choice Health Plan-BO",
    "Envolve BO",
    "Exclusive Care Health Plan BO",
    "FCS01-BO",
    "Friday Health Plan BO",
    "Guardian-BO",
    "Health Choice of Michigan BO",
    "HealthPlus-BO",
    "HOP-BO",
    "IMG_BO",
    "ITASCA MEDICAL CARE-ADV-BO",
    "KEENAN & ASSOCIATES BO",
    "KERN HEALTH SYSTEMS BO",
]

ALL_NO_FORMULARY_CASES = (
    DENTAL_CASES
    + VISION_CASES
    + MEDICARE_SUPPLEMENT_CASES
    + WORKERS_COMP_CASES
    + LIFE_INSURANCE_CASES
    + NONHEALTH_FINANCIAL_CASES
    + TPA_ADMIN_CASES
    + BEHAVIORAL_HEALTH_CASES
    + PROVIDER_GROUP_CASES
    + NEMT_CASES
    + ALIAS_SYSTEM_CASES
    + VA_TRICARE_CASES
    + BO_ALIAS_CASES
)

MEDICAID_MCO_CASES = [
    "Alabama Medicaid",
    "Alaska Medicaid",
    "Arkansas Medicaid",
    "California Medicaid (Medi-Cal)",
    "Colorado Medicaid",
    "Connecticut Medicaid",
    "Delaware Medicaid",
    "District of Columbia Medicaid",
    "Hawaii Medicaid",
    "Idaho Medicaid",
    "Illinois Medicaid",
    "Indiana Medicaid",
    "Iowa Medicaid",
    "Kentucky Medicaid",
    "AmeriChoice of New Jersey (Medicaid)",
    "ANTHEM MEDICAID NEVADA",
    "ANTHEM BCBS - OHIO MEDICAID PLANS",
    "BCBSMN BLUE PLUS MEDICAID",
    "BCBS Texas Medicaid STAR CHIP",
    "BCBS TEXAS MEDICAID STAR Kids",
    "AETNA BETTER HEALTH (TX) CHIP",
    "CARESOURCE MEDICAID KENTUCKY",
    "CHRISTUS Health Plan Medicaid",
    "Coventry Health Care Carelink Medicaid",
    "Diamond Plan (Maryland Medicaid)",
    "HIGHMARK WHOLECARE (MEDICAID)",
    "HUMANA - HEALTHY HORIZONS (OHIO MEDICAID)",
    "COVENTRYCARES",
    "CoventryCares of Michigan",
    "CoventryCares of West Virginia",
    "Delware Medical Assistance Program",  # state's own name for its Medicaid program
    "Ambetter",
    "AMBETTER",
    "Ambetter of Arkansas",
]

MEDICARE_PART_D_CASES = [
    "AARP Medicare Plans",
    "Advantage by Bridgeway Health Solutions",
    "Advantage by Buckeye Community Health Plan",
    "Advantage by Managed Health Services",
    "Advantage by Superior HealthPlan",
    "Affinity Health Plan Medicare",
    "American Health Medicare",
    "Banner Medicare Advantage Plus PPO (BMAP)",
    "BCBS LA Medicare Advantage",
    "BC ILLINOIS MEDICARE ADVANTAGE",
    "BC MONTANA MEDICARE ADVANTAGE",
    "BC NEW MEXICO MEDICARE ADVANTAGE",
    "BC OKLAHOMA MEDICARE ADVANTAGE",
    "BlueCross Medicare Advantage",
    "BLUE MEDICARE ADVANTAGE",
    "Bright Health Medicare Advantage",
    "CARESOURCE MEDICARE ADVANTAGE KENTUCKY",
    "CENTENE MEDICARE",
    "Cigna Medicare",
    "Cigna Medicare (AZ)",
    "Community HealthFirst Medicare (CHF Medicare Advantage)",
    "Coventry Advantra Freedom - CHC Texas",
    "COVENTRY ADVANTRA SAVINGS",
    "Coventry Health Care Carelink (Advantra)",
    "FREEDOM BLUE MEDICARE ADANTAGE INSTITUTIONAL - SENIOR HEALTH COMPANY",
    "FREEDOM BLUE MEDICARE ADANTAGE PROFESSIONAL - SENIOR HEALTH COMPANY",
    "GATEWAY HEALTH PLAN MEDICARE ASSURED",
    "Gateway Health Plan- Medicare Assured(PA)",
    "HealthAmerica And HealthAssurance Advantra",
    "Iowa Health Advantage (American Health Medicare)",
]

AMBIGUOUS_CASES = [
    "Aetna",
    "Humana",
    "Cigna",
    "Anthem",
    "AdventHealth",
    "Fallon Health",
    "GEHA",
    "CHARTIS",
    "Alignment Health",
    "BlueCross BlueShield",
    "Kaiser Permanente",
    "Curative",
    "Centivo",
]
# fmt: on


@pytest.mark.parametrize("name", ALL_NO_FORMULARY_CASES)
def test_no_formulary_cases(name):
    result = classify_payer_name(name)
    assert result.category == "no_formulary", (
        f"{name!r} classified as {result.category!r}, reasons={result.reasons}"
    )
    assert result.reasons
    assert 0.0 < result.confidence <= 1.0


@pytest.mark.parametrize("name", MEDICAID_MCO_CASES)
def test_medicaid_mco_cases(name):
    result = classify_payer_name(name)
    assert result.category == "medicaid_mco", (
        f"{name!r} classified as {result.category!r}, reasons={result.reasons}"
    )
    assert result.reasons


@pytest.mark.parametrize("name", MEDICARE_PART_D_CASES)
def test_medicare_part_d_cases(name):
    result = classify_payer_name(name)
    assert result.category == "medicare_part_d", (
        f"{name!r} classified as {result.category!r}, reasons={result.reasons}"
    )
    assert result.reasons


@pytest.mark.parametrize("name", AMBIGUOUS_CASES)
def test_ambiguous_cases(name):
    result = classify_payer_name(name)
    assert result.category == "ambiguous", (
        f"{name!r} classified as {result.category!r}, reasons={result.reasons}"
    )


def test_case_count_is_at_least_80():
    total = (
        len(ALL_NO_FORMULARY_CASES)
        + len(MEDICAID_MCO_CASES)
        + len(MEDICARE_PART_D_CASES)
        + len(AMBIGUOUS_CASES)
    )
    assert total >= 80, f"only {total} individually-asserted cases, need >= 80"


# ---------------------------------------------------------------------------
# 2. Tricky / adversarial cases called out explicitly in the design spec.
# ---------------------------------------------------------------------------

def test_aetna_medicare_dental_is_dental_not_medicare():
    # "Medicare" appears in the name, but this is Aetna's DENTAL product --
    # dental plans never carry a Part D drug formulary, so dental wins.
    result = classify_payer_name("Aetna Medicare Dental")
    assert result.category == "no_formulary"
    assert any("dental" in r.lower() for r in result.reasons)
    # The conflicting Medicare signal should still be visible in reasons.
    assert any("medicare" in r.lower() for r in result.reasons)


def test_aflac_medicare_supplemental_is_no_formulary():
    # Medicare SUPPLEMENT (Medigap) explicitly excludes Part D drug coverage
    # by law -- this is a hard no_formulary signal despite the word Medicare.
    result = classify_payer_name("AFLAC - Medicare Supplemental")
    assert result.category == "no_formulary"


def test_care1st_medicare_advantage_dental_is_still_dental():
    # Even with "Medicare Advantage" spelled out in full, this is Care1st's
    # DENTAL benefit rider -- it has no Rx formulary of its own regardless of
    # which MA product it rides alongside. Dental (the more specific, safer
    # signal for "no formulary exists") wins over the Medicare Advantage
    # phrase.
    result = classify_payer_name("Care1st Health Plan Medicare Advantage Dental")
    assert result.category == "no_formulary"
    assert any("dental" in r.lower() for r in result.reasons)


def test_ar_medicare_advantage_dental_dental_still_wins():
    result = classify_payer_name("AR Medicare Advantage Dental")
    assert result.category == "no_formulary"
    assert any("dental" in r.lower() for r in result.reasons)


def test_adoc_bo_alias_is_no_formulary():
    result = classify_payer_name("ADOC aka ADVANCED DOCTORS OF ORANGE COUNTY BO")
    assert result.category == "no_formulary"
    assert any("bo" in r.lower() or "back-office" in r.lower() for r in result.reasons)


def test_bcbs_texas_medicaid_star_kids_is_medicaid():
    result = classify_payer_name("BCBS TEXAS MEDICAID STAR Kids")
    assert result.category == "medicaid_mco"


def test_bare_aetna_is_ambiguous():
    result = classify_payer_name("Aetna")
    assert result.category == "ambiguous"


def test_bare_humana_is_ambiguous():
    result = classify_payer_name("Humana")
    assert result.category == "ambiguous"


def test_ambetter_is_medicaid_or_ambiguous():
    # Ambetter is Centene's ACA marketplace brand -- definitely NOT a
    # Medicare Part D/MA product. The spec leaves the exact bucket to
    # judgment between medicaid_mco and ambiguous. We classify it as
    # medicaid_mco: Centene files and administers Ambetter alongside its
    # state Medicaid book, and (unlike a truly bare brand name) we have a
    # definite, non-Medicare signal here -- so "ambiguous" (which implies
    # "needs live discovery to find out") undersells what we already know.
    result = classify_payer_name("AMBETTER")
    assert result.category in ("medicaid_mco", "ambiguous")


def test_centene_medicare_is_medicare_part_d():
    result = classify_payer_name("CENTENE MEDICARE")
    assert result.category == "medicare_part_d"


def test_cenpatico_behavioral_health_is_no_formulary():
    result = classify_payer_name("Cenpatico Behavioral Health")
    assert result.category == "no_formulary"


def test_geha_is_ambiguous():
    # Federal employee health plan; no LOB-qualifying signal in the bare name.
    result = classify_payer_name("GEHA")
    assert result.category == "ambiguous"


def test_champva_is_no_formulary():
    # CHAMPVA is a VA program for dependents of veterans -- a completely
    # separate federal health system from Medicare, never a Part D/MA plan.
    result = classify_payer_name("CHAMP VA")
    assert result.category == "no_formulary"
    result2 = classify_payer_name("CHAMPVA/Spina Bifida/Children of Women Vietnam Vets")
    assert result2.category == "no_formulary"


@pytest.mark.parametrize(
    "name",
    [
        "Delta Dental of Alabama (DDIC)",
        "Delta Dental of California",
        "Delta Dental of Texas (DDIC)",
        "Delta Dental of New York",
        "Delta Dental of Wisconsin",
        "Delta Dental of Wyoming",
    ],
)
def test_delta_dental_of_x_is_no_formulary(name):
    result = classify_payer_name(name)
    assert result.category == "no_formulary"


def test_alignment_health_is_ambiguous():
    # Alignment Health is, in the real world, a known MA-only insurer -- but
    # the bare name carries no explicit Medicare/product qualifier, and we
    # deliberately do not maintain a giant proprietary brand list for every
    # known MA-only carrier (that's exactly the kind of guess the spec asks
    # us to avoid). Treated as ambiguous pending live domain discovery.
    result = classify_payer_name("Alignment Health")
    assert result.category == "ambiguous"


def test_dual_eligible_plan_still_classified_medicare_part_d():
    # A Medicare-Medicaid dual-eligible plan (MMAI/MMP/D-SNP) still has its
    # own Part D formulary -- so a name carrying BOTH signals should resolve
    # to medicare_part_d, with the Medicaid angle noted as a conflict/aside.
    result = classify_payer_name("Blue Cross Community MMAI (Medicare-Medicaid Plan)")
    assert result.category == "medicare_part_d"
    assert any("medicaid" in r.lower() for r in result.reasons)


def test_advantage_by_pattern_is_medicare_part_d():
    # Centene's "Advantage by <state Medicaid plan>" branding is a D-SNP
    # (dual-eligible Medicare Advantage) product line with its own Part D
    # formulary, even though the base plan name is a Medicaid MCO.
    for name in [
        "Advantage by Bridgeway Health Solutions",
        "Advantage by Buckeye Community Health Plan",
        "Advantage by Superior HealthPlan",
    ]:
        result = classify_payer_name(name)
        assert result.category == "medicare_part_d", name


# ---------------------------------------------------------------------------
# 3. Edge cases.
# ---------------------------------------------------------------------------

def test_empty_string_is_ambiguous_low_confidence():
    result = classify_payer_name("")
    assert result.category == "ambiguous"
    assert result.confidence == 0.0


def test_whitespace_only_is_ambiguous_low_confidence():
    result = classify_payer_name("   \t\n  ")
    assert result.category == "ambiguous"
    assert result.confidence == 0.0


def test_unicode_and_punctuation_heavy_name_does_not_raise():
    name = "Blue Shield of Ñew Yörk – Déjà Vu Plan™ (医疗保险) *** !!! ???"
    result = classify_payer_name(name)
    assert result.category in CATEGORIES


def test_extremely_long_name_does_not_raise():
    name = "Aetna Medicare Advantage " + ("Supplemental Rider " * 2000) + "Dental"
    result = classify_payer_name(name)
    assert result.category in CATEGORIES
    # The dental keyword is still present at the end and should still match.
    assert result.category == "no_formulary"


def test_case_insensitivity_dental():
    variants = [
        "Aetna Dental",
        "AETNA DENTAL",
        "aetna dental",
        "AeTnA dEnTaL",
    ]
    results = [classify_payer_name(v).category for v in variants]
    assert len(set(results)) == 1
    assert results[0] == "no_formulary"


def test_case_insensitivity_medicaid():
    variants = ["Alabama Medicaid", "ALABAMA MEDICAID", "alabama medicaid"]
    results = [classify_payer_name(v).category for v in variants]
    assert len(set(results)) == 1
    assert results[0] == "medicaid_mco"


def test_case_insensitivity_medicare_part_d():
    variants = [
        "CENTENE MEDICARE",
        "Centene Medicare",
        "centene medicare",
    ]
    results = [classify_payer_name(v).category for v in variants]
    assert len(set(results)) == 1
    assert results[0] == "medicare_part_d"


def test_case_insensitivity_ambiguous():
    variants = ["Aetna", "AETNA", "aetna"]
    results = [classify_payer_name(v).category for v in variants]
    assert len(set(results)) == 1
    assert results[0] == "ambiguous"


def test_none_name_treated_as_empty():
    # The declared type is `str`, but defensively handle a stray None rather
    # than raising, since this is meant to run unattended over ~600 rows of
    # messy real-world data.
    result = classify_payer_name(None)  # type: ignore[arg-type]
    assert result.category == "ambiguous"


def test_parent_org_contributes_signal():
    # A bare product name with no signal of its own, but a parent_org that
    # clearly names a dental line, should be caught via the combined scan.
    result = classify_payer_name("Premier Choice Plan", parent_org="Delta Dental of Ohio")
    assert result.category == "no_formulary"


# ---------------------------------------------------------------------------
# 4. Meta-test over the entire real master list.
# ---------------------------------------------------------------------------

def _load_master_list_lines():
    assert MASTER_LIST_PATH.exists(), f"master list not found at {MASTER_LIST_PATH}"
    with MASTER_LIST_PATH.open(encoding="utf-8") as f:
        return [line.strip() for line in f if line.strip()]


def test_classify_every_line_of_master_list_without_raising():
    lines = _load_master_list_lines()
    assert len(lines) > 500, "sanity check: master list should have ~600-1000 rows"

    counts = {c: 0 for c in CATEGORIES}
    for line in lines:
        result = classify_payer_name(line)
        assert isinstance(result, LobClassification)
        assert result.category in CATEGORIES
        assert 0.0 <= result.confidence <= 1.0
        counts[result.category] += 1

    print(f"\nLoB classification distribution over {len(lines)} master-list rows:")
    for cat in CATEGORIES:
        print(f"  {cat:18s}: {counts[cat]}")

    # Rough sanity bounds on the distribution -- this list is overwhelmingly
    # NOT Medicare Part D/MA plans, so no_formulary should heavily outnumber
    # medicare_part_d, and every category we expect to see real hits in
    # should have at least a handful of them.
    assert counts["no_formulary"] > counts["medicare_part_d"]
    assert counts["no_formulary"] > counts["medicaid_mco"]
    assert counts["no_formulary"] > len(lines) * 0.25
    assert counts["medicare_part_d"] > 0
    assert counts["medicaid_mco"] > 0
    assert counts["ambiguous"] > 0
    # Every row must fall in exactly one of the four known categories.
    assert sum(counts.values()) == len(lines)


# ---------------------------------------------------------------------------
# 5. Dataclass invariants.
# ---------------------------------------------------------------------------

def test_categories_tuple_contents():
    assert CATEGORIES == (
        "medicare_part_d",
        "medicaid_mco",
        "no_formulary",
        "ambiguous",
    )


def test_lob_classification_is_frozen():
    result = classify_payer_name("Aetna Dental")
    assert dataclasses.is_dataclass(result)
    with pytest.raises(dataclasses.FrozenInstanceError):
        result.category = "medicare_part_d"  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        result.confidence = 0.99  # type: ignore[misc]


@pytest.mark.parametrize(
    "name",
    [
        "Aetna Dental",
        "Alabama Medicaid",
        "CENTENE MEDICARE",
        "Aetna",
        "",
        "Some Completely Unrecognized Brand Name LLC",
    ],
)
def test_category_always_in_categories(name):
    result = classify_payer_name(name)
    assert result.category in CATEGORIES
