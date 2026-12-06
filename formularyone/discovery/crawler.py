"""Generic payer-site crawler and the link scorer that steers it.

There is no per-payer crawling code anywhere: the crawler is a best-first
search over a payer's own hosts, ordered by `score_link`. The scorer is a
transparent additive model -- every point of score is attributable to a named
signal, so a bad ranking decision can be explained and the weight fixed.
"""
from __future__ import annotations

import heapq
import itertools
import json
import re
from dataclasses import dataclass, field
from typing import (Callable, Dict, Iterable, List, NamedTuple, Optional,
                    Sequence, Set, Tuple)
from urllib.parse import parse_qsl, urldefrag, urljoin, urlencode, urlparse, urlunparse

from bs4 import BeautifulSoup

from ..config import Settings, get_settings
from ..softfour import detect_soft_404
from ..geo import STATE_NAME_TO_CODE
from ..http import Fetcher, OfflineError, Response
from ..models import Candidate, Plan
from .registry import PayerRecipe

# --------------------------------------------------------------------------
# Scoring model. Tunable in one place: every number the crawler believes.
# --------------------------------------------------------------------------
SCORE_WEIGHTS: Dict[str, float] = {
    # positive: it looks like a drug list
    "base": 0.05,
    "formulary_term_url": 0.30,
    "formulary_term_anchor": 0.22,
    "drug_search_tool": 0.10,
    "plan_year": 0.16,
    "doc_pdf": 0.14,
    "doc_xlsx": 0.12,
    "contract_plan_token": 0.30,
    "contract_id_token": 0.12,
    "formulary_id_token": 0.18,
    "medicare_segment": 0.08,
    "part_d_segment": 0.08,
    "pharmacy_segment": 0.06,
    "plan_name_overlap": 0.10,
    "state_match": 0.05,
    "comprehensive": 0.06,
    # negative: it looks like something else, or the wrong year
    "abridged": -0.05,
    "wrong_year": -0.30,
    "archive": -0.25,
    "negative_doc_type": -0.35,
    "excluded_topic": -0.30,
    "off_lob": -0.10,
}

# A non-document page is only enqueued when it scores at least this much,
# unless its path looks like a hub that leads to drug lists.
PAGE_ENQUEUE_MIN: float = 0.12
# Documents below this are not even reported as candidates.
CANDIDATE_MIN: float = 0.18

FORMULARY_RE = re.compile(
    r"formular(y|ies)|drug[-_ ]?list|druglist|drug[-_ ]?guide|\bpdl\b|"
    r"preferred[-_ ]?drug|medication[-_ ]?(list|guide)|covered[-_ ]?drugs?|"
    r"prescription[-_ ]?drug[-_ ]?(list|guide)|drug[-_ ]?formulary|shelf",
    re.I)
DRUG_TOOL_RE = re.compile(r"find[-_ ]?a[-_ ]?drug|drug[-_ ]?search|price[-_ ]?a[-_ ]?drug|"
                          r"check[-_ ]?(your[-_ ])?(drug|medication)", re.I)
COMPREHENSIVE_RE = re.compile(r"comprehensive|complete[-_ ]?formulary|full[-_ ]?formulary", re.I)
ABRIDGED_RE = re.compile(r"abridg|abbreviat|partial[-_ ]?formulary|short[-_ ]?list", re.I)
NEGATIVE_DOC_RE = re.compile(
    r"provider[-_ ]?directory|pharmacy[-_ ]?directory|evidence[-_ ]?of[-_ ]?coverage|"
    r"\beoc\b|summary[-_ ]?of[-_ ]?benefits|\bsb\b[-_.]|annual[-_ ]?notice|\banoc\b|"
    r"star[-_ ]?rating|enrollment[-_ ]?form|dental|vision|hearing[-_ ]?aid|"
    r"nondiscrimination|privacy[-_ ]?notice|newsletter|appeal|grievance|"
    r"provider[-_ ]?manual|credential",
    re.I)
ARCHIVE_RE = re.compile(r"/archive|archived?|/prior[-_ ]?year|/past[-_ ]?plan|/history/", re.I)
MEDICARE_RE = re.compile(r"/medicare|medicare|\bma-?pd\b|advantage", re.I)
PART_D_RE = re.compile(r"part[-_ ]?d\b|\bpdp\b|prescription[-_ ]?drug", re.I)
PHARMACY_RE = re.compile(r"pharmac", re.I)
YEAR_RE = re.compile(r"(?<!\d)(19|20)\d{2}(?!\d)")
DOC_EXT_RE = re.compile(r"\.(pdf|xlsx|xlsm|xls|csv)(\?|#|$)", re.I)

