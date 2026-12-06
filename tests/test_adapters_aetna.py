"""Aetna adapter tests, against fixtures shaped like the real Aura responses.

Everything here is offline: the Salesforce shop page, the `getPlanList` RPC and
the formulary PDFs are all registered on the Fetcher, exactly as the Humana
adapter tests do it. The Aura payload shape (a `returnValue` that is sometimes
a JSON string, sometimes nested inside another `returnValue`) is modelled on
what Aetna's controller actually returns.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from formularyone.adapters.aetna import (
    AetnaAdapter, code_from_record, credentials_from_html, formulary_url_for,
    records_from, unwrap_return_value,
)
from formularyone.adapters.base import AdapterResult, available_adapters, get_adapter
from formularyone.config import get_settings
from formularyone.http import Fetcher, OfflineError, Response

YEAR = 2026
ZIP = "10001"
FIPS = "36061"
EAGLE_URL = ("https://www.aetna.com/medicare/documents/individual/2026/"
             "formularies/FORM_2026_26010B29zHMO_EN.pdf")
PREMIER_CODE = "26240B99zPPO"

SHOP_HTML = """<!doctype html><html><head><title>Shop</title></head><body>
<script>
  window.$Lightning = {};
  $A.initAsync({"descriptor":"siteforce:communityApp",
    "attributes":{},
    "token":"eyJub25jZSI6IkFCQ0RFRiIsInR5cCI6IkpXVCJ9.aura-token",
    "context":{"fwuid":"HRIzOEJ4RUJJU0lLb0NHUmRvUXcydw","mode":"PROD"}});
