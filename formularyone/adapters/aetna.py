"""Aetna adapter -- the Salesforce Aura endpoint behind enrollmedicare.aetna.com.

Aetna's shopping experience is a Salesforce Lightning community:

    https://enrollmedicare.aetna.com/s/shop?ZipCode=10001&CountyFIPS=36061
        &PlanYear=2026&entry=SelectYear&step=PlanList

Nothing in that page's HTML is a plan. The plan cards are painted by JS after
an Aura RPC, so a plain fetch sees an empty shell and the crawler sees nothing.
The RPC itself is public, which makes it the cheap path:

    POST /s/sfsites/aura   ->  SBE_PlanListController.getPlanList
        params: {zipCode, countyFIPS, planYear, planType}   planType MAPD | PDP

Aura will not answer without the community's own `token` and framework uid
(`fwuid`), both of which are printed into the /s/shop HTML, so every run starts
by scraping those two strings.

Each returned record carries a `CalculatedPriceData` block with `Contract`,
`PBP`, `MonthlyPremium` and -- when Aetna has published it -- `FormularyUrl`.
Where the URL is missing but the record exposes a plan/formulary code, the
document can still be reconstructed, because Aetna's individual Medicare
formularies are published under one predictable path (verified live):

    https://www.aetna.com/medicare/documents/individual/2026/formularies/
        FORM_2026_26010B29zHMO_EN.pdf

A constructed URL is a guess, so it is only emitted after a fetch proves a PDF
is actually there. An unverified guess is worse than no document at all: it
becomes a 404 in the pipeline and, worse, a plan row claiming coverage data
that was never read.
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote, urlencode, urljoin

from .base import AdapterDoc, AdapterPlan, AdapterResult, PayerAdapter, register

SHOP = "https://enrollmedicare.aetna.com/s/shop"
AURA = "https://enrollmedicare.aetna.com/s/sfsites/aura"
DOC_ROOT = "https://www.aetna.com/medicare/documents/individual"
FORMULARY_TEMPLATE = DOC_ROOT + "/{year}/formularies/FORM_{year}_{code}_EN.pdf"

PLAN_TYPES = ("MAPD", "PDP")

_TOKEN_RE = re.compile(r'"token"\s*:\s*"([^"]{6,})"')
_FWUID_RE = re.compile(r'"fwuid"\s*:\s*"([^"]{4,})"')

# Keys a record may use for the code that goes into the formulary filename.
_CODE_KEYS = ("FormularyCode", "formularyCode", "FormularyID", "FormularyId",
              "formularyId", "PlanCode", "planCode", "DocumentCode",
              "documentCode", "PlanKey", "planKey")
# Keys a plan-list payload may hide its records under.
_RECORD_KEYS = ("plans", "planList", "PlanList", "records", "Records", "data",
                "Data", "results", "Results", "items")


def formulary_url_for(code: str, year: int) -> str:
    """The published location of one plan's formulary PDF.

    ``formulary_url_for("26010B29zHMO", 2026)`` ->
    ``https://www.aetna.com/medicare/documents/individual/2026/formularies/
    FORM_2026_26010B29zHMO_EN.pdf``
    """
    return FORMULARY_TEMPLATE.format(year=int(year), code=str(code or "").strip())


# -- parsing helpers ---------------------------------------------------------

def _clean(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value if value is not None else "")).strip()


def _maybe_json(value: Any) -> Any:
    """Aura nests JSON inside JSON strings; decode one layer when it is one."""
    if isinstance(value, str):
        text = value.strip()
        if text[:1] in ("{", "[") and text[-1:] in ("}", "]"):
            try:
                return json.loads(text)
            except Exception:  # noqa: BLE001
                return value
    return value


def unwrap_return_value(value: Any, depth: int = 6) -> Any:
    """Peel `returnValue` wrappers and JSON-in-a-string until data appears.

    Apex through Aura returns `actions[].returnValue`, but what sits there
    varies with how the controller was written: the payload itself, another
    `{"returnValue": ...}`, or the whole thing serialised as a string.
    """
    for _ in range(max(1, depth)):
        decoded = _maybe_json(value)
        if isinstance(decoded, dict) and "returnValue" in decoded:
            value = decoded["returnValue"]
            continue
        if decoded is value:
            return value
        value = decoded
    return value


def records_from(payload: Any) -> List[Dict[str, Any]]:
    """Every plan-shaped dict in an unwrapped `returnValue`."""
    payload = unwrap_return_value(payload)
    if isinstance(payload, list):
        return [r for r in payload if isinstance(r, dict)]
    if not isinstance(payload, dict):
        return []
    for key in _RECORD_KEYS:
        if key in payload:
            found = records_from(payload[key])
            if found:
                return found
    # Unknown shape: take the first list of dicts anywhere in the object.
    for value in payload.values():
        candidate = _maybe_json(value)
        if isinstance(candidate, list) and any(isinstance(r, dict) for r in candidate):
            return [r for r in candidate if isinstance(r, dict)]
    # A single record handed back on its own still counts.
    if any(k in payload for k in ("CalculatedPriceData", "Name", "name")):
        return [payload]
    return []


def price_data(record: Dict[str, Any]) -> Dict[str, Any]:
    """`CalculatedPriceData`, however it happens to be wrapped this time."""
    raw = record.get("CalculatedPriceData")
    if raw is None:
        raw = record.get("calculatedPriceData")
    raw = _maybe_json(raw)
    if isinstance(raw, list):
        raw = next((r for r in raw if isinstance(r, dict)), None)
    return raw if isinstance(raw, dict) else {}


def _first(mapping: Dict[str, Any], *keys: str) -> Optional[str]:
    for key in keys:
        value = _clean(mapping.get(key))
        if value:
            return value
    return None


def code_from_record(record: Dict[str, Any]) -> Optional[str]:
    """The plan/formulary code that goes into a FORM_{year}_{code}_EN.pdf URL."""
    price = price_data(record)
    for source in (price, record):
        code = _first(source, *_CODE_KEYS)
        if code:
            return code
    return None


def _absolute(url: Optional[str]) -> Optional[str]:
    if not url:
        return None
    url = _clean(url)
    if not url:
        return None
    if url.startswith(("http://", "https://")):
        return url
    return urljoin("https://www.aetna.com/", url.lstrip())


@register
class AetnaAdapter(PayerAdapter):
    payer_id = "aetna"
    name = "Aetna"

    # -- 0. the county FIPS the shop page insists on ------------------------
    def county_fips(self, zip5: Optional[str]) -> Optional[str]:
        """Aetna keys its plan list on county, not ZIP.

        A caller that already knows the county (the CMS landscape file gives it
        per plan) should pass `fips=` to `fetch` -- that is always better than
        this, which picks the first county a multi-county ZIP maps to.
        """
        if not zip5:
            return None
        try:
            from ..geo import get_geo
            counties = get_geo().counties_for_zip(zip5)
        except Exception:  # noqa: BLE001
            return None
        if not counties:
            return None
        best = max(counties, key=lambda c: _as_float(c.get("res_ratio")))
        return best.get("county_fips") or None

    # -- 1. the Aura handshake ----------------------------------------------
    def shop_url(self, year: int, zip5: Optional[str], fips: Optional[str],
                 plan_type: str = "MAPD") -> str:
        query = {"PlanYear": str(year), "ZipCode": zip5 or "",
                 "CountyFIPS": fips or "", "step": "PlanList",
                 "entry": "SelectYear", "PlanType": plan_type}
        return f"{SHOP}?{urlencode(query)}"

    def aura_credentials(self, year: int, zip5: Optional[str],
                         fips: Optional[str]) -> Tuple[str, str]:
        """Scrape (token, fwuid) out of the /s/shop HTML.

        Both are printed into the page's bootstrap JSON; without them Aura
        answers 401/"invalid session". They rotate, so they are scraped per run
        rather than cached.
        """
        url = self.shop_url(year, zip5, fips)
        resp = self.fetcher.get(url)
        if not resp.ok:
            raise RuntimeError(f"HTTP {resp.status} {resp.error or ''} for {url}".strip())
        return credentials_from_html(resp.text)

    def aura_form(self, method: str, params: Dict[str, Any], token: str,
                  fwuid: str, controller: str = "SBE_PlanListController"
                  ) -> Dict[str, str]:
        """The four form fields an Aura ApexAction POST is made of."""
        message = {"actions": [{
            "id": "123;a",
            "descriptor": "aura://ApexActionController/ACTION$execute",
            "callingDescriptor": "UNKNOWN",
            "params": {"namespace": "", "classname": controller,
                       "method": method, "params": params,
                       "cacheable": False, "isContinuation": False},
        }]}
        context = {"mode": "PROD", "fwuid": fwuid,
                   "app": "siteforce:communityApp", "loaded": {}, "dn": [],
                   "globals": {}, "uad": False}
        return {"message": json.dumps(message),
                "aura.context": json.dumps(context),
                "aura.pageURI": "/s/shop",
                "aura.token": token}

    def plan_list(self, year: int, zip5: str, fips: str, plan_type: str,
                  token: str, fwuid: str) -> List[Dict[str, Any]]:
        """One `getPlanList` call -> the raw plan records Aetna returns."""
        form = self.aura_form("getPlanList", {
            "zipCode": zip5, "countyFIPS": fips,
            "planYear": str(year), "planType": plan_type}, token, fwuid)
        resp = self.fetcher.get(
            AURA, method="POST", data=form,
            headers={"Content-Type": "application/x-www-form-urlencoded",
                     "Accept": "*/*", "X-SFDC-Page-Scope-Id": "formularyone",
                     "Referer": self.shop_url(year, zip5, fips, plan_type)},
            # Every plan type POSTs to the same URL; the cache is keyed on the
            # URL alone, so caching would serve MAPD's answer for PDP.
            use_cache=False)
        if not resp.ok:
            raise RuntimeError(
                f"HTTP {resp.status} {resp.error or ''} for {AURA} "
                f"({plan_type})".strip())
        payload = _parse_aura_body(resp.text)
        actions = payload.get("actions") if isinstance(payload, dict) else None
        if not actions:
            raise RuntimeError(f"aura response for {plan_type} carried no actions")
        records: List[Dict[str, Any]] = []
        for action in actions:
            if not isinstance(action, dict):
                continue
            state = _clean(action.get("state"))
            if state and state.upper() != "SUCCESS":
                raise RuntimeError(
                    f"aura action {plan_type} returned state={state}: "
                    f"{_clean(json.dumps(action.get('error'))[:200])}")
            records.extend(records_from(action.get("returnValue")))
        return records

    # -- 2. records -> plans and documents ----------------------------------
    def plans_from_records(self, records: List[Dict[str, Any]], year: int,
                           plan_type: str) -> List[AdapterPlan]:
        plans: List[AdapterPlan] = []
        for record in records:
            price = price_data(record)
            contract = _first(price, "Contract", "contract",
                              "ContractNumber") or _first(record, "Contract")
            pbp = _first(price, "PBP", "pbp", "PbpNumber") or _first(record, "PBP")
            name = (_first(record, "Name", "name", "PlanName", "planName")
                    or _first(price, "PlanName") or "Aetna Medicare plan")
            premium = _first(price, "MonthlyPremium", "monthlyPremium")
            plans.append(AdapterPlan(
                plan_name=name,
                contract_id=contract,
                plan_id=pbp,
                segment_id=_first(price, "SegmentID", "SegmentId", "Segment"),
                plan_type=plan_type,
                plan_year=year,
                monthly_premium=(f"${premium.lstrip('$')}/month" if premium else None),
                formulary_id=_first(price, "FormularyID", "FormularyId",
                                    "FormularyCode"),
                formulary_url=_absolute(_first(price, "FormularyUrl", "formularyUrl")
                                        or _first(record, "FormularyUrl")),
            ))
        return plans

    @staticmethod
    def docs_for_plan(plan: AdapterPlan) -> Optional[AdapterDoc]:
        if not plan.formulary_url:
            return None
        return AdapterDoc(
            url=plan.formulary_url,
            label=f"{plan.plan_name} formulary",
            group=plan.contract_plan(),
            kind="comprehensive",
            plan_name=plan.plan_name,
            contract_id=plan.contract_id,
            plan_id=plan.plan_id,
            segment_id=plan.segment_id,
            plan_type=plan.plan_type,
            plan_year=plan.plan_year,
        )

    # -- 3. the URL-pattern fallback ----------------------------------------
    def verified_formulary_url(self, code: str, year: int) -> Optional[str]:
        """Build the documented URL for `code` and return it only if it exists.

        A guessed URL is emitted only once a real PDF answers on it -- Aetna
        serves an HTML "page not found" for missing documents, so a 200 alone
        is not proof.
        """
        url = formulary_url_for(code, year)
        try:
            resp = self.fetcher.get(url)
        except Exception as exc:  # noqa: BLE001  (offline: no fixture for a guess)
            self.report(f"could not verify {url}: {type(exc).__name__}: {exc}", 2)
            return None
        if not resp.ok:
            self.report(f"guessed formulary URL did not resolve "
                        f"(HTTP {resp.status}): {url}", 2)
            return None
        # The bytes decide, not the extension: `.pdf` is in the URL we made up,
        # so `guess_kind()` would call a "page not found" page a PDF. (The
        # body is cached by the Fetcher, so verifying costs the download the
        # pipeline was going to make anyway.)
        if resp.content[:5] != b"%PDF-":
            self.report(f"guessed formulary URL is not a PDF: {url}", 2)
            return None
        return url

    # -- entry point ---------------------------------------------------------
    def fetch(self, year: int, zip5: Optional[str] = None,
              state: Optional[str] = None,
              fips: Optional[str] = None) -> AdapterResult:
        """`fips` is an optional extra: the caller usually knows the county
        better than a ZIP-to-county crosswalk does (a ZIP can straddle three).
        The base signature is unchanged, so `fetch(year, zip5, state)` works.
        """
        result = AdapterResult(payer_id=self.payer_id)
        records_by_type: Dict[str, List[Dict[str, Any]]] = {}

        county = fips or self.county_fips(zip5)
        if zip5 and not county:
            result.notes.append(
                f"no county FIPS for ZIP {zip5}; Aetna's plan list is keyed on "
                f"county, so pass fips= or load data/geo/zip_county.csv")

        # -- strategy 1: the Aura plan list ---------------------------------
        token = fwuid = None
        if zip5 and county:
            try:
                self.report(f"Aetna Aura: shop page for ZIP {zip5} ({county})")
                token, fwuid = self.aura_credentials(year, zip5, county)
                self.report("scraped aura token + fwuid", 2)
            except Exception as exc:  # noqa: BLE001
                result.errors.append(f"aura handshake: {exc}")

        if token and fwuid:
            for plan_type in PLAN_TYPES:
                try:
                    self.report(f"Aetna Aura: getPlanList {plan_type}")
                    records = self.plan_list(year, zip5, county, plan_type,
                                             token, fwuid)
                    records_by_type[plan_type] = records
                    plans = self.plans_from_records(records, year, plan_type)
                    result.plans.extend(plans)
                    self.report(f"{len(plans)} plan(s) returned", 2)
                except Exception as exc:  # noqa: BLE001
                    result.errors.append(f"{plan_type} plan list: {exc}")

        # Two plan types are two calls against one endpoint; a payload that
        # answers both would otherwise be counted twice.
        result.plans = _dedupe_plans(result.plans)

        for plan in result.plans:
            doc = self.docs_for_plan(plan)
            if doc is not None:
                result.docs.append(doc)

        # -- strategy 2: rebuild the URL from the plan's own code ------------
        for plan_type, records in records_by_type.items():
            for record in records:
                code = code_from_record(record)
                if not code:
                    continue
                plan = _match_plan(result.plans, record)
                if plan is not None and plan.formulary_url:
                    continue
                try:
                    url = self.verified_formulary_url(code, year)
                except Exception as exc:  # noqa: BLE001
                    result.errors.append(f"formulary URL check for {code}: {exc}")
                    continue
                if not url:
                    continue
                if plan is not None:
                    plan.formulary_url = url
                result.docs.append(AdapterDoc(
                    url=url,
                    label=f"{plan.plan_name if plan else code} formulary",
                    group=plan.contract_plan() if plan else None,
                    kind="comprehensive",
                    plan_name=plan.plan_name if plan else None,
                    contract_id=plan.contract_id if plan else None,
                    plan_id=plan.plan_id if plan else None,
                    plan_type=plan_type, plan_year=year))

        if not result.plans and not result.docs and not result.errors:
            result.notes.append("Aetna returned no plans for this ZIP/county")
        return result


# -- module-level helpers ----------------------------------------------------

def credentials_from_html(html: str) -> Tuple[str, str]:
    """(token, fwuid) from a Lightning community page.

    The bootstrap JSON is printed three different ways depending on where in
    the page it lands -- plain, backslash-escaped inside a JS string, and
    percent-encoded inside an attribute -- so all three are tried.
    """
    for text in (html or "", (html or "").replace('\\"', '"'), unquote(html or "")):
        token = _TOKEN_RE.search(text)
        fwuid = _FWUID_RE.search(text)
        if token and fwuid:
            return token.group(1), fwuid.group(1)
    raise RuntimeError("no aura token/fwuid in the shop page HTML "
                       "(Aetna changed the bootstrap, or the page was blocked)")


def _parse_aura_body(text: str) -> Any:
    """Aura sometimes prefixes its JSON with an anti-JSONP guard."""
    body = (text or "").strip()
    for prefix in ("while(1);", "for(;;);", ")]}',"):
        if body.startswith(prefix):
            body = body[len(prefix):].strip()
    try:
        return json.loads(body)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"non-JSON aura response: {exc}") from exc


def _as_float(value: Any) -> float:
    try:
        return float(value)
    except Exception:  # noqa: BLE001
        return 0.0


def _dedupe_plans(plans: List[AdapterPlan]) -> List[AdapterPlan]:
    seen, out = set(), []
    for plan in plans:
        key = (plan.contract_plan() or "", plan.plan_name, plan.plan_year)
        if key in seen:
            continue
        seen.add(key)
        out.append(plan)
    return out


def _match_plan(plans: List[AdapterPlan], record: Dict[str, Any]) -> Optional[AdapterPlan]:
    price = price_data(record)
    contract = _first(price, "Contract", "contract")
    pbp = _first(price, "PBP", "pbp")
    name = _first(record, "Name", "name")
    for plan in plans:
        if contract and pbp:
            if plan.contract_id == contract and plan.plan_id == pbp:
                return plan
        elif name and plan.plan_name == name:
            return plan
    return None
