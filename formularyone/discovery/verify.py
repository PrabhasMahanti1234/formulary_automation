"""Verification: prove a candidate document really is *this plan's* formulary.

Discovery without verification is a URL guess. This module is the part that
makes the pipeline's output defensible: every accepted document carries a
per-signal breakdown of *why* it was accepted, and every rejection carries a
reason. Nothing here is payer-specific.

Signal model (weights in VERIFY_WEIGHTS, all tunable in one place):
    contract_token      the plan's H####-### in any spelling  -- strongest
    drug_list_structure it is actually a drug list, not prose
    plan_year           the right year, with a penalty for a wrong one
    plan_name           rapidfuzz token_set_ratio on normalized names
    payer_name          the payer/org is named in the document
    formulary_id        the CMS/issuer formulary id appears
    state               state name/code when the plan is state-scoped
plus two penalties -- `wrong_document_type` (provider directory, EOC, SB) and
`contract_mismatch` (the doc names *other* contracts but not ours).
"""
from __future__ import annotations

import io
import re
import zipfile
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple, Union

from rapidfuzz import fuzz

from ..config import Settings, get_settings
from ..geo import STATE_NAME_TO_CODE
from ..models import Plan, Verification

VERIFY_WEIGHTS: Dict[str, float] = {
    "contract_token": 0.34,
    "drug_list_structure": 0.26,
    "plan_year": 0.12,
    "plan_name": 0.12,
    "payer_name": 0.10,
    "formulary_id": 0.06,
    "state": 0.04,
    # penalties
    "wrong_year": -0.20,
    "wrong_document_type": -0.35,
    "contract_mismatch": -0.30,
    "not_a_document": -0.60,
}

PDF_MAX_PAGES = 10          # only ever read the head of a document
STRUCT_MAX_PAGES = 8        # structural check window

_CODE_TO_STATE_NAME = {code: name for name, code in STATE_NAME_TO_CODE.items()}

DRUG_HEADER_RE = re.compile(
    r"drug\s*name|drug\s*/\s*strength|generic\s*name|brand\s*name|medication\s*name",
    re.I)
TIER_HEADER_RE = re.compile(
    r"\bdrug\s*tier\b|\btier\b|\bcoverage\s*tier\b|\btier\s*level\b", re.I)
REQ_HEADER_RE = re.compile(
    r"requirements?\s*/?\s*limits?|\bprior\s*authorization\b|\bstep\s*therapy\b|"
    r"\bquantity\s*limit|\butilization\s*management\b|\bPA\b\s*/?\s*\bST\b", re.I)
FORMULARY_WORD_RE = re.compile(
    r"formulary|list of covered drugs|drug list|preferred drug list|"
    r"covered medications", re.I)

DOSAGE_FORM_RE = re.compile(
    r"\b(tab|tabs|tablet|tablets|cap|caps|capsule|capsules|soln|solution|susp|"
    r"suspension|inj|injection|syringe|vial|cream|ointment|oint|gel|lotion|"
    r"patch|inhaler|inhalation|nebu|spray|drops|elixir|syrup|supp|suppository|"
    r"chewable|er|xr|sr|dr|hcl|sodium|sulfate|tartrate|maleate|besylate|"
    r"succinate|mg|mcg|ml|gm|units?/ml)\b", re.I)
DRUG_ROW_RE = re.compile(
    r"^[A-Za-z][A-Za-z0-9''\-/(), .]{2,60}\s{2,}.{0,60}?\b([1-8]|TIER\s*[1-8]|NF|SP)\b",
    re.I)

WRONG_DOC_RE = re.compile(
    r"provider\s*(and\s*pharmacy\s*)?directory|pharmacy\s*directory|"
    r"evidence\s*of\s*coverage|summary\s*of\s*benefits|annual\s*notice\s*of\s*change|"
    r"star\s*ratings?\s*(report|summary)|enrollment\s*(form|application)|"
    r"notice\s*of\s*privacy\s*practices|provider\s*manual|"
    r"explanation\s*of\s*benefits", re.I)

