"""Service area: "not sold here" is not the same answer as "we broke".

At ZIP 10001, 36 payers looked BROKEN. 22 of them were regional plans with no
New York product at all -- nothing was broken, there was simply nothing to
find. Reporting those as discovery failures both slanders working code and
buries the payers that genuinely are broken.

These tests pin the semantics of the service-area field and the distinct exit
path the CLI takes because of it.
"""
from __future__ import annotations

import pytest

import formulary_scraper as scraper
from formularyone.config import Settings
from formularyone.discovery.registry import PayerRecipe, get_registry


def _recipe(**kw) -> PayerRecipe:
    base = dict(payer_id="bcbsm", name="Blue Cross Blue Shield of Michigan",
                domains=["bcbsm.com"], lobs=["medicare_advantage"],
                states=["MI"])
    base.update(kw)
    return PayerRecipe(**base)


# ===========================================================================
# PayerRecipe.serves_state
# ===========================================================================
def test_serves_state_true_inside_the_service_area():
    assert _recipe().serves_state("MI") is True


def test_serves_state_false_outside_the_service_area():
    assert _recipe().serves_state("NY") is False


def test_serves_state_is_case_insensitive_and_ignores_whitespace():
    payer = _recipe()
    assert payer.serves_state("mi") is True
    assert payer.serves_state(" Mi ") is True
    assert payer.serves_state("ny") is False


def test_serves_state_true_for_every_state_when_unset():
    """An empty list means national/unknown -- absence of data must never be
    read as absence of coverage, or an uncurated payer would be skipped."""
    national = _recipe(states=[])
    for state in ("NY", "MI", "CA", "AK", "PR"):
        assert national.serves_state(state) is True


def test_serves_state_true_when_the_state_is_unknown():
    """A ZIP that did not resolve must not exclude anybody."""
    payer = _recipe()
    assert payer.serves_state("") is True
    assert payer.serves_state(None) is True


def test_multi_state_service_area():
    hcsc = _recipe(payer_id="hcsc", name="HCSC",
                   states=["IL", "TX", "NM", "OK", "MT"])
    assert hcsc.serves_state("TX") is True
    assert hcsc.serves_state("MT") is True
    assert hcsc.serves_state("NY") is False
    assert hcsc.service_area() == ["IL", "MT", "NM", "OK", "TX"]


def test_service_area_normalises_and_dedupes():
    messy = _recipe(states=["mi", "MI", " wi ", ""])
    assert messy.service_area() == ["MI", "WI"]


# ===========================================================================
# the real config
# ===========================================================================
def test_payers_yaml_marks_the_obvious_regional_payers():
    registry = get_registry(refresh=True)
    for payer_id, state in (("bcbsm", "MI"), ("floridablue", "FL"),
                            ("bcbsaz", "AZ"), ("viva", "AL"),
                            ("johnshopkins", "MD"), ("bcbsri", "RI")):
        recipe = registry.get(payer_id)
        assert recipe is not None, payer_id
        assert recipe.service_area() == [state], payer_id
        assert recipe.serves_state("NY") is False, payer_id


def test_payers_yaml_leaves_national_payers_unrestricted():
    registry = get_registry(refresh=True)
    for payer_id in ("unitedhealthcare", "humana", "aetna", "cigna", "centene"):
        recipe = registry.get(payer_id)
        assert recipe is not None, payer_id
        assert recipe.service_area() == [], payer_id
        assert recipe.serves_state("NY") is True, payer_id


def test_payers_yaml_multi_state_footprints_are_not_narrowed_to_one():
    registry = get_registry(refresh=True)
    highmark = registry.get("highmark")
    assert highmark.serves_state("PA") is True
    assert highmark.serves_state("NY") is True     # Highmark BCBS WNY
    assert highmark.serves_state("CA") is False


# ===========================================================================
# how the CLI reports it
# ===========================================================================
def test_service_area_note_explains_rather_than_blaming_discovery():
    note = scraper.service_area_note(_recipe(), "NY")
    assert note is not None
    assert "does not sell plans in NY" in note
    assert "Blue Cross Blue Shield of Michigan" in note
    assert "MI" in note                              # says where it DOES sell