# A hub page whose path suggests it will link onward to drug lists.
LEADS_TO_DRUG_LIST_RE = re.compile(
    r"pharmac|drug|formular|medicat|prescription|/medicare|/plans?/|plan[-_ ]?document|"
    r"member[-_ ]?resource|/resources?/|/documents?/|/materials?/|/tools?/|/part-d",
    re.I)

SKIP_SCHEMES = ("mailto:", "tel:", "javascript:", "sms:", "fax:", "data:", "callto:")

TRACKING_PARAMS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "utm_id", "utm_source_platform", "gclid", "fbclid", "msclkid", "mc_cid",
    "mc_eid", "_ga", "_gl", "igshid", "ref", "referrer", "cid", "s_cid",
    "yclid", "dclid", "wbraid", "gbraid", "ttclid", "sc_camp", "trk",
}

_STOP_WORDS = {
    "the", "of", "and", "a", "an", "for", "plan", "plans", "health", "hmo",
    "ppo", "pdp", "snp", "medicare", "advantage", "inc", "llc", "group",
    "pos", "hmo-pos", "part", "d", "c", "with", "rx",
}


class LinkScore(NamedTuple):
    """Tuple-unpackable (`score, signals = score_link(...)`) and attributed."""
    score: float
    signals: List[str]
    detail: Dict[str, float] = {}  # type: ignore[assignment]


# --------------------------------------------------------------------------
# URL normalization
# --------------------------------------------------------------------------
def normalize_url(url: str, base: Optional[str] = None) -> str:
    """Canonical form used for dedupe: no fragment, no tracking params,
    query params sorted, default port and trailing `index.html` dropped."""
    if not url:
        return ""
    url = url.strip()
    if base:
        url = urljoin(base, url)
    url, _ = urldefrag(url)
    parsed = urlparse(url)
    scheme = (parsed.scheme or "https").lower()
    netloc = parsed.netloc.lower()
    if netloc.endswith(":80") and scheme == "http":
        netloc = netloc[:-3]
    elif netloc.endswith(":443") and scheme == "https":
        netloc = netloc[:-4]
    path = re.sub(r"/{2,}", "/", parsed.path or "/")
    if path.endswith(("/index.html", "/index.htm", "/default.aspx")):
        path = path.rsplit("/", 1)[0] + "/"
    if len(path) > 1 and path.endswith("/") and "." not in path.rsplit("/", 2)[-2:][0]:
        pass  # keep the trailing slash; it is meaningful on many CMSes
    pairs = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True)
             if k.lower() not in TRACKING_PARAMS]
    query = urlencode(sorted(pairs))
    return urlunparse((scheme, netloc, path or "/", "", query, ""))


#: Path shapes that serve a real document with NO usable file extension.
#:
#: Evidence from the 2026-09 seed audits, all fetched and confirmed to render
#: as ordinary tiered drug lists:
#:
#:   Molina          .../-/media/Molina/.../MI001-2026-SNP-FORMULARY-EN-508
#:   UnitedHealthcare .../medicare/alphadog/PDEX26PD0348627_001
#:   Martin's Point  .../-/media/Files/ga/2026/formularies/prime.ashx
#:   VIVA Health     .../files/general/2026-viva-...-list-of-covered-drugs
#:
#: None of those ends in `.pdf`. A crawler that decides "is this a document?"
#: from the extension drops every one of them, however correct its seeds are
#: -- which is why repairing the seed list alone was not sufficient.
#:
#: The test is deliberately a *path* signal rather than a keyword one. Matching
#: on words like "formulary" would classify a payer's formulary landing page
#: (Clover's `/members/formulary`) as a document and spend a fetch proving it
#: is a web page; a `/files/`, `/documents/` or media-handler segment means the
#: site is serving an artefact from a document store.
_DOC_PATH_RE = re.compile(
    r"/(?:-|~)/media/"                       # Sitecore/AEM media handler
    r"|/alphadog/"                            # UHC's document service
    r"|/(?:files|documents|docs|media|assets|downloads?)/"
    r"|/content/dam/",                        # AEM asset tree
    re.I)

#: Things served from those same paths that are definitely not drug lists.
_ASSET_EXT_RE = re.compile(
    r"\.(?:jpe?g|png|gif|svg|webp|ico|css|js|woff2?|ttf|eot|mp4|mov|zip)(?:\?|$)",
    re.I)