CONTRACT_TOKEN_RE = re.compile(r"\b([HRSE])\s?(\d{4})\s?[-–—]?\s?(\d{3})?\b")

_NAME_STOP = {
    "the", "of", "and", "a", "an", "for", "plan", "plans", "inc", "llc",
    "health", "healthcare", "insurance", "company", "group", "medicare",
    "advantage", "hmo", "ppo", "pdp", "pos", "snp", "rx", "part", "d",
}


# --------------------------------------------------------------------------
# Text extraction
# --------------------------------------------------------------------------
def _open_pdf(data: bytes):
    try:
        import pymupdf as _fitz  # PyMuPDF >= 1.24
    except Exception:  # pragma: no cover - older PyMuPDF
        import fitz as _fitz
    return _fitz.open(stream=data, filetype="pdf")


def pdf_pages_text(data: bytes, max_pages: int = PDF_MAX_PAGES) -> Tuple[List[str], int]:
    """(page texts for the first `max_pages`, total page count).

    Raises nothing: a non-PDF served with a PDF content-type comes back as
    ([], 0) so the caller can fall back to a text interpretation.
    """
    try:
        doc = _open_pdf(data)
    except Exception:
        return [], 0
    try:
        total = doc.page_count
        pages = []
        for i in range(min(total, max_pages)):
            try:
                pages.append(doc[i].get_text("text") or "")
            except Exception:
                pages.append("")
        return pages, total
    finally:
        try:
            doc.close()
        except Exception:
            pass


def html_to_text(data: Union[bytes, str]) -> str:
    raw = data.decode("utf-8", "replace") if isinstance(data, bytes) else data
    try:
        from bs4 import BeautifulSoup
        try:
            soup = BeautifulSoup(raw, "lxml")
        except Exception:  # pragma: no cover
            soup = BeautifulSoup(raw, "html.parser")
        for tag in soup(["script", "style", "noscript"]):
            tag.decompose()
        # Keep table structure visible to the row heuristics.
        for cell in soup.find_all(["td", "th"]):
            cell.insert_after("   ")
        for row in soup.find_all(["tr", "li", "p", "div", "br", "h1", "h2", "h3"]):
            row.insert_after("\n")
        return soup.get_text(" ")
    except Exception:  # pragma: no cover
        return re.sub(r"<[^>]+>", " ", raw)