def test_service_area_note_is_none_when_the_payer_serves_the_state():
    assert scraper.service_area_note(_recipe(), "MI") is None


def test_service_area_note_is_none_without_a_resolved_state():
    assert scraper.service_area_note(_recipe(), None) is None
    assert scraper.service_area_note(_recipe(), "") is None


def test_service_area_note_is_none_for_a_national_payer():
    assert scraper.service_area_note(_recipe(states=[]), "NY") is None


@pytest.fixture
def offline_settings(tmp_path, monkeypatch):
    s = Settings(
        dsn=f"sqlite:///{tmp_path}/x.db",
        data_dir=tmp_path,
        cache_dir=tmp_path / "cache",
        docs_dir=tmp_path / "documents",
        export_dir=tmp_path / "exports",
        fixtures_dir=tmp_path / "fixtures",
        seed_store_path=tmp_path / "learned_seeds.json",
        offline=True,
    )
    s.ensure_dirs()
    monkeypatch.setattr(scraper, "get_settings", lambda *a, **kw: s)
    return s


def _pin_zip_to(monkeypatch, state: str) -> None:
    monkeypatch.setattr(scraper, "zip_to_geo", lambda fetcher, zip5: {
        "zip": zip5, "city": "New York", "state_code": state,
        "county_fips": "36061", "county_name": "New York"})


def test_regional_payer_out_of_area_is_reported_as_not_offered(
        offline_settings, monkeypatch, capsys, tmp_path):
    """The headline behaviour: a Michigan payer at a New York ZIP exits on the
    not-offered path with its own exit code, and never touches discovery."""
    _pin_zip_to(monkeypatch, "NY")

    rc = scraper.main(["--payer", "Blue Cross Blue Shield of Michigan",
                       "--zip", "10001", "--no-agent", "--yes",
                       "--out", str(tmp_path / "out")])

    assert rc == scraper.EXIT_NOT_OFFERED
    assert rc != 0 and rc != 1, "must be distinguishable from a discovery failure"
    out = capsys.readouterr().out
    assert "does not sell plans in NY" in out
    assert "not a discovery failure" in out
    assert "--ignore-service-area" in out
    # discovery never started
    assert "Finding and verifying formulary documents" not in out


def test_regional_payer_inside_its_area_is_not_blocked(
        offline_settings, monkeypatch, capsys, tmp_path):
    _pin_zip_to(monkeypatch, "MI")
    monkeypatch.setattr(scraper, "load_plan_roster",
                        lambda *a, **kw: ([], ["(stubbed roster)"]))

    rc = scraper.main(["--payer", "Blue Cross Blue Shield of Michigan",
                       "--zip", "48226", "--no-agent", "--no-drugs", "--yes",
                       "--out", str(tmp_path / "out")])

    assert rc != scraper.EXIT_NOT_OFFERED
    out = capsys.readouterr().out
    assert "does not sell plans" not in out


def test_ignore_service_area_overrides_the_block(
        offline_settings, monkeypatch, capsys, tmp_path):
    _pin_zip_to(monkeypatch, "NY")
    monkeypatch.setattr(scraper, "load_plan_roster",
                        lambda *a, **kw: ([], ["(stubbed roster)"]))

    rc = scraper.main(["--payer", "Blue Cross Blue Shield of Michigan",
                       "--zip", "10001", "--no-agent", "--no-drugs", "--yes",
                       "--ignore-service-area",
                       "--out", str(tmp_path / "out")])

    assert rc != scraper.EXIT_NOT_OFFERED
    out = capsys.readouterr().out
    assert "--ignore-service-area" in out and "Searching anyway" in out


def test_national_payer_is_never_blocked(offline_settings, monkeypatch,
                                         capsys, tmp_path):
    _pin_zip_to(monkeypatch, "NY")
    monkeypatch.setattr(scraper, "load_plan_roster",
                        lambda *a, **kw: ([], ["(stubbed roster)"]))

    rc = scraper.main(["--payer", "UnitedHealthcare", "--zip", "10001",
                       "--no-agent", "--no-drugs", "--yes",
                       "--out", str(tmp_path / "out")])

    assert rc != scraper.EXIT_NOT_OFFERED