#: Extensions that mean "this is a web page", so it belongs to the crawler's
#: link extractor rather than to the document pipeline. `.ashx` is absent on
#: purpose: it is a handler, and Martin's Point serves a real PDF through one.
_PAGE_EXT_RE = re.compile(r"\.(?:html?|aspx|php|jsp|cfm)(?:\?|$)", re.I)


def is_document_url(url: str) -> bool:
    if DOC_EXT_RE.search(urlparse(url).path or "") or DOC_EXT_RE.search(url):
        return True
    if _ASSET_EXT_RE.search(url) or _PAGE_EXT_RE.search(url):
        return False
    return bool(_DOC_PATH_RE.search(url))


def doc_kind_for_url(url: str) -> str:
    m = DOC_EXT_RE.search(urlparse(url).path or "") or DOC_EXT_RE.search(url)
    if not m:
        # No extension to go on. If the path is one of the known
        # document-serving shapes, say so honestly -- "unknown" makes the
        # fetcher sniff the content type rather than assume a web page.
        if is_document_url(url):
            return "unknown"
        return "html"
    ext = m.group(1).lower()
    return {"pdf": "pdf", "xlsx": "xlsx", "xlsm": "xlsx", "xls": "xlsx",
            "csv": "csv"}.get(ext, "unknown")


# --------------------------------------------------------------------------
# Link scoring
# --------------------------------------------------------------------------
def _plan_tokens(plan: Plan) -> List[str]:
    toks = []
    for tok in re.split(r"[^a-z0-9]+", (plan.plan_name or "").lower()):
        if tok and tok not in _STOP_WORDS and len(tok) > 2 and not tok.isdigit():
            toks.append(tok)
    return toks


def _plan_states(plan: Plan) -> List[str]:
    codes = {g.state_code.upper() for g in plan.geo if g.state_code}
    if plan.key.state_code:
        codes.add(plan.key.state_code.upper())
    return sorted(codes)


def contract_variants(contract_plan: Optional[str], contract_id: Optional[str] = None,
                      segment_id: Optional[str] = None) -> List[str]:
    """`H4882-009` -> the spellings payers actually use in URLs and PDFs."""
    out: List[str] = []
    if contract_plan:
        cid, _, pid = contract_plan.partition("-")
        for sep in ("-", " ", "", "_"):
            out.append(f"{cid}{sep}{pid}")
        if segment_id:
            for sep in ("-", " ", "", "_"):
                out.append(f"{cid}{sep}{pid}{sep}{str(segment_id).zfill(3)}")
    if contract_id:
        out.append(contract_id)
    seen, uniq = set(), []
    for tok in out:
        low = tok.lower()
        if low and low not in seen:
            seen.add(low)
            uniq.append(tok)
    return uniq


