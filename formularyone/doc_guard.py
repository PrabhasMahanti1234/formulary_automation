"""Is this document really THIS plan's Medicare formulary? -- before we say "verified".

A URL that answers HTTP 200 with PDF bytes is a real document. It is not
necessarily the right one, and the 55-payer validation sweep of 2026-09-25
reported 18 "verified live formulary URLs" of which at least six were the
wrong document for the plan they were attached to:

* UnitedHealthcare -> ``commercial-pdl-jan-2026.pdf``: the COMMERCIAL
  (employer) preferred drug list, for a Medicare plan;
* Elevance -> ``2026_Select_4_Tier_VA_IND.pdf`` and Wellpoint ->
  ``..._MD_IND.pdf``: ACA *individual* market formularies for Virginia and
  Maryland, attached to a New York and an Arizona Medicare plan;
* Independence -> ``aha-formulary-updates-01-2026-prior-auth.pdf``: a TPA
  prior-authorisation change notice, not a formulary;
* Excellus -> ``cdphp.com/.../formulary-3-2026.pdf``: another payer's
  formulary (CDPHP is a separate NY company);
* Centene / Wellcare -> a stand-alone **PDP** formulary attached to every
  Medicare Advantage plan in the roster.

Every one of those passed "HTTP 200 + %PDF-" -- which is why that check alone
cannot be the definition of verified. `judge()` looks at what the document
*says it is* (URL, filename, link label and, when the file is on disk, its
first pages) against what the plan *is* (Medicare vs ACA/commercial/Medicaid,
PDP vs MA, the ZIP's state, the plan year, the payer's own hosts) and returns
a verdict with plain-English reasons. Pure functions; no network.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, List, Optional, Sequence
from urllib.parse import unquote, urlparse

from .geo import STATE_CODE_TO_NAME

REJECT = "reject"
WARN = "warn"
OK = "ok"

# Hosts that serve formularies on behalf of many payers: a document there is
# not "another payer's" just because the registry does not list the host.
SHARED_DOCUMENT_HOSTS = (
    "formularynavigator.com", "destinationrx.com", "lumeris.io",
    "medimpact.com", "caremark.com", "express-scripts.com", "optumrx.com",
    "navitus.com", "elixirsolutions.com", "cms.gov", "prime-therapeutics.com",
    "primetherapeutics.com", "sitecorecontenthub.cloud", "cloudfront.net",
    "amazonaws.com", "akamaized.net", "azureedge.net", "blob.core.windows.net",
)

_WRONG_MARKET = (
    (re.compile(r"commercial|employer[\s_\-]*group|large[\s_\-]*group|small[\s_\-]*group", re.I),
     "a commercial (employer) drug list"),
    (re.compile(r"individual[\s_\-]*(?:and|&|%26)[\s_\-]*family|(?:^|[\W_])ifp(?:[\W_]|$)|"
                r"(?:^|[\W_])ind(?:[\W_]|$)|exchange|marketplace|(?:^|[\W_])aca(?:[\W_]|$)|"
                r"essential[\s_\-]*plan|ambetter|metal[\s_\-]*tier", re.I),
     "an ACA individual-market (exchange) formulary"),
)
_MEDICAID = re.compile(r"medicaid|star[\s_\-]*plus|(?:^|[\W_])chip(?:[\W_]|$)|"
                       r"medi[\s_\-]*cal(?![\s_\-]*medicare)|(?:^|[\W_])pdl(?:[\W_]|$)|"
                       r"preferred[\s_\-]*drug[\s_\-]*list", re.I)
_DUAL = re.compile(r"medicare|dual|d[\s_\-]*snp|mmp|medicare[\s_\-]*medicaid|fide", re.I)
_NOT_A_FORMULARY = (
    (re.compile(r"formulary[\s_\-]*(?:updates?|changes?)|negative[\s_\-]*changes?|"
                r"change[\s_\-]*notice|(?:^|[\W_])updates?[\W_].*(?:prior|auth)", re.I),
     "a formulary change notice, not the formulary itself"),
    (re.compile(r"(?:^|[\W_])tpa(?:[\W_]|$)", re.I), "a third-party-administrator document"),
    (re.compile(r"prior[\s_\-]*auth(?:ori[sz]ation)?[\s_\-]*(?:criteria|requirements|list)?(?!.*formulary)|"
                r"step[\s_\-]*therapy[\s_\-]*(?:criteria|requirements)", re.I),
     "prior-authorisation / step-therapy criteria, not the drug list"),
    (re.compile(r"provider[\s_\-]*directory|pharmacy[\s_\-]*directory|evidence[\s_\-]*of[\s_\-]*coverage|"
                r"summary[\s_\-]*of[\s_\-]*benefits|annual[\s_\-]*notice", re.I),
     "a directory / benefits document, not the drug list"),
)
_PDP_DOC = re.compile(r"(?:^|[\W_\d])pdp(?:[\W_]|$)|prescription[\s_\-]*drug[\s_\-]*plan|"
                      r"value[\s_\-]*script|rx[\s_\-]*(?:saver|preferred|basic|premier)", re.I)
_MA_DOC = re.compile(r"(?:^|[\W_])(?:mapd|ma[\s_\-]*pd|hmo|ppo|d[\s_\-]*snp|c[\s_\-]*snp|"
                     r"medicare[\s_\-]*advantage)(?:[\W_]|$)", re.I)
_YEAR = re.compile(r"(?<!\d)(20[12]\d)(?!\d)")
_STATE_TOKEN = re.compile(r"(?:^|[_\-/])([A-Z]{2})(?=[_\-.]|$)")


@dataclass
class Verdict:
    level: str = OK
    reasons: List[str] = field(default_factory=list)

    @property
    def rejected(self) -> bool:
        return self.level == REJECT

    def add(self, level: str, reason: str) -> None:
        self.reasons.append(reason)
        if level == REJECT or (level == WARN and self.level == OK):
            self.level = level

    def summary(self) -> str:
        return "; ".join(self.reasons)


def _host(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


def _filename(url: str) -> str:
    path = unquote(urlparse(url).path or "")
    return path.rsplit("/", 1)[-1]


def judge(url: str, label: Optional[str] = None, *, lob: Optional[str] = None,
          plan_type: Optional[str] = None, state: Optional[str] = None,
          year: Optional[int] = None, payer: Any = None, registry: Any = None,
          text: Optional[str] = None) -> Verdict:
    """Decide whether `url` can be this plan's formulary. See module docstring.

    `lob` is the plan's line of business (``medicare_advantage`` /
    ``medicare_pdp`` / ...), `text` the first pages of the document when it
    has been downloaded (more reliable than the URL, and checked the same way).
    """
    v = Verdict()
    url = url or ""
    fname = _filename(url)
    hay = " ".join(x for x in (unquote(url), label or "") if x)
    medicare = (lob or "medicare").startswith("medicare")

    if medicare:
        for rx, what in _WRONG_MARKET:
            if rx.search(hay) and not re.search(r"medicare", hay, re.I):
                v.add(REJECT, f"this is {what}, not a Medicare Part D formulary")
                break
        if _MEDICAID.search(hay) and not _DUAL.search(hay):
            v.add(REJECT, "this is a Medicaid preferred drug list, not a Medicare formulary")
    for rx, what in _NOT_A_FORMULARY:
        if rx.search(fname) or (label and rx.search(label)):
            v.add(REJECT, f"this is {what}")
            break

    # PDP vs Medicare Advantage: a stand-alone drug plan's formulary is a
    # different document from an MA plan's, even from the same payer.
    if lob == "medicare_advantage" and _PDP_DOC.search(hay) and not _MA_DOC.search(hay):
        v.add(REJECT, "a stand-alone PDP formulary attached to a Medicare Advantage plan")
    if lob == "medicare_pdp" and _MA_DOC.search(fname) and not _PDP_DOC.search(hay):
        v.add(WARN, "an MA/HMO/PPO-labelled document attached to a stand-alone PDP")

    # Plan year: a document that names only other years is stale (or early).
    if year:
        years = {int(y) for y in _YEAR.findall(f"{fname} {label or ''}")}
        if years and year not in years:
            v.add(REJECT, f"the document is for {', '.join(map(str, sorted(years)))}, "
                          f"not {year}")

    # State: "..._VA_IND.pdf" is Virginia's; a New York plan cannot use it.
    if state:
        tokens = {t for t in _STATE_TOKEN.findall(fname) if t in STATE_CODE_TO_NAME}
        if tokens and state.upper() not in tokens:
            v.add(REJECT, f"the file is labelled for {', '.join(sorted(tokens))}, "
                          f"but this ZIP is in {state.upper()}")

    # Whose document is it? Another curated payer's own host is a hard no.
    host = _host(url)
    if host and payer is not None and not _shared_host(host):
        mine = False
        try:
            mine = bool(payer.host_allowed(url))
        except Exception:  # noqa: BLE001
            mine = False
        if not mine and registry is not None:
            try:
                owner = registry.for_host(url)
            except Exception:  # noqa: BLE001
                owner = None
            if owner is not None and getattr(owner, "payer_id", None) != getattr(
                    payer, "payer_id", None):
                v.add(REJECT, f"the document is hosted by a different payer "
                              f"({owner.name}, {host})")
            elif owner is None:
                v.add(WARN, f"hosted on {host}, which is not one of this payer's sites")

    if text:
        _judge_text(v, text, medicare=medicare, year=year, lob=lob)
    return v


def _shared_host(host: str) -> bool:
    return any(host == h or host.endswith("." + h) for h in SHARED_DOCUMENT_HOSTS)


def _judge_text(v: Verdict, text: str, *, medicare: bool, year: Optional[int],
                lob: Optional[str]) -> None:
    head = re.sub(r"\s+", " ", text[:12000])
    low = head.lower()
    if not re.search(r"formulary|drug list|list of covered drugs|covered drugs", low):
        v.add(WARN, "the first pages never call it a formulary or drug list")
    if medicare:
        says_medicare = re.search(r"medicare|part d", low)
        if not says_medicare:
            if re.search(r"marketplace|individual and family|employer|commercial", low):
                v.add(REJECT, "the document itself is a commercial / marketplace drug list")
            elif re.search(r"medicaid|preferred drug list", low):
                v.add(REJECT, "the document itself is a Medicaid drug list")
            else:
                v.add(WARN, "the first pages never mention Medicare or Part D")
    if year:
        years = {int(y) for y in _YEAR.findall(head[:3000])}
        if years and year not in years and max(years) < year:
            v.add(REJECT, f"the document's own first page is dated "
                          f"{max(years)}, not {year}")


def read_head(path: Optional[str], pages: int = 3) -> Optional[str]:
    """First pages of a local PDF as text, or None (never raises)."""
    if not path or not Path(path).exists():
        return None
    try:
        import fitz  # PyMuPDF
        with fitz.open(path) as doc:
            return "\n".join(doc[i].get_text() for i in range(min(pages, len(doc))))
    except Exception:  # noqa: BLE001
        pass
    try:
        import pdfplumber
        with pdfplumber.open(path) as pdf:
            return "\n".join((p.extract_text() or "") for p in pdf.pages[:pages])
    except Exception:  # noqa: BLE001
        return None


def plan_facts(plan: Any) -> dict:
    """``lob``, ``plan_type``, ``state``, ``year`` of a Plan (or plan-row dict)."""
    if isinstance(plan, dict):
        return {"lob": plan.get("lob"), "plan_type": plan.get("plan_type"),
                "state": plan.get("state") or plan.get("state_code"),
                "year": plan.get("plan_year")}
    key = getattr(plan, "key", None)
    return {"lob": getattr(key, "lob", None), "plan_type": getattr(plan, "plan_type", None),
            "state": getattr(key, "state_code", None),
            "year": getattr(key, "plan_year", None)}
