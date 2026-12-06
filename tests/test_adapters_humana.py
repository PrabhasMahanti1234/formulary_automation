"""Humana adapter tests, against fixtures shaped like the real API responses."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from formularyone.adapters.base import AdapterResult, available_adapters, get_adapter
from formularyone.adapters.humana import (HumanaAdapter, _links_from_cell,
                                          contract_plan_from_name)
from formularyone.config import get_settings
from formularyone.http import Fetcher

ASSET = "https://assets.humana.com/is/content/humana"


def _cell(*pairs) -> str:
    return " ".join(f'<a href="{ASSET}/{code}">{label}</a>' for code, label in pairs)


def guide_cell(code: str) -> str:
    """The four links Humana puts in one Drug Guides cell, as real markup."""
    return _cell(
        (f"{code}PDG2680026Cpdf", "Comprehensive - English"),
        (f"{code}SP2680026Cpdf", "Comprehensive - Spanish"),
        (f"{code}PA2680026Cpdf", "Prior Authorization - English"),
        (f"{code}ST2680026Cpdf", "Step Therapy - English"),
    )


GUIDE_CELL = guide_cell("GRP002")


@pytest.fixture
def fetcher(tmp_path, monkeypatch):
    monkeypatch.setenv("FORMULARYONE_DATA", str(tmp_path))
    settings = get_settings(refresh=True)
    settings.offline = True
    f = Fetcher(settings)

    def fixture(url: str, payload) -> None:
        path = tmp_path / f"fx_{abs(hash(url))}.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        f.register_fixture(url, str(path))

    f.fixture = fixture  # type: ignore[attr-defined]
    return f


def _register_all(f, year=2026, state="NY"):
    f.fixture("https://dpgateway.humana.com/getenvironmentData",
              {"data": {"VITE_PLAN_API_PLANS_CLIENT_KEY": "k1",
                        "VITE_PLAN_API_FIPSCODES_CLIENT_KEY": "k2",
                        "VITE_CHANNEL_SOURCE": "DAC"}})
    f.fixture("https://dpgateway.humana.com/activeplanyear?requestor=UDP",
              {"data": [{"year": year}]})
    f.fixture(f"https://dpgateway.humana.com/plans?zipCode=10001&fipsCode=&source=DAC&planYear={year}",
              {"data": {"planBenefits": [
                  {"plan": {"contractNumber": "H5970", "pbpNumber": "031",
                            "segmentId": "000", "name": "Humana Direct Choice H5970-031 (PPO)",
                            "issueStateCode": "36", "productType": "MAPD", "premium": 0},
                   "benefit": {"userFormularyId": "00026123"}},
                  {"plan": {"contractNumber": "H3533", "pbpNumber": "035",
                            "segmentId": "000", "name": "Humana Gold Plus H3533-035 (HMO)",
                            "issueStateCode": "36", "productType": "MAPD", "premium": 22},
                   "benefit": {"userFormularyId": "00026124"}}]}})
    from urllib.parse import quote
    def apim(path, payload):
        f.fixture(f"https://www.humana.com/api/getApimDataService?apiPath={quote(path, safe='/,')}",
                  payload)
    for ptype in ("MAPD", "PDP"):
        apim(f"/api/humanacom/forms/DrugListSearch/GetPlansForMedicare/{ptype}/{year}/{state}",
             {"PlansList": [{"Text": "View all Plans", "Value": "1,2"}]})
    apim(f"/api/humanacom/forms/DrugListSearch/GetPlanDetailsForMedicare/1,2",
         {"PlanDetails": [
             {"cols": [{"cellContent": "Plan", "isHeader": True},
                       {"cellContent": "Name", "isHeader": True},
                       {"cellContent": "Guides", "isHeader": True}]},
             {"cols": [{"cellContent": "1"},
                       {"cellContent": "Humana Direct Choice H5970-031 (PPO)"},
                       {"cellContent": guide_cell("H5970031")}]}]})
    apim(f"/api/humanacom/forms/DrugListSearch/GetGroupDocumentForMedicare/{year}/Group",
         {"GroupDetailList": [
             {"cols": [{"cellContent": "Plan Type", "isHeader": True},
                       {"cellContent": "Drug Guides", "isHeader": True}]},
             {"cols": [{"cellContent": "GRP 02"}, {"cellContent": guide_cell("GRP002")}]},
             {"cols": [{"cellContent": "GRP 03"}, {"cellContent": guide_cell("GRP003")}]}]})


def test_registered():
    assert "humana" in available_adapters()


def test_contract_plan_parsing():
    assert contract_plan_from_name("Humana Gold Plus H3533-035 (HMO)") == ("H3533", "035")
    assert contract_plan_from_name("no ids here") == (None, None)


def test_each_link_classified_by_its_own_anchor_text():
    """One cell holds all four guide types; each must keep its own label."""
    links = _links_from_cell(GUIDE_CELL)
    assert len(links) == 4
    by_url = {url.rsplit("/", 1)[-1]: (kind, lang) for url, kind, lang in links}
    assert by_url["GRP002PDG2680026Cpdf"] == ("comprehensive", "english")
    assert by_url["GRP002SP2680026Cpdf"] == ("comprehensive", "spanish")
    assert by_url["GRP002PA2680026Cpdf"][0] == "prior_auth"
    assert by_url["GRP002ST2680026Cpdf"][0] == "step_therapy"


def test_fetch_returns_plans_and_english_comprehensive_first(fetcher):
    _register_all(fetcher)
    adapter = get_adapter("humana", fetcher, get_settings())
    result = adapter.fetch(2026, zip5="10001")

    assert isinstance(result, AdapterResult)
    assert not result.errors, result.errors
    assert {p.contract_plan() for p in result.plans} == {"H5970-031", "H3533-035"}

    docs = result.documents()
    assert docs[0].kind == "comprehensive" and docs[0].language == "english"
    groups = {d.group for d in docs if d.group}
    assert {"GRP 02", "GRP 03"} <= groups

    # The plan whose contract-PBP matches a guide row gets the real PDF, not
    # the rxcalculator UI link.
    direct = next(p for p in result.plans if p.contract_plan() == "H5970-031")
    assert direct.formulary_url.startswith(ASSET), direct.formulary_url
    assert "H5970031PDG" in direct.formulary_url
    # The other plan has no matching guide row, so it keeps the UI pointer.
    gold = next(p for p in result.plans if p.contract_plan() == "H3533-035")
    assert "rxcalculator" in (gold.formulary_url or "")


def test_errors_are_collected_not_raised(fetcher):
    """A dead endpoint degrades to a recorded error, never an exception."""
    adapter = get_adapter("humana", fetcher, get_settings())
    result = adapter.fetch(2026, zip5="10001", state="NY")
    assert result.errors
    assert result.plans == [] and result.docs == []


def test_unknown_payer_has_no_adapter(fetcher):
    assert get_adapter("some-regional-plan", fetcher, get_settings()) is None