def xlsx_to_text(data: bytes, max_cells: int = 20000) -> str:
    """Shared strings + first sheet's inline text, without openpyxl."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            chunks: List[str] = []
            names = zf.namelist()
            for name in ("xl/sharedStrings.xml",):
                if name in names:
                    chunks.append(zf.read(name).decode("utf-8", "replace"))
            for name in names:
                if name.startswith("xl/worksheets/sheet") and len(chunks) < 4:
                    chunks.append(zf.read(name).decode("utf-8", "replace")[:2_000_000])
            xml = "\n".join(chunks)
            text = re.sub(r"<[^>]+>", " ", xml)
            return re.sub(r"\s{3,}", "\n", text)[:max_cells * 40]
    except Exception:
        return ""


def extract_text(payload: Union[bytes, str], kind: str = "unknown",
                 max_pages: int = PDF_MAX_PAGES) -> Tuple[str, List[str], int]:
    """Returns (text, page_texts, page_count) for any supported payload.

    Content sniffing wins over the declared `kind`, which is how a login page
    served as `application/pdf` is handled gracefully instead of exploding.
    """
    if isinstance(payload, str):
        text = payload
        if kind == "html" or re.search(r"<\s*(html|body|table|div)\b", text[:4000], re.I):
            text = html_to_text(text)
        return text, [text], 1

    data = payload or b""
    if data[:5] == b"%PDF-" or kind == "pdf":
        pages, total = pdf_pages_text(data, max_pages)
        if pages:
            return "\n".join(pages), pages, total
        # Declared PDF but not one: fall through to text handling.
    if data[:2] == b"PK" and (kind in ("xlsx", "unknown") or b"xl/" in data[:4000]):
        text = xlsx_to_text(data)
        if text.strip():
            return text, [text], 1
    raw = data.decode("utf-8", "replace")
    if kind == "html" or re.search(r"<\s*(html|body|table)\b", raw[:4000], re.I):
        text = html_to_text(raw)
        return text, [text], 1
    return raw, [raw], 1


# --------------------------------------------------------------------------
# Normalization helpers
# --------------------------------------------------------------------------
def norm_text(value: str) -> str:
    return re.sub(r"\s+", " ", (value or "").lower())


def flatten(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (value or "").lower())


def name_tokens(value: str) -> List[str]:
    out = []
    for tok in re.split(r"[^a-z0-9]+", (value or "").lower()):
        if tok and len(tok) > 2 and tok not in _NAME_STOP and not tok.isdigit():
            out.append(tok)
    return out


def strip_ids(name: str) -> str:
    name = re.sub(r"[HRSE]\d{4}[-\s_]?\d{3}([-\s_]?\d{3})?", " ", name or "", flags=re.I)
    return " ".join(name.split())


def contract_spellings(contract_id: Optional[str], plan_id: Optional[str],
                       segment_id: Optional[str] = None) -> List[str]:
    if not contract_id:
        return []
    out = [contract_id]
    if plan_id:
        pid = str(plan_id).zfill(3)
        for sep in ("-", " ", "", "_", "/"):
            out.append(f"{contract_id}{sep}{pid}")
        if segment_id:
            seg = str(segment_id).zfill(3)
            for sep in ("-", " ", "", "_"):
                out.append(f"{contract_id}{sep}{pid}{sep}{seg}")
    seen, uniq = set(), []
    for tok in out:
        if tok.lower() not in seen:
            seen.add(tok.lower())
            uniq.append(tok)
    return uniq


# --------------------------------------------------------------------------
# Structural "is this a drug list?" check
# --------------------------------------------------------------------------
def drug_list_score(pages: Sequence[str], kind: str = "pdf") -> Tuple[float, List[str]]:
    """0..1 confidence that the content is a covered-drug list."""
    reasons: List[str] = []
    window = "\n".join(pages[:STRUCT_MAX_PAGES]) if pages else ""
    if not window.strip():
        return 0.0, ["no extractable text"]

    header_drug = bool(DRUG_HEADER_RE.search(window))
    header_tier = bool(TIER_HEADER_RE.search(window))
    header_req = bool(REQ_HEADER_RE.search(window))
    says_formulary = bool(FORMULARY_WORD_RE.search(window))

    score = 0.0
    if header_drug and (header_tier or header_req):
        score = 1.0
        reasons.append("drug-list column headers present")
    elif header_drug and says_formulary:
        score = 0.75
        reasons.append("drug name header + formulary wording")
    elif header_tier and header_req and says_formulary:
        score = 0.7
        reasons.append("tier + requirements headers")

    # Row-density fallback: many lines that look like "DRUGNAME ... 2".
    lines = [ln.strip() for ln in window.splitlines() if ln.strip()]
    if lines:
        drugish = sum(1 for ln in lines
                      if DOSAGE_FORM_RE.search(ln) or DRUG_ROW_RE.match(ln))
        density = drugish / len(lines)
        if density >= 0.25:
            score = max(score, 0.85)
            reasons.append(f"drug-row density {density:.2f}")
        elif density >= 0.12:
            score = max(score, 0.55)
            reasons.append(f"drug-row density {density:.2f}")
        elif density >= 0.05:
            score = max(score, 0.3)
            reasons.append(f"weak drug-row density {density:.2f}")

    if score == 0.0 and says_formulary:
        score = 0.2
        reasons.append("mentions a formulary but shows no drug rows")
    if score == 0.0:
        reasons.append("no drug-list structure found")
    return min(1.0, score), reasons


# --------------------------------------------------------------------------
# The verifier
# --------------------------------------------------------------------------
def verify_document(plan: Plan,
                    doc_bytes_or_text: Union[bytes, str],
                    url: str = "",
                    kind: str = "unknown",
                    settings: Optional[Settings] = None,
                    title: Optional[str] = None,
                    weights: Optional[Dict[str, float]] = None) -> Verification:
    s = settings or get_settings()
    w = dict(VERIFY_WEIGHTS)
    if weights:
        w.update(weights)

    text, pages, page_count = extract_text(doc_bytes_or_text, kind)
    body = norm_text(text)
    flat = flatten(text)
    url_low = (url or "").lower()
    url_flat = flatten(url or "")
    head = norm_text("\n".join(pages[:2]))[:4000] if pages else body[:4000]
    haystack = f"{body} {url_low} {norm_text(title or '')}"

    signals: Dict[str, float] = {}
    reasons: List[str] = []
    matched: List[str] = []

    if not text.strip():
        signals["not_a_document"] = 1.0
        reasons.append("document had no extractable text")
        conf = max(0.0, w["not_a_document"])
        return Verification(verified=False, confidence=0.0, signals=signals,
                            reasons=reasons, matched_tokens=matched)

    # -- 1. contract / plan token -------------------------------------------
    key = plan.key
    spellings = contract_spellings(key.contract_id, key.plan_id, key.segment_id)
    contract_hit = 0.0
    if spellings:
        full = [t for t in spellings if t.lower() != (key.contract_id or "").lower()]
        for tok in full:
            if flatten(tok) and (flatten(tok) in flat or flatten(tok) in url_flat):
                contract_hit = 1.0
                matched.append(tok)
                break
        if contract_hit == 0.0 and key.contract_id:
            cid = key.contract_id.lower()
            if re.search(rf"\b{re.escape(cid)}\b", body) or cid in url_flat:
                contract_hit = 0.55
                matched.append(key.contract_id)
                reasons.append("contract id present but not the PBP")
        if contract_hit:
            signals["contract_token"] = round(contract_hit, 3)
            reasons.append(f"contract token matched ({matched[-1]})")
        else:
            reasons.append("contract/plan token absent")
    elif key.hios_plan_id:
        hios = key.hios_plan_id.lower()
        for probe in (hios, hios[:10], hios[:5]):
            if probe and (probe in flat or probe in url_flat):
                signals["contract_token"] = 1.0 if probe == hios else 0.6
                matched.append(probe.upper())
                reasons.append(f"HIOS id matched ({probe.upper()})")
                break

    # -- contract mismatch penalty ------------------------------------------
    if key.contract_id and not signals.get("contract_token"):
        others = set()
        for m in CONTRACT_TOKEN_RE.finditer(text[:200_000]):
            token = f"{m.group(1).upper()}{m.group(2)}"
            if token != key.contract_id.upper():
                others.add(token)
        if others:
            signals["contract_mismatch"] = 1.0
            reasons.append("document names other contracts (" +
                           ", ".join(sorted(others)[:4]) + ") but not " +
                           key.contract_id)

    # -- 2. plan year --------------------------------------------------------
    year = str(key.plan_year)
    years_in_doc = {int(m) for m in re.findall(r"(?<!\d)(20\d{2})(?!\d)", head)}
    years_in_url = {int(m) for m in re.findall(r"(?<!\d)(20\d{2})(?!\d)", url_low)}
    if key.plan_year in years_in_doc or key.plan_year in years_in_url:
        signals["plan_year"] = 1.0
        matched.append(year)
        reasons.append(f"plan year {year} present")
    else:
        candidates = {y for y in (years_in_doc | years_in_url) if 2005 <= y <= key.plan_year + 3}
        if candidates:
            signals["wrong_year"] = 1.0
            reasons.append(f"document is for {sorted(candidates)} not {year}")
        else:
            reasons.append("no plan year found")

    # -- 3. plan name --------------------------------------------------------
    plan_name = strip_ids(plan.plan_name or "")
    if plan_name:
        target = " ".join(name_tokens(plan_name))
        probe = norm_text(f"{head} {norm_text(title or '')} {url_low.replace('-', ' ')}")
        ratio = fuzz.token_set_ratio(target, probe) / 100.0 if target else 0.0
        toks = name_tokens(plan_name)
        hits = [t for t in toks if t in probe]
        coverage = len(hits) / len(toks) if toks else 0.0
        score = max(coverage, ratio if coverage >= 0.5 else ratio * 0.6)
        if score >= 0.35:
            signals["plan_name"] = round(min(1.0, score), 3)
            matched.extend(hits[:5])
            reasons.append(f"plan-name overlap {score:.2f} ({','.join(hits[:4])})")

    # -- 4. payer / org name -------------------------------------------------
    payer_names = [n for n in (plan.payer_name, plan.parent_org) if n]
    best_payer = 0.0
    for name in payer_names:
        toks = name_tokens(name)
        if not toks:
            continue
        hits = [t for t in toks if t in haystack or t in url_flat]
        cov = len(hits) / len(toks)
        if cov > best_payer:
            best_payer = cov
            if hits:
                matched.extend(hits[:3])
    if best_payer >= 0.5:
        signals["payer_name"] = round(best_payer, 3)
        reasons.append(f"payer named in document ({best_payer:.2f})")

    # -- 5. formulary id -----------------------------------------------------
    if plan.formulary_id:
        fid = str(plan.formulary_id)
        if flatten(fid) and (flatten(fid) in flat or flatten(fid) in url_flat):
            signals["formulary_id"] = 1.0
            matched.append(fid)
            reasons.append(f"formulary id {fid} present")

    # -- 6. structural drug-list check --------------------------------------
    struct, struct_reasons = drug_list_score(pages, kind)
    if struct > 0:
        signals["drug_list_structure"] = round(struct, 3)
    reasons.extend(struct_reasons)

    # -- 7. state ------------------------------------------------------------
    states = sorted({g.state_code.upper() for g in plan.geo if g.state_code} |
                    ({key.state_code.upper()} if key.state_code else set()))
    if states:
        for code in states:
            name = _CODE_TO_STATE_NAME.get(code, "")
            if (name and name in body) or re.search(rf"\b{code.lower()}\b", head) \
                    or re.search(rf"[/\-_]{code.lower()}[/\-_.]", url_low):
                signals["state"] = 1.0
                matched.append(code)
                reasons.append(f"state {code} present")
                break

    # -- 8. wrong document type ---------------------------------------------
    title_zone = f"{head[:1500]} {norm_text(title or '')} {url_low}"
    if WRONG_DOC_RE.search(title_zone):
        # A real formulary may *mention* the EOC; only penalise when the
        # drug-list structure is not convincing.
        if struct < 0.75 or WRONG_DOC_RE.search(url_low):
            signals["wrong_document_type"] = 1.0
            reasons.append("looks like a different document type "
                           "(directory / EOC / SB / ANOC)")

    # -- weighted sum --------------------------------------------------------
    confidence = 0.0
    for name, value in signals.items():
        confidence += w.get(name, 0.0) * value
    confidence = round(max(0.0, min(1.0, confidence)), 4)

    verified = confidence >= s.verify_threshold
    # A document with no drug-list structure at all is never a formulary,
    # however many identifiers happen to match.
    if verified and signals.get("drug_list_structure", 0.0) < 0.2:
        verified = False
        reasons.append("rejected: identifiers matched but content is not a drug list")

    seen, uniq = set(), []
    for tok in matched:
        if tok.lower() not in seen:
            seen.add(tok.lower())
            uniq.append(tok)

    return Verification(verified=verified, confidence=confidence, signals=signals,
                        reasons=reasons, matched_tokens=uniq)


def summarize(verification: Verification) -> str:
    parts = [f"{k}={v}" for k, v in sorted(verification.signals.items())]
    return (f"confidence={verification.confidence} verified={verification.verified} "
            f"[{' '.join(parts)}]")