</script>
<div id="plan-list"></div>
</body></html>"""


def _records():
    return [
        {"Name": "Aetna Medicare Eagle Plan (PPO)",
         "CalculatedPriceData": {"Contract": "H5521", "PBP": "286",
                                 "MonthlyPremium": "0.00",
                                 "FormularyUrl": EAGLE_URL}},
        {"Name": "Aetna Medicare Premier Plan (HMO)",
         "CalculatedPriceData": {"Contract": "H3312", "PBP": "012",
                                 "MonthlyPremium": "39.00",
                                 "FormularyCode": PREMIER_CODE}},
    ]


def _aura_payload():
    """returnValue nested inside a returnValue, serialised as a JSON string."""
    return {"actions": [{"id": "123;a", "state": "SUCCESS",
                         "returnValue": {"returnValue": json.dumps(_records()),
                                         "cacheable": False}}]}


class _Offline404Fetcher(Fetcher):
    """Offline, but an unregistered URL is a 404 instead of an exception.

    That is what a guessed formulary URL looks like in production: the request
    goes out and Aetna answers "not found".
    """

    def get(self, url, *args, **kwargs):  # noqa: D102
        try:
            return super().get(url, *args, **kwargs)
        except OfflineError:
            return Response(url, url, 404, b"", {"content-type": "text/html"})


@pytest.fixture
def fetcher(tmp_path, monkeypatch):
    monkeypatch.setenv("FORMULARYONE_DATA", str(tmp_path))
    settings = get_settings(refresh=True)
    settings.offline = True
    return _make_fetcher(_Offline404Fetcher, settings, tmp_path)


@pytest.fixture
def strict_fetcher(tmp_path, monkeypatch):
    """Plain Fetcher: an unregistered URL raises, like a dead endpoint."""
    monkeypatch.setenv("FORMULARYONE_DATA", str(tmp_path))
    settings = get_settings(refresh=True)
    settings.offline = True
    return _make_fetcher(Fetcher, settings, tmp_path)


def _make_fetcher(cls, settings, tmp_path):
    f = cls(settings)

    def fixture(url: str, payload, suffix: str = ".json") -> None:
        path = tmp_path / f"fx_{abs(hash(url))}{suffix}"
        if isinstance(payload, bytes):
            path.write_bytes(payload)
        elif isinstance(payload, str):
            path.write_text(payload, encoding="utf-8")
        else:
            path.write_text(json.dumps(payload), encoding="utf-8")
        f.register_fixture(url, str(path))

    f.fixture = fixture  # type: ignore[attr-defined]
    return f


def _adapter(fetcher) -> AetnaAdapter:
    adapter = get_adapter("aetna", fetcher, get_settings())
    assert isinstance(adapter, AetnaAdapter)
    return adapter


def _register_shop_and_aura(fetcher, adapter) -> None:
    fetcher.fixture(adapter.shop_url(YEAR, ZIP, FIPS), SHOP_HTML, ".html")
    fetcher.fixture("https://enrollmedicare.aetna.com/s/sfsites/aura",
                    _aura_payload())


# -- registration and the URL pattern ----------------------------------------

def test_registered():
    assert "aetna" in available_adapters()


def test_formulary_url_for_builds_the_published_pattern():
    """The one URL shape verified live against aetna.com."""
    assert formulary_url_for("26010B29zHMO", 2026) == EAGLE_URL
    assert formulary_url_for(" 26010B29zHMO ", "2026") == EAGLE_URL


# -- the Aura handshake ------------------------------------------------------

def test_token_and_fwuid_are_scraped_from_the_shop_page():
    token, fwuid = credentials_from_html(SHOP_HTML)
    assert token.endswith("aura-token")
    assert fwuid == "HRIzOEJ4RUJJU0lLb0NHUmRvUXcydw"


def test_token_and_fwuid_survive_escaping_and_url_encoding():
    escaped = SHOP_HTML.replace('"', '\\"')
    assert credentials_from_html(escaped)[1] == "HRIzOEJ4RUJJU0lLb0NHUmRvUXcydw"
    encoded = SHOP_HTML.replace('"token"', "%22token%22").replace(
        '"fwuid"', "%22fwuid%22")
    assert credentials_from_html(encoded)[0].endswith("aura-token")


def test_missing_credentials_raise_rather_than_posting_blind():
    with pytest.raises(RuntimeError):
        credentials_from_html("<html><body>Access denied</body></html>")


def test_shop_url_carries_everything_the_plan_list_step_needs(fetcher):
    url = _adapter(fetcher).shop_url(YEAR, ZIP, FIPS)
    for part in ("PlanYear=2026", "ZipCode=10001", "CountyFIPS=36061",
                 "step=PlanList"):
        assert part in url


# -- payload unwrapping (pure) -----------------------------------------------

def test_return_value_is_unwrapped_through_strings_and_nesting():
    payload = {"returnValue": {"returnValue": json.dumps([{"Name": "x"}])}}
    assert unwrap_return_value(payload) == [{"Name": "x"}]
    assert records_from(payload) == [{"Name": "x"}]
    assert records_from({"returnValue": {"plans": [{"Name": "y"}]}}) == [{"Name": "y"}]
    assert records_from(None) == []


def test_plan_code_is_found_wherever_the_record_hides_it():
    assert code_from_record(_records()[1]) == PREMIER_CODE
    assert code_from_record(_records()[0]) is None


# -- strategy 1: the Aura plan list ------------------------------------------

def test_aura_plan_list_yields_plans_and_documents(fetcher):
    adapter = _adapter(fetcher)
    _register_shop_and_aura(fetcher, adapter)
    fetcher.fixture(EAGLE_URL, b"%PDF-1.7 eagle formulary", ".pdf")
    fetcher.fixture(formulary_url_for(PREMIER_CODE, YEAR),
                    b"%PDF-1.7 premier formulary", ".pdf")

    result = adapter.fetch(YEAR, zip5=ZIP, fips=FIPS)

    assert isinstance(result, AdapterResult)
    assert not result.errors, result.errors
    # one row per plan, not one per plan type -- both POSTs hit one endpoint
    assert {p.contract_plan() for p in result.plans} == {"H5521-286", "H3312-012"}

    eagle = next(p for p in result.plans if p.contract_plan() == "H5521-286")
    assert eagle.plan_name == "Aetna Medicare Eagle Plan (PPO)"
    assert eagle.monthly_premium == "$0.00/month"
    assert eagle.formulary_url == EAGLE_URL           # taken from the record
    assert eagle.plan_year == YEAR

    premier = next(p for p in result.plans if p.contract_plan() == "H3312-012")
    # no FormularyUrl in the record: rebuilt from its code, then verified
    assert premier.formulary_url == formulary_url_for(PREMIER_CODE, YEAR)

    docs = result.documents()
    assert {d.url for d in docs} == {EAGLE_URL, formulary_url_for(PREMIER_CODE, YEAR)}
    assert all(d.kind == "comprehensive" for d in docs)
    by_url = {d.url: d for d in docs}
    assert by_url[EAGLE_URL].contract_id == "H5521"
    assert by_url[EAGLE_URL].plan_id == "286"
    assert by_url[EAGLE_URL].plan_name == "Aetna Medicare Eagle Plan (PPO)"


# -- strategy 2: the guessed URL has to prove itself -------------------------

def test_guessed_url_that_404s_is_never_emitted(fetcher):
    adapter = _adapter(fetcher)
    _register_shop_and_aura(fetcher, adapter)
    fetcher.fixture(EAGLE_URL, b"%PDF-1.7 eagle formulary", ".pdf")
    # the Premier plan's constructed URL is NOT registered -> 404

    result = adapter.fetch(YEAR, zip5=ZIP, fips=FIPS)

    urls = {d.url for d in result.docs}
    assert urls == {EAGLE_URL}
    assert formulary_url_for(PREMIER_CODE, YEAR) not in urls
    premier = next(p for p in result.plans if p.contract_plan() == "H3312-012")
    assert premier.formulary_url is None
    assert not result.errors, result.errors      # a 404 guess is not an error


def test_guessed_url_serving_html_is_not_treated_as_a_pdf(fetcher):
    adapter = _adapter(fetcher)
    _register_shop_and_aura(fetcher, adapter)
    fetcher.fixture(EAGLE_URL, b"%PDF-1.7 eagle formulary", ".pdf")
    fetcher.fixture(formulary_url_for(PREMIER_CODE, YEAR),
                    "<html><body>Page not found</body></html>", ".html")

    result = adapter.fetch(YEAR, zip5=ZIP, fips=FIPS)
    assert {d.url for d in result.docs} == {EAGLE_URL}


# -- failure modes -----------------------------------------------------------

def test_dead_endpoint_collects_errors_instead_of_raising(strict_fetcher):
    """Nothing registered at all: the shop page never answers."""
    adapter = _adapter(strict_fetcher)
    result = adapter.fetch(YEAR, zip5=ZIP, fips=FIPS)

    assert isinstance(result, AdapterResult)
    assert result.errors and any("aura handshake" in e for e in result.errors)
    assert result.plans == [] and result.docs == []
    assert result.ok is False


def test_aura_error_state_is_reported_per_plan_type(fetcher):
    adapter = _adapter(fetcher)
    fetcher.fixture(adapter.shop_url(YEAR, ZIP, FIPS), SHOP_HTML, ".html")
    fetcher.fixture("https://enrollmedicare.aetna.com/s/sfsites/aura",
                    {"actions": [{"id": "123;a", "state": "ERROR",
                                  "error": [{"message": "invalid session"}]}]})

    result = adapter.fetch(YEAR, zip5=ZIP, fips=FIPS)
    assert result.plans == [] and result.docs == []
    assert len(result.errors) == 2               # MAPD and PDP, each recorded
    assert all("state=ERROR" in e for e in result.errors)


def test_missing_county_fips_is_a_note_not_a_crash(strict_fetcher):
    """No geo crosswalk is loaded in the test data dir, so nothing resolves."""
    adapter = _adapter(strict_fetcher)
    result = adapter.fetch(YEAR, zip5="99999")
    assert result.notes and "county FIPS" in result.notes[0]
    assert result.plans == [] and result.docs == []


def test_base_signature_still_works(strict_fetcher):
    """`fetch(year, zip5, state)` -- the shape every other adapter has."""
    result = _adapter(strict_fetcher).fetch(YEAR, "99999", "NY")
    assert isinstance(result, AdapterResult)
    assert result.payer_id == "aetna"


def test_county_fips_prefers_the_dominant_county(tmp_path, monkeypatch,
                                                 strict_fetcher):
    from formularyone import geo
    geo_dir = Path(tmp_path) / "geo"
    geo_dir.mkdir(parents=True, exist_ok=True)
    (geo_dir / "zip_county.csv").write_text(
        "zip,county_fips,state,res_ratio\n"
        "10001,36005,NY,0.1\n10001,36061,NY,0.9\n", encoding="utf-8")
    monkeypatch.setattr(geo, "_INDEX", geo.GeoIndex(geo_dir))
    assert _adapter(strict_fetcher).county_fips("10001") == "36061"
