"""Tests for formularyone.domain_resolver -- fully offline.

candidate_domains is pure/offline by construction. resolve_domain is exercised
here only with fake verify/search callables (plain lambdas / dict lookups) --
no real network I/O, no mocking of network libraries required.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from formularyone.domain_resolver import (
    DomainResolution,
    candidate_domains,
    resolve_domain,
)

MASTER_LIST = Path(__file__).resolve().parent.parent / "config" / "payer_master_list_raw.txt"


# ---------------------------------------------------------------------------
# candidate_domains
# ---------------------------------------------------------------------------

def test_simple_brand_name():
    candidates = candidate_domains("Aetna")
    assert candidates
    assert candidates[0] == "aetna.com"


def test_multiword_brand_with_real_product_distinguisher():
    candidates = candidate_domains("Aetna Better Health")
    assert "aetnabetterhealth.com" in candidates


def test_multiword_brand_with_state_in_parens():
    candidates = candidate_domains("Aetna Better Health (TX)")
    assert "aetnabetterhealth.com" in candidates
    # a state-qualified variant should also be present somewhere
    assert any("tx" in c for c in candidates)


def test_corporate_suffix_and_parenthetical_state():
    candidates = candidate_domains("Capital Blue Cross (Pennsylvania)")
    assert "capitalbluecross.com" in candidates
    # state-qualified variant also present
    assert any("pennsylvania" in c for c in candidates)


def test_acronym_candidate_for_name_known_by_initialism():
    candidates = candidate_domains("Capital District Physicians Health Plan")
    assert "cdphp.com" in candidates


def test_plan_type_qualifier_is_stripped():
    candidates = candidate_domains("Blue Cross Blue Shield of Alabama Dental")
    assert candidates
    assert any("dental" not in c for c in candidates)


def test_empty_string_returns_empty_list():
    assert candidate_domains("") == []


def test_punctuation_only_returns_empty_list():
    assert candidate_domains("***--- ...") == []
    assert candidate_domains("   ") == []
    assert candidate_domains("!!! ### %%%") == []


def test_never_raises_on_none_or_non_string():
    assert candidate_domains(None) == []  # type: ignore[arg-type]
    assert candidate_domains(123) == []  # type: ignore[arg-type]


def test_never_raises_on_unicode_input():
    candidates = candidate_domains("Café Santé Régionale Ünïcödé")
    assert isinstance(candidates, list)


def test_no_scheme_or_trailing_slash_in_any_candidate():
    for name in ["Aetna", "Aetna Better Health (TX)", "Capital Blue Cross (Pennsylvania)"]:
        for c in candidate_domains(name):
            assert not c.startswith("http://")
            assert not c.startswith("https://")
            assert not c.endswith("/")
            assert c == c.lower()


def test_deduplicated_candidates():
    for name in ["Aetna", "Blue Cross Blue Shield of Alabama Dental"]:
        candidates = candidate_domains(name)
        assert len(candidates) == len(set(candidates))


def test_corporate_suffixes_stripped():
    candidates = candidate_domains("Administrative Services Inc")
    assert candidates
    assert "administrativeservicesinc.com" not in candidates
    assert candidates[0] == "administrativeservices.com"


def test_of_state_pattern():
    candidates = candidate_domains("Blue Cross Blue Shield of Alabama")
    assert "bluecrossblueshieldofalabama.com" in candidates or any(
        "alabama" in c for c in candidates
    )
    # unqualified variant should also exist
    assert any(c.startswith("bluecrossblueshield") for c in candidates)


def test_llc_and_dba_style_name():
    candidates = candidate_domains("Acclaim Inc")
    assert candidates
    assert candidates[0] == "acclaim.com"


def test_dental_vision_qualifiers_stripped_from_top_guess():
    candidates = candidate_domains("Aetna Dental")
    assert candidates[0] == "aetna.com"
    candidates2 = candidate_domains("AARP Dental")
    assert candidates2[0] == "aarp.com"


def test_parent_org_used_as_lower_ranked_fallback():
    candidates = candidate_domains("Some Obscure Sub Plan", parent_org="Aetna")
    assert "aetna.com" in candidates
    # parent_org fallback should not outrank the primary guess
    assert candidates.index("aetna.com") > 0


# ---------------------------------------------------------------------------
# resolve_domain
# ---------------------------------------------------------------------------

def test_resolve_first_candidate_verifies():
    result = resolve_domain("Aetna", verify=lambda d: d == "aetna.com")
    assert result.method == "guess_verified"
    assert result.domain == "aetna.com"
    assert result.confidence >= 0.9
    assert "aetna.com" in result.candidates_tried


def test_resolve_later_candidate_verifies_lower_confidence_than_first():
    # first candidate does not verify, a later one does
    candidates = candidate_domains("Aetna Better Health (TX)")
    assert len(candidates) >= 2
    second = candidates[1]
    result = resolve_domain(
        "Aetna Better Health (TX)", verify=lambda d: d == second
    )
    assert result.method == "guess_verified"
    assert result.domain == second

    result_first = resolve_domain(
        "Aetna Better Health (TX)", verify=lambda d: d == candidates[0]
    )
    assert result_first.confidence >= result.confidence


def test_resolve_falls_back_to_search_when_nothing_verifies():
    result = resolve_domain(
        "Some Totally Obscure Payer Name",
        verify=lambda d: False,
        search=lambda name: "obscurepayer.com",
    )
    assert result.method == "search"
    assert result.domain == "obscurepayer.com"
    assert 0.0 < result.confidence < 1.0


def test_resolve_falls_back_to_guess_unverified_when_verify_and_search_both_fail():
    result = resolve_domain(
        "Some Totally Obscure Payer Name",
        verify=lambda d: False,
        search=lambda name: None,
    )
    assert result.method == "guess_unverified"
    assert result.confidence <= 0.3
    assert result.domain == candidate_domains("Some Totally Obscure Payer Name")[0]


def test_resolve_with_no_verify_and_no_search_falls_back_to_top_guess():
    result = resolve_domain("Aetna")
    assert result.method == "guess_unverified"
    assert result.domain == "aetna.com"
    assert result.confidence <= 0.3


def test_resolve_with_no_viable_candidates_never_raises():
    result = resolve_domain(
        "***--- ...",
        verify=lambda d: True,  # should never be called
        search=lambda name: "shouldnotbeused.com",  # should never be called
    )
    assert result.domain is None
    assert result.method is None
    assert result.confidence == 0.0
    assert result.candidates_tried == []


def test_verify_never_called_when_no_candidates():
    calls = []

    def verify(d):
        calls.append(d)
        return False

    resolve_domain("!!! ### %%%", verify=verify)
    assert calls == []


def test_candidates_tried_reflects_full_list_regardless_of_where_verification_stopped():
    candidates = candidate_domains("Aetna Better Health (TX)")
    assert len(candidates) >= 2
    # verify succeeds on the very first candidate -- verification stops early
    result = resolve_domain(
        "Aetna Better Health (TX)", verify=lambda d: d == candidates[0]
    )
    assert result.candidates_tried == candidates


def test_search_not_called_when_verify_succeeds():
    search_calls = []

    def search(name):
        search_calls.append(name)
        return "shouldnotbeused.com"

    result = resolve_domain("Aetna", verify=lambda d: d == "aetna.com", search=search)
    assert result.method == "guess_verified"
    assert search_calls == []


def test_resolve_never_raises_on_none_or_garbage_input():
    result = resolve_domain(None)  # type: ignore[arg-type]
    assert result.domain is None
    assert result.method is None
    assert result.confidence == 0.0


# ---------------------------------------------------------------------------
# Meta-test: every line of the real master payer list
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not MASTER_LIST.exists(), reason="master payer list not present")
def test_candidate_domains_handles_every_master_list_line_without_raising():
    lines = MASTER_LIST.read_text(encoding="utf-8").splitlines()
    assert lines, "master list should not be empty"
    non_empty_inputs_with_no_candidates = []
    for line in lines:
        # must never raise
        candidates = candidate_domains(line)
        assert isinstance(candidates, list)
        for c in candidates:
            assert isinstance(c, str)
            assert c == c.lower()
            assert not c.startswith("http")
            assert not c.endswith("/")
        if line.strip() and not candidates:
            non_empty_inputs_with_no_candidates.append(line)
    # Every non-empty line should produce at least one candidate, unless it
    # carries no alphanumeric signal at all (pure punctuation/whitespace).
    import re as _re

    for line in non_empty_inputs_with_no_candidates:
        assert not _re.search(r"[a-zA-Z0-9]", line), (
            f"expected a candidate for line with alnum signal: {line!r}"
        )