def score_link(url: str, anchor_text: Optional[str] = None,
               plan: Optional[Plan] = None,
               payer: Optional[PayerRecipe] = None,
               weights: Optional[Dict[str, float]] = None) -> LinkScore:
    """Additive, auditable 0..1 score for "is this the plan's drug list?".

    Returns the score plus the names of every signal that contributed, so the
    ranking of any candidate can be explained after the fact.
    """
    w = dict(SCORE_WEIGHTS)
    if weights:
        w.update(weights)
    anchor = anchor_text or ""
    path_and_query = url
    try:
        parsed = urlparse(url)
        path_and_query = f"{parsed.path}?{parsed.query}"
    except Exception:
        pass
    blob = f"{path_and_query} {anchor}"

    signals: List[str] = []
    detail: Dict[str, float] = {}

    def add(name: str, mult: float = 1.0) -> None:
        value = w.get(name, 0.0) * mult
        if not value:
            return
        signals.append(name)
        detail[name] = round(value, 4)

    add("base")

    if FORMULARY_RE.search(path_and_query):
        add("formulary_term_url")
    if anchor and FORMULARY_RE.search(anchor):
        add("formulary_term_anchor")
    if DRUG_TOOL_RE.search(blob):
        add("drug_search_tool")
    if COMPREHENSIVE_RE.search(blob):
        add("comprehensive")
    if ABRIDGED_RE.search(blob):
        add("abridged")

    kind = doc_kind_for_url(url)
    if kind == "pdf":
        add("doc_pdf")
    elif kind in ("xlsx", "csv"):
        add("doc_xlsx")

    if MEDICARE_RE.search(blob):
        add("medicare_segment")
    if PART_D_RE.search(blob):
        add("part_d_segment")
    if PHARMACY_RE.search(blob):
        add("pharmacy_segment")

    # -- year -------------------------------------------------------------
    years = {int(m.group(0)) for m in YEAR_RE.finditer(blob)}
    if plan is not None:
        target = plan.key.plan_year
        if target in years:
            add("plan_year")
        elif years and all(y != target for y in years):
            # only penalise plausible plan years, not random numbers
            plausible = [y for y in years if 2000 <= y <= target + 3]
            if plausible:
                add("wrong_year")
    if ARCHIVE_RE.search(blob):
        add("archive")

    if NEGATIVE_DOC_RE.search(blob):
        add("negative_doc_type")

    # -- plan identity ------------------------------------------------------
    if plan is not None:
        cp = plan.key.medicare_contract_plan()
        flat = re.sub(r"[^a-z0-9]", "", blob.lower())
        hit_cp = False
        for variant in contract_variants(cp, None, plan.key.segment_id):
            if re.sub(r"[^a-z0-9]", "", variant.lower()) in flat:
                hit_cp = True
                break
        if hit_cp:
            add("contract_plan_token")
        elif plan.key.contract_id and plan.key.contract_id.lower() in blob.lower():
            add("contract_id_token")
        if plan.formulary_id and str(plan.formulary_id).lower() in blob.lower():
            add("formulary_id_token")

        toks = _plan_tokens(plan)
        if toks:
            hits = sum(1 for t in toks if t in blob.lower())
            if hits:
                add("plan_name_overlap", min(1.0, hits / max(1, len(toks)) * 1.5))

        states = _plan_states(plan)
        low = blob.lower()
        for code in states:
            name = next((n for n, c in STATE_NAME_TO_CODE.items() if c == code), None)
            if (name and name in low) or re.search(rf"[/\-_]{code.lower()}[/\-_.]", low):
                add("state_match")
                break

        lob = plan.key.lob
        if lob.startswith("medicare") and re.search(r"medicaid|/employer|small[-_ ]business", low):
            add("off_lob")
        if lob == "medicaid" and re.search(r"/medicare|medicare[-_ ]advantage", low):
            add("off_lob")

    if payer is not None:
        pattern = payer.exclude_hit(url, anchor)
        if pattern and "negative_doc_type" not in signals:
            add("excluded_topic")

    total = sum(detail.values())
    return LinkScore(max(0.0, min(1.0, round(total, 4))), signals, detail)


# --------------------------------------------------------------------------
# Link extraction
# --------------------------------------------------------------------------
_JSON_URL_RE = re.compile(
    r"""["'](?:https?://[^"'\s\\]+?|/[^"'\s\\]*?)\.(?:pdf|xlsx|xls|csv)(?:\?[^"'\s\\]*)?["']""",
    re.I)


def extract_links(html: str, base_url: str) -> List[Tuple[str, str]]:
    """(absolute_url, anchor_text) pairs from anchors, `data-href` style
    attributes and PDF URLs embedded in inline JSON/script blobs."""
    out: List[Tuple[str, str]] = []
    seen: Set[str] = set()

    def push(raw: Optional[str], text: str = "") -> None:
        if not raw:
            return
        raw = raw.strip()
        low = raw.lower()
        if not raw or low.startswith(SKIP_SCHEMES) or low.startswith("#"):
            return
        try:
            absolute = urljoin(base_url, raw)
        except Exception:
            return
        if not absolute.lower().startswith(("http://", "https://")):
            return
        key = normalize_url(absolute) + "|" + (text or "").strip().lower()[:80]
        if key in seen:
            return
        seen.add(key)
        out.append((absolute, " ".join((text or "").split())[:200]))

    try:
        soup = BeautifulSoup(html or "", "lxml")
    except Exception:  # pragma: no cover - lxml is a hard dep
        soup = BeautifulSoup(html or "", "html.parser")

    for tag in soup.find_all(["a", "area", "link"]):
        text = tag.get_text(" ", strip=True) or ""
        if not text:
            text = " ".join(filter(None, [tag.get("title") or "",
                                          tag.get("aria-label") or "",
                                          tag.get("download") if isinstance(tag.get("download"), str) else ""]))
        push(tag.get("href"), text)
        for attr in ("data-href", "data-url", "data-file", "data-document",
                     "data-pdf", "data-link", "data-download-url"):
            push(tag.get(attr), text)

    for tag in soup.find_all(attrs={"data-href": True}):
        push(tag.get("data-href"), tag.get_text(" ", strip=True))
    for tag in soup.find_all(attrs={"data-url": True}):
        push(tag.get("data-url"), tag.get_text(" ", strip=True))
    for tag in soup.find_all(["iframe", "embed", "object"]):
        push(tag.get("src") or tag.get("data"), tag.get("title") or "")

    # Inline JSON blobs: {"url":"/x/y.pdf"} , "href":"...xlsx"
    for script in soup.find_all("script"):
        body = script.string or script.get_text() or ""
        if not body or len(body) > 400_000:
            continue
        for match in _JSON_URL_RE.finditer(body):
            push(match.group(0).strip("\"'"), "")
        # also mine label/url object pairs for anchor text
        for m in re.finditer(r'\{[^{}]{0,400}?\}', body):
            chunk = m.group(0)
            if ".pdf" not in chunk.lower() and ".xlsx" not in chunk.lower():
                continue
            try:
                obj = json.loads(chunk)
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            url = next((v for k, v in obj.items()
                        if isinstance(v, str) and DOC_EXT_RE.search(v)), None)
            label = next((v for k, v in obj.items()
                          if isinstance(v, str) and k.lower() in
                          ("title", "label", "name", "text", "linktext")), "")
            push(url, label)
    return out


