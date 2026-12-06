"""Humana adapter -- the JSON API behind humana.com/pharmacy/medicare-drug-list.

That page renders nothing useful without JavaScript: you pick a plan type, pick
a year, press "Find Drug Guide", and only then does a table of PDF links
appear. The table is served by Humana's own APIM proxy, so we call it directly
and get the same rows, with contract/PBP ids attached.

Endpoints used (all public, no auth beyond the site's own client keys):

  dpgateway.humana.com/getenvironmentData          -> client keys
  dpgateway.humana.com/activeplanyear              -> current plan year
  dpgateway.humana.com/plans?zipCode=..            -> plans available in a ZIP
  humana.com/api/getApimDataService?apiPath=..     -> the drug-guide tables:
      DrugListSearch/GetPlansForMedicare/{type}/{year}/{state}
      DrugListSearch/GetPlanDetailsForMedicare/{ids}
      DrugListSearch/GetGroupDocumentForMedicare/{year}/Group

The PDF links land on assets.humana.com and look like
`https://assets.humana.com/is/content/humana/GRP002PDG2680026Cpdf`.
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

from ..geo import STATE_FIPS
from .base import AdapterDoc, AdapterPlan, AdapterResult, PayerAdapter, register

GATEWAY = "https://dpgateway.humana.com"
APIM = "https://www.humana.com/api/getApimDataService"
RXCALC = "https://rxcalculator.humana.com/medicaredrugsearch"

_CONTRACT_PLAN_RE = re.compile(r"\b([A-Z]\d{4})-(\d{3})\b", re.IGNORECASE)
_PDF_LINK_RE = re.compile(
    r'href=(?:\\"|")?(https://assets\.humana\.com/is/content/humana/[^"\\\s>]+)',
    re.IGNORECASE)
_TAG_RE = re.compile(r"<[^>]+>")


def _clean(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def _text_of(html: Optional[str]) -> str:
    return _clean(_TAG_RE.sub(" ", html or ""))


def contract_plan_from_name(plan_name: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    match = _CONTRACT_PLAN_RE.search(plan_name or "")
    if not match:
        return None, None
    return match.group(1).upper(), match.group(2)


def _classify_link(url: str, context_html: str) -> Tuple[str, str]:
    """(kind, language) for one PDF link, from its URL and surrounding markup."""
    low_url, low_ctx = url.lower(), (context_html or "").lower()
    language = "english"
    if "spanish" in low_ctx or low_url.endswith("spdf") or "-sp" in low_url:
        language = "spanish"
    elif "korean" in low_ctx or "ko" in low_url.split("/")[-1][-4:]:
        language = "other"
    kind = "comprehensive"
    if "prior auth" in low_ctx or "priorauth" in low_url or low_url.endswith("papdf"):
        kind = "prior_auth"
    elif "step therapy" in low_ctx or "steptherapy" in low_url or low_url.endswith("stpdf"):
        kind = "step_therapy"
    elif "excluded" in low_ctx:
        kind = "other"
    return kind, language


_ANCHOR_RE = re.compile(
    r'<a\b[^>]*href=(?:\\"|["\'])?(?P<href>https://assets\.humana\.com/is/content/humana/[^"\'\\\s>]+)'
    r'(?:\\"|["\'])?[^>]*>(?P<text>.*?)</a>',
    re.IGNORECASE | re.DOTALL)


def _links_from_cell(cell_html: Optional[str]) -> List[Tuple[str, str, str]]:
    """Every Humana asset link in a table cell as (url, kind, language).

    Each link is classified against ITS OWN anchor text. One cell holds
    Comprehensive, Prior Authorization and Step Therapy links side by side, so
    classifying against the whole cell would label every one of them by
    whichever phrase appeared first.
    """
    html = cell_html or ""
    out: List[Tuple[str, str, str]] = []
    seen = set()
    for match in _ANCHOR_RE.finditer(html):
        url = match.group("href")
        label = _text_of(match.group("text"))
        kind, language = _classify_link(url, label)
        if url not in seen:
            seen.add(url)
            out.append((url, kind, language))
    # Links not wrapped in a parseable anchor still count; fall back to the URL.
    for url in _PDF_LINK_RE.findall(html):
        if url not in seen:
            seen.add(url)
            kind, language = _classify_link(url, "")
            out.append((url, kind, language))
    return out


@register
class HumanaAdapter(PayerAdapter):
    payer_id = "humana"
    name = "Humana"

    # -- plumbing -----------------------------------------------------------
    def _json(self, url: str, headers: Optional[Dict[str, str]] = None) -> Any:
        resp = self.fetcher.get(url, headers=headers)
        if not resp.ok:
            raise RuntimeError(f"HTTP {resp.status} {resp.error or ''} for {url}".strip())
        try:
            return json.loads(resp.text)
        except Exception as exc:
            raise RuntimeError(f"non-JSON response from {url}: {exc}") from exc

    def _apim(self, api_path: str) -> Dict[str, Any]:
        """Humana proxies its internal APIs through one query-string endpoint."""
        payload = self._json(f"{APIM}?apiPath={quote(api_path, safe='/,')}")
        return payload if isinstance(payload, dict) else {}

    def _environment(self) -> Dict[str, Any]:
        try:
            return self._json(f"{GATEWAY}/getenvironmentData").get("data") or {}
        except Exception as exc:  # noqa: BLE001
            self.report(f"environment lookup failed: {exc}", 2)
            return {}

    def active_year(self, default: int) -> int:
        try:
            data = self._json(f"{GATEWAY}/activeplanyear?requestor=UDP").get("data") or []
            if data:
                return int(data[0]["year"])
        except Exception:
            pass
        return default

    # -- plans available in a ZIP -------------------------------------------
    def plans_for_zip(self, zip5: str, year: int) -> Tuple[List[AdapterPlan], Optional[str]]:
        env = self._environment()
        headers = {
            "clientkey": env.get("VITE_PLAN_API_PLANS_CLIENT_KEY", ""),
            "clientkeyfips": env.get("VITE_PLAN_API_FIPSCODES_CLIENT_KEY", ""),
            "Accept": "application/json, */*",
        }
        url = (f"{GATEWAY}/plans?zipCode={zip5}&fipsCode=&"
               f"source={env.get('VITE_CHANNEL_SOURCE', 'DAC')}&planYear={year}")
        data = self._json(url, headers=headers).get("data") or {}
        plans: List[AdapterPlan] = []
        state_code: Optional[str] = None
        for entry in data.get("planBenefits") or []:
            plan = entry.get("plan") or {}
            benefit = entry.get("benefit") or {}
            issue_state = _clean(plan.get("issueStateCode"))
            if issue_state and not state_code:
                state_code = STATE_FIPS.get(issue_state.zfill(2)) or (
                    issue_state.upper() if len(issue_state) == 2 else None)
            contract = _clean(plan.get("contractNumber")) or None
            pbp = _clean(plan.get("pbpNumber")) or None
            formulary_id = _clean(benefit.get("userFormularyId")) or None
            premium = plan.get("premium")
            plans.append(AdapterPlan(
                plan_name=_clean(plan.get("name")) or "Humana plan",
                contract_id=contract, plan_id=pbp,
                segment_id=_clean(plan.get("segmentId")) or None,
                plan_type=_clean(plan.get("productType")) or None,
                plan_year=year,
                monthly_premium=(f"${premium}/month" if premium is not None else None),
                formulary_id=formulary_id,
                state=state_code,
                # Only a real PDF counts as the formulary URL; the drug-search
                # page is a UI, not a document, so it is a last-resort pointer.
                formulary_url=(f"{RXCALC}?planId={pbp}&formularyId={formulary_id}"
                               f"&planYear={year}" if pbp and formulary_id else None),
            ))
        return plans, state_code

    # -- the drug-guide tables ----------------------------------------------
    def drug_guides(self, plan_type: str, year: int, state: str) -> List[AdapterDoc]:
        """The MAPD / PDP table for one state -- what "Find Drug Guide" renders."""
        listing = self._apim(
            f"/api/humanacom/forms/DrugListSearch/GetPlansForMedicare/{plan_type}/{year}/{state}")
        items = listing.get("PlansList") or []
        ids = next((_clean(i.get("Value")) for i in items
                    if _clean(i.get("Text")).lower() == "view all plans"), "")
        if not ids:
            ids = ",".join(_clean(i.get("Value")) for i in items if _clean(i.get("Value")))
        ids = ids.strip(",")
        if not ids:
            return []
        details = self._apim(
            f"/api/humanacom/forms/DrugListSearch/GetPlanDetailsForMedicare/{ids}")
        docs: List[AdapterDoc] = []
        for row in details.get("PlanDetails") or []:
            cols = row.get("cols") or []
            if len(cols) < 3 or cols[0].get("isHeader"):
                continue
            plan_name = _text_of(cols[1].get("cellContent"))
            contract, pbp = contract_plan_from_name(plan_name)
            for url, kind, language in _links_from_cell(cols[2].get("cellContent")):
                docs.append(AdapterDoc(
                    url=url, label=f"{plan_type} drug guide", kind=kind,
                    language=language, plan_name=plan_name or None,
                    contract_id=contract, plan_id=pbp,
                    segment_id="000" if contract and pbp else None,
                    plan_type=plan_type, plan_year=year))
        return docs

    def group_drug_guides(self, year: int) -> List[AdapterDoc]:
        """The Group Medicare table (GRP 02, GRP 03, GRP 06 ...)."""
        payload = self._apim(
            f"/api/humanacom/forms/DrugListSearch/GetGroupDocumentForMedicare/{year}/Group")
        docs: List[AdapterDoc] = []
        for row in payload.get("GroupDetailList") or []:
            cols = row.get("cols") or []
            if len(cols) < 2 or cols[0].get("isHeader"):
                continue
            group = _text_of(cols[0].get("cellContent"))
            if not group:
                continue
            for url, kind, language in _links_from_cell(cols[1].get("cellContent")):
                docs.append(AdapterDoc(
                    url=url, label=f"Group Medicare {group}", group=group,
                    kind=kind, language=language, plan_type="Group Medicare",
                    plan_year=year))
        return docs

    # -- entry point ---------------------------------------------------------
    def fetch(self, year: int, zip5: Optional[str] = None,
              state: Optional[str] = None) -> AdapterResult:
        result = AdapterResult(payer_id=self.payer_id)

        if zip5:
            try:
                self.report(f"Humana API: plans for ZIP {zip5}")
                plans, found_state = self.plans_for_zip(zip5, year)
                result.plans = plans
                state = state or found_state
                self.report(f"{len(plans)} plan(s) returned", 2)
            except Exception as exc:  # noqa: BLE001
                result.errors.append(f"plans lookup: {exc}")

        for plan_type in ("MAPD", "PDP"):
            if not state:
                break
            try:
                self.report(f"Humana API: {plan_type} drug guides for {state}")
                docs = self.drug_guides(plan_type, year, state)
                result.docs.extend(docs)
                self.report(f"{len(docs)} document link(s)", 2)
            except Exception as exc:  # noqa: BLE001
                result.errors.append(f"{plan_type} drug guides: {exc}")

        try:
            self.report("Humana API: Group Medicare drug guides")
            docs = self.group_drug_guides(year)
            result.docs.extend(docs)
            self.report(f"{len(docs)} document link(s)", 2)
        except Exception as exc:  # noqa: BLE001
            result.errors.append(f"group drug guides: {exc}")

        # Attach real PDF URLs to the ZIP plans by contract-PBP, replacing the
        # rxcalculator UI pointer wherever an actual document exists.
        by_key: Dict[str, str] = {}
        for doc in result.docs:
            if doc.kind != "comprehensive" or doc.language != "english":
                continue
            if doc.contract_id and doc.plan_id:
                by_key.setdefault(f"{doc.contract_id}-{doc.plan_id}", doc.url)
        for plan in result.plans:
            key = plan.contract_plan()
            if key and key in by_key:
                plan.formulary_url = by_key[key]

        if not result.docs and not result.errors:
            result.notes.append("Humana returned no drug-guide rows for this input")
        return result