# --------------------------------------------------------------------------
# Crawler
# --------------------------------------------------------------------------
@dataclass
class CrawlStats:
    pages_fetched: int = 0
    pages_skipped: int = 0
    links_seen: int = 0
    documents_found: int = 0
    robots_blocked: int = 0
    #: Pages that answered 200 but were really not-found pages, and the
    #: payers that turned out to be out of business. Kept separate from
    #: `errors` because neither is an error -- they are findings, and they
    #: are the difference between "this crawler is weak" and "this URL is
    #: dead".
    soft_404s: List[str] = field(default_factory=list)
    defunct_notices: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)


class SiteCrawler:
    """Bounded best-first crawl of a payer's own hosts."""

    def __init__(self, fetcher: Fetcher, settings: Optional[Settings] = None,
                 weights: Optional[Dict[str, float]] = None):
        self.fetcher = fetcher
        self.s = settings or getattr(fetcher, "s", None) or get_settings()
        self.weights = weights

    # -- politeness ----------------------------------------------------------
    def _robots_ok(self, url: str) -> bool:
        if not self.s.respect_robots or self.s.offline:
            return True
        try:
            return self.fetcher.robots_allows(url)
        except Exception:
            return True

    def _host_ok(self, url: str, payer: Optional[PayerRecipe],
                 extra_hosts: Sequence[str] = ()) -> bool:
        host = (urlparse(url).netloc or "").lower().split(":")[0]
        if not host:
            return False
        for allowed in extra_hosts:
            allowed = allowed.lower().lstrip(".")
            if host == allowed or host.endswith("." + allowed):
                return True
        if payer is None:
            return False
        return payer.host_allowed(url)

    # -- main ----------------------------------------------------------------
    def crawl(self, plan: Plan, payer: PayerRecipe,
              seeds: Optional[Sequence[str]] = None,
              max_pages: Optional[int] = None,
              max_depth: Optional[int] = None,
              extra_hosts: Sequence[str] = (),
              stats: Optional[CrawlStats] = None,
              on_response: Optional[Callable[[str, int, "Response"], None]] = None
              ) -> List[Candidate]:
        """Return document candidates, best first.

        `on_response(url, depth, response)` is called for every page actually
        fetched. The resolver uses it to notice a seed (depth 0) that 404s so
        the seed store can retire it -- the crawler itself stays stateless.
        """
        max_pages = self.s.crawl_max_pages if max_pages is None else max_pages
        max_depth = self.s.crawl_max_depth if max_depth is None else max_depth
        stats = stats if stats is not None else CrawlStats()

        seed_urls = list(seeds) if seeds else list(payer.seeds)
        if not seed_urls:
            seed_urls = [f"https://{d}/" for d in payer.domains[:2]]
        # Templated direct hits are worth visiting first when they exist.
        counter = itertools.count()
        frontier: List[Tuple[float, int, int, str, str]] = []
        visited: Set[str] = set()
        candidates: Dict[str, Candidate] = {}

        def push_page(url: str, anchor: str, depth: int, prior: float) -> None:
            norm = normalize_url(url)
            if not norm or norm in visited:
                return
            heapq.heappush(frontier, (-prior, next(counter), depth, url, anchor))

        for seed in seed_urls:
            push_page(seed, "seed", 0, 1.0)

        while frontier and stats.pages_fetched < max_pages:
            neg_prior, _, depth, url, anchor = heapq.heappop(frontier)
            norm = normalize_url(url)
            if norm in visited:
                continue
            visited.add(norm)
            if not self._host_ok(url, payer, extra_hosts):
                stats.pages_skipped += 1
                continue
            if not self._robots_ok(url):
                stats.robots_blocked += 1
                continue
            try:
                resp = self.fetcher.get(url)
            except OfflineError as exc:
                stats.pages_skipped += 1
                stats.errors.append(str(exc))
                continue
            except Exception as exc:  # pragma: no cover - defensive
                stats.errors.append(f"{type(exc).__name__}: {exc}")
                continue
            if on_response is not None:
                try:
                    on_response(url, depth, resp)
                except Exception:  # an observer must never break the crawl
                    pass
            if not resp.ok:
                stats.pages_skipped += 1
                continue
            stats.pages_fetched += 1
            if resp.guess_kind() != "html":
                # A seed that turned out to be a document.
                self._offer(candidates, resp.final_url or url, anchor, plan, payer,
                            referrer=None, stats=stats)
                continue

            # A 200 is not proof a page exists. alignmenthealthplan.com,
            # ambetterhealth.com and molinahealthcare.com all answer 200 with
            # full site chrome for missing URLs, so a status check passes and
            # the crawler then scores and follows the links on a not-found
            # page -- spending budget, and risking verifying a candidate
            # document off it. Recognise it and stop here instead.
            verdict = detect_soft_404(resp.text, status=200,
                                      url=resp.final_url or url)
            if verdict:
                stats.pages_skipped += 1
                if verdict.defunct:
                    stats.defunct_notices.append(verdict.reason)
                else:
                    stats.soft_404s.append(verdict.reason)
                continue

            try:
                links = extract_links(resp.text, resp.final_url or url)
            except Exception as exc:  # pragma: no cover - defensive
                stats.errors.append(f"parse: {exc}")
                continue
            stats.links_seen += len(links)

            for link_url, link_text in links:
                if not self._host_ok(link_url, payer, extra_hosts):
                    continue
                scored = score_link(link_url, link_text, plan, payer, self.weights)
                if is_document_url(link_url):
                    self._offer(candidates, link_url, link_text, plan, payer,
                                referrer=resp.final_url or url, stats=stats,
                                scored=scored)
                    continue
                if depth + 1 > max_depth:
                    continue
                norm_link = normalize_url(link_url)
                if norm_link in visited:
                    continue
                hub = bool(LEADS_TO_DRUG_LIST_RE.search(urlparse(link_url).path or ""))
                if "negative_doc_type" in scored.signals or "excluded_topic" in scored.signals:
                    continue
                if scored.score >= PAGE_ENQUEUE_MIN or hub:
                    # depth-decayed priority keeps the search shallow-first
                    prior = scored.score * (0.85 ** (depth + 1)) + (0.05 if hub else 0.0)
                    push_page(link_url, link_text, depth + 1, prior)

        ranked = sorted(candidates.values(), key=lambda c: -c.prior)
        stats.documents_found = len(ranked)
        return ranked

    # -- helpers -------------------------------------------------------------
    def _offer(self, sink: Dict[str, Candidate], url: str, anchor: str,
               plan: Plan, payer: Optional[PayerRecipe],
               referrer: Optional[str], stats: CrawlStats,
               scored: Optional[LinkScore] = None,
               method: str = "site_crawl") -> None:
        norm = normalize_url(url)
        if not norm:
            return
        scored = scored or score_link(url, anchor, plan, payer, self.weights)
        if scored.score < CANDIDATE_MIN:
            return
        existing = sink.get(norm)
        if existing is not None and existing.prior >= scored.score:
            return
        sink[norm] = Candidate(
            url=url, method=method, anchor_text=anchor or None,
            prior=scored.score, referrer=referrer,
            notes="signals: " + ",".join(scored.signals),
        )


def rank_candidates(candidates: Iterable[Candidate], plan: Plan,
                    payer: Optional[PayerRecipe] = None) -> List[Candidate]:
    """Re-score a heterogeneous candidate pool onto one scale."""
    out = []
    for cand in candidates:
        scored = score_link(cand.url, cand.anchor_text, plan, payer)
        cand = cand.model_copy(update={"prior": max(cand.prior, scored.score)})
        if not cand.notes:
            cand.notes = "signals: " + ",".join(scored.signals)
        out.append(cand)
    return sorted(out, key=lambda c: -c.prior)
