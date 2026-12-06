"""Ingestion of the CMS Part D Prescription Drug Plan Formulary PUF.

The Part D Public Use Files are the spine of the Medicare plan universe: they
are free, unauthenticated, and give a complete (plan x county) enrollment
geography plus the full formulary content behind every ``FORMULARY_ID``.

Two series are published:

``monthly``    ``YYYY.YYYYMMDD.zip``      (8 files)
``quarterly``  ``SPUF_YYYY_YYYYMMDD.zip`` (9 files -- adds Pricing)

In both names the leading ``YYYY`` is the **contract year** and the trailing
eight digits are the **posted date**.  The actual download URLs live under an
unpredictable UUID path on ``data.cms.gov`` and therefore cannot be templated;
``data.cms.gov`` is a JavaScript single-page app and yields nothing useful to a
scraper.  The reliable machine-readable index is the data.gov CKAN mirror,
which is what :meth:`CmsPartDSource.discover_releases` queries.  When CKAN is
unreachable the source falls back to pinned URLs in ``config/sources.yaml``.

Semantics this module is careful about
--------------------------------------
* ``COUNTY_CODE`` in the PUF is an **SSA** state/county code, not FIPS.  Both
  are five digits, so a naive join silently produces plausible garbage.  Every
  county is converted through :meth:`GeoIndex.fips_for_ssa` and *both* codes are
  stored on :class:`GeoScope`.  A code missing from the crosswalk is stored with
  ``county_fips=None`` and counted in the ``geo_unmapped`` statistic -- never
  guessed.
* Contract prefix determines the line of business: ``H``/``R`` are Medicare
  Advantage, ``S`` is stand-alone Part D.  Regional MA (``R``) contracts carry
  an ``MA_REGION_CODE`` and PDPs (``S``) a ``PDP_REGION_CODE`` instead of a
  county; those regions are expanded to their member counties using the
  Geographic Locator file that ships in the same zip.
* Formulary content is keyed by ``FORMULARY_ID`` alone.  Thousands of plans
  share a few hundred formularies, so drug rows are written **once per
  formulary**, never duplicated per plan.
* ``PLAN_SUPPRESSED_YN='Y'`` plans legitimately have no formulary rows.  They
  are recorded with ``attrs['suppressed'] = True`` so that downstream code does
  not mistake "suppressed" for "covers nothing".
* ``RXCUI`` arrives as a space/zero padded ``Char(8)``.  It is normalised to an
  unpadded integer string, otherwise every join to RxNorm returns zero rows.

Everything streams: members are read through ``zipfile.ZipFile.open`` wrapped in
a ``TextIOWrapper`` and a ``csv.DictReader``; nothing calls ``read()`` on a whole
member.  Database writes are batched at :data:`BATCH_SIZE` rows.

Files that have no home in the platform schema (Pharmacy Network, Pricing) are
reported in ``files_seen``/``files_skipped`` but not loaded.
"""
from __future__ import annotations

import csv
import io
import json
import re
import uuid
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import (
    Any, Dict, Iterable, Iterator, List, Optional, Sequence, Set, Tuple, Union,
)

from ..config import Settings, get_settings, load_yaml
from ..discovery.registry import PayerRegistry, get_registry
from ..db import Store
from .ckan_html import DATASET_PAGES, parse_release_links
from ..geo import STATE_FIPS, GeoIndex, get_geo, state_code_from_any
from ..http import Fetcher, OfflineError
from ..models import DrugRecord, GeoScope, Plan, PlanKey, slugify

__all__ = [
    "ReleaseInfo", "CmsPartDSource", "BATCH_SIZE", "SOURCE_SYSTEM",
    "norm_header", "pick_column", "clean", "yn_to_bool", "clean_rxcui",
    "lob_for_contract",
]

SOURCE_SYSTEM = "cms_part_d_puf"
STAGE = "cms_part_d"
BATCH_SIZE = 5000

CKAN_ENDPOINT = "https://catalog.data.gov/api/3/action/package_show"
CKAN_SLUGS = {
    "monthly": "monthly-prescription-drug-plan-formulary-and-pharmacy-network-information",
    "quarterly": ("quarterly-prescription-drug-plan-formulary-pharmacy-network-"
                  "and-pricing-information"),
}

#: ``(logical name, regex patterns)`` used to discover members inside a release
#: zip.  The file names change between releases, so nothing is hard-coded; the
#: member's base name is lower-cased and every run of non-alphanumerics is
#: collapsed to a single space before matching.  Order matters: the first
#: logical entry whose pattern matches wins.
MEMBER_PATTERNS: List[Tuple[str, Tuple[str, ...]]] = [
    ("plan_info", (r"plan\s*information", r"\bplan\s*info\b")),
    ("basic_drugs", (r"basic\s*drugs?\s*formulary", r"\bbasic\s*drugs?\b")),
    ("excluded_drugs", (r"excluded\s*drugs?",)),
    ("indications", (r"indication\s*based\s*coverage", r"\bindication")),
    ("geo_locator", (r"geograph\w*\s*locator", r"\bgeo\s*locator\b")),
    ("beneficiary_cost", (r"benefic\w*\s*cost", r"\bbene\s*cost\b")),
    ("pharmacy_network", (r"pharmac\w*\s*networks?",)),
    ("pricing", (r"\bpricing\b",)),
]

#: Logical members that are recognised but deliberately not loaded (no schema
#: home in this platform).
UNLOADED_MEMBERS = frozenset({"pharmacy_network", "pricing"})

#: Suffixes that are never tabular data (record layouts, read-me PDFs, ...).
SKIP_SUFFIXES = frozenset({
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".zip", ".rtf", ".htm", ".html",
    ".png", ".jpg", ".jpeg", ".gif", ".ppt", ".pptx",
})

_RELEASE_NAME_RE = re.compile(
    r"(?:^|[/_])(?:spuf[_.])?(?P<year>(?:19|20)\d{2})[._](?P<posted>\d{8})",
    re.IGNORECASE)
_TRUE_TOKENS = frozenset({"Y", "YES", "TRUE", "T", "1"})
_FALSE_TOKENS = frozenset({"N", "NO", "FALSE", "F", "0"})
_MAX_WARNINGS = 500


# ---------------------------------------------------------------------------
# Small, shared value helpers (also imported by cms_landscape)
# ---------------------------------------------------------------------------
def norm_header(name: Optional[str]) -> str:
    """Normalise a column header: strip, upper-case, spaces/hyphens -> ``_``.

    ``" Prior Authorization YN "`` -> ``"PRIOR_AUTHORIZATION_YN"``.
    Byte-order marks and surrounding quotes are removed as well.
    """
    text = (name or "").replace("﻿", "").strip().strip('"').strip("'")
    text = text.strip().upper()
    text = re.sub(r"[\s\-]+", "_", text)
    text = re.sub(r"_+", "_", text)
    return text.strip("_")


def pick_column(fieldnames: Iterable[Optional[str]], candidates: Sequence[str],
                used: Optional[Set[str]] = None,
                allow_reverse: bool = True) -> Optional[str]:
    """Resolve a logical column to an actual header name.

    Matching is tried in three passes so that a specific candidate always beats
    a loose one: exact match, then "candidate contained in header", then
    "header contained in candidate".  Columns already claimed by an earlier
    logical name (``used``) are never returned twice.

    ``allow_reverse`` disables the third ("header contained in candidate")
    pass.  It exists for compound candidates built by joining several plain
    column names together (e.g. ``STATE_COUNTY_NAME``): the third pass would
    otherwise let that compound candidate steal a short, unrelated header that
    simply happens to be one of its pieces (``STATE`` or ``COUNTY`` alone),
    starving the real logical column that should have claimed it.
    """
    available = [f for f in fieldnames if f]
    claimed = used if used is not None else set()
    pool = [f for f in available if f not in claimed]
    for cand in candidates:
        if cand in pool:
            return cand
    for cand in candidates:
        hits = sorted((f for f in pool if cand in f), key=len)
        if hits:
            return hits[0]
    if not allow_reverse:
        return None
    for cand in candidates:
        hits = sorted((f for f in pool if f in cand), key=len, reverse=True)
        if hits:
            return hits[0]
    return None


def clean(value: Any) -> Optional[str]:
    """Strip a raw field; empty strings become ``None``."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def yn_to_bool(value: Any) -> Optional[bool]:
    """``Y``/``N`` (and friends) to a real boolean; blank stays ``None``."""
    text = clean(value)
    if text is None:
        return None
    upper = text.upper()
    if upper in _TRUE_TOKENS:
        return True
    if upper in _FALSE_TOKENS:
        return False
    return None


def clean_rxcui(value: Any) -> Optional[str]:
    """Unpad a ``Char(8)`` RXCUI to a bare integer string.

    ``"  00012345"`` -> ``"12345"``.  Non-numeric junk is returned stripped so
    that nothing is silently dropped, and an all-zero / blank field is ``None``.
    """
    text = clean(value)
    if text is None:
        return None
    if text.isdigit():
        unpadded = text.lstrip("0")
        return unpadded or None
    return text


def clean_ndc(value: Any) -> Optional[str]:
    """Strip an NDC of padding; keep the digits exactly as published."""
    text = clean(value)
    if text is None:
        return None
    return text


def to_int(value: Any) -> Optional[int]:
    """Best-effort integer parse used for tier numbers and contract years."""
    text = clean(value)
    if text is None:
        return None
    match = re.search(r"-?\d+", text)
    if not match:
        return None
    try:
        return int(match.group(0))
    except ValueError:  # pragma: no cover - re guarantees digits
        return None


def lob_for_contract(contract_id: Optional[str]) -> str:
    """Map a CMS contract id prefix to a :data:`models.LineOfBusiness`.

    ``H``/``R`` -> ``medicare_advantage`` (local and regional MA-PD),
    ``S`` -> ``medicare_pdp`` (stand-alone Part D).  Anything else (``E`` demo
    contracts, malformed ids) is ``other`` rather than a guess.
    """
    text = (contract_id or "").strip().upper()
    if not text:
        return "other"
    prefix = text[0]
    if prefix in ("H", "R"):
        return "medicare_advantage"
    if prefix == "S":
        return "medicare_pdp"
    return "other"


def _norm_region(value: Any) -> Optional[str]:
    """Normalise a region code (``"01"``/``"1"`` -> ``"1"``); ``0``/blank -> None."""
    text = clean(value)
    if text is None:
        return None
    if text.isdigit():
        stripped = text.lstrip("0")
        return stripped or None
    return text.upper()


def _pad_ssa(value: Any) -> Optional[str]:
    """Zero-pad an SSA state/county code to the canonical five digits."""
    text = clean(value)
    if text is None:
        return None
    if text.isdigit():
        text = text.zfill(5)
        return text if text != "00000" else None
    return text


# ---------------------------------------------------------------------------
# Release discovery
# ---------------------------------------------------------------------------
@dataclass
class ReleaseInfo:
    """One downloadable PUF release.

    Attributes:
        url: Fully qualified ``.zip`` URL (UUID path segment included).
        name: Release file name, e.g. ``SPUF_2026_20260701.zip``.
        posted: ``YYYYMMDD`` posting date parsed from the name, when present.
        contract_year: Contract year parsed from the name, when present.
        kind: ``"monthly"`` or ``"quarterly"``.
    """

    url: str
    name: str
    posted: Optional[str] = None
    contract_year: Optional[int] = None
    kind: str = "monthly"

    @property
    def sort_key(self) -> Tuple[str, int]:
        """Newest-first ordering key (posted date, then contract year)."""
        return (self.posted or "00000000", self.contract_year or 0)


def _release_from_url(url: str, kind: str, name: Optional[str] = None,
                      created: Optional[str] = None) -> ReleaseInfo:
    """Build a :class:`ReleaseInfo`, parsing year/posted date out of the name."""
    base = (name or url.rsplit("/", 1)[-1] or url).strip()
    match = _RELEASE_NAME_RE.search(base) or _RELEASE_NAME_RE.search(url)
    year: Optional[int] = None
    posted: Optional[str] = None
    if match:
        year = int(match.group("year"))
        posted = match.group("posted")
    if posted is None and created:
        digits = re.sub(r"[^0-9]", "", str(created))[:8]
        posted = digits if len(digits) == 8 else None
    resolved_kind = kind
    if re.search(r"\bspuf\b", base, re.IGNORECASE) or "spuf" in url.lower():
        resolved_kind = "quarterly"
    return ReleaseInfo(url=url, name=base, posted=posted, contract_year=year,
                       kind=resolved_kind)


# ---------------------------------------------------------------------------
# Zip member plumbing
# ---------------------------------------------------------------------------
def classify_member(member: str) -> Optional[str]:
    """Return the logical name of a zip member, or ``None`` if it is not data.

    Nested folders are supported (only the base name is inspected), record
    layout PDFs and other non-tabular attachments are rejected outright.
    """
    base = member.rsplit("/", 1)[-1]
    if not base or base.startswith(".") or member.startswith("__MACOSX"):
        return None
    lower = base.lower()
    for suffix in SKIP_SUFFIXES:
        if lower.endswith(suffix):
            return None
    probe = re.sub(r"[^a-z0-9]+", " ", lower).strip()
    for logical, patterns in MEMBER_PATTERNS:
        for pattern in patterns:
            if re.search(pattern, probe):
                return logical
    return None


def _detect_delimiter(zf: zipfile.ZipFile, member: str) -> str:
    """Sniff the field delimiter from the header line only (max 64 KiB read)."""
    with zf.open(member) as raw:
        head = raw.read(1 << 16)
    if not head:
        return "|"
    first = head.decode("utf-8-sig", "replace").splitlines()[0] if head else ""
    counts = {"|": first.count("|"), "\t": first.count("\t"), ",": first.count(",")}
    best = max(counts, key=lambda key: counts[key])
    return best if counts[best] > 0 else "|"


@contextmanager
def _open_table(zf: zipfile.ZipFile, member: str,
                delimiter: Optional[str] = None) -> Iterator[csv.DictReader]:
    """Stream a zip member as a ``csv.DictReader`` with normalised headers."""
    if delimiter is None:
        delimiter = _detect_delimiter(zf, member)
    raw = zf.open(member)
    try:
        text = io.TextIOWrapper(raw, encoding="utf-8-sig", errors="replace",
                                newline="")
        reader = csv.DictReader(text, delimiter=delimiter)
        if reader.fieldnames:
            reader.fieldnames = [norm_header(name) for name in reader.fieldnames]
        yield reader
    finally:
        raw.close()


class _GeoLocator:
    """Index of the Geographic Locator member: counties and region membership."""

    def __init__(self) -> None:
        self.counties: Dict[str, Dict[str, Optional[str]]] = {}
        self.ma_regions: Dict[str, List[str]] = {}
        self.pdp_regions: Dict[str, List[str]] = {}
        self.ma_region_names: Dict[str, str] = {}
        self.pdp_region_names: Dict[str, str] = {}

    def add(self, ssa: str, state_name: Optional[str], county: Optional[str],
            ma_code: Optional[str], ma_name: Optional[str],
            pdp_code: Optional[str], pdp_name: Optional[str]) -> None:
        """Record one locator row."""
        self.counties[ssa] = {
            "state_name": state_name, "county": county,
            "ma_region_code": ma_code, "pdp_region_code": pdp_code,
        }
        if ma_code:
            self.ma_regions.setdefault(ma_code, []).append(ssa)
            if ma_name:
                self.ma_region_names.setdefault(ma_code, ma_name)
        if pdp_code:
            self.pdp_regions.setdefault(pdp_code, []).append(ssa)
            if pdp_name:
                self.pdp_region_names.setdefault(pdp_code, pdp_name)

    @property
    def empty(self) -> bool:
        return not self.counties


# ---------------------------------------------------------------------------
# Source
# ---------------------------------------------------------------------------
class CmsPartDSource:
    """Discover, download and ingest CMS Part D formulary PUF releases."""

    def __init__(self, store: Store, fetcher: Fetcher,
                 settings: Optional[Settings] = None,
                 geo: Optional[GeoIndex] = None,
                 registry: Optional[PayerRegistry] = None) -> None:
        """Bind the source to a store, an HTTP fetcher, settings and geography.

        Args:
            store: Destination :class:`~formularyone.db.Store`.
            fetcher: Polite HTTP layer (also serves offline fixtures).
            settings: Runtime settings; ``get_settings()`` when omitted.
            geo: SSA/FIPS crosswalk; ``get_geo()`` when omitted.
            registry: Curated payer registry used to resolve ``payer_id``
                through a known payer before ever inventing one from the raw
                CMS contract name -- see the note in :meth:`ingest` (and its
                twin in ``cms_landscape.py``) about why a freeform CMS text
                column is not a safe identity key on its own.
        """
        self.store = store
        self.fetcher = fetcher
        self.settings = settings or get_settings()
        self.geo = geo if geo is not None else get_geo()
        self.registry = registry if registry is not None else get_registry()
        self._config = load_yaml("sources.yaml").get("cms_part_d", {}) or {}

    # -- configuration ---------------------------------------------------
    def _ckan_url(self, kind: str) -> Optional[str]:
        """CKAN ``package_show`` URL for the monthly or quarterly dataset."""
        slugs = dict(CKAN_SLUGS)
        slugs.update(self._config.get("ckan_slugs") or {})
        slug = slugs.get(kind)
        if not slug:
            return None
        endpoint = self._config.get("ckan_endpoint") or CKAN_ENDPOINT
        return "{0}?id={1}".format(endpoint, slug)

    def _fallback_releases(self, kind: str) -> List[ReleaseInfo]:
        """Pinned releases from ``config/sources.yaml`` (CKAN unreachable)."""
        out: List[ReleaseInfo] = []
        for entry in self._config.get("fallback_urls") or []:
            if isinstance(entry, str):
                url, entry_kind, name = entry, kind, None
            elif isinstance(entry, dict):
                url = entry.get("url")
                entry_kind = entry.get("kind") or kind
                name = entry.get("name")
            else:
                continue
            if not url:
                continue
            release = _release_from_url(url, entry_kind, name=name)
            if release.kind == kind:
                out.append(release)
        out.sort(key=lambda r: r.sort_key, reverse=True)
        return out

    def _dataset_page_releases(self, kind: str) -> List[ReleaseInfo]:
        """Releases scraped from the dataset's own landing page.

        The CKAN API this class was built on is gone. Verified live on
        2026-09-10: ``package_show``, ``package_search`` and even
        ``site_read`` all return **404** under
        ``catalog.data.gov/api/3/action/`` (control test: an unrelated JSON
        endpoint fetched fine in the same session, so it is not a client
        problem). The dataset's HTML page, meanwhile, serves perfectly and
        lists all 92 releases with their real data.cms.gov URLs.

        Without this tier the failure is quiet and slow: discovery drops
        straight to the pinned ``fallback_urls``, which happen to still be
        current, so nothing looks broken -- and then the pins go stale at the
        next monthly refresh and the platform ingests a superseded formulary
        without ever saying so.
        """
        pages = dict(DATASET_PAGES)
        pages.update(self._config.get("dataset_pages") or {})
        url = pages.get(kind)
        if not url:
            return []
        try:
            resp = self.fetcher.get(url)
        except Exception:
            return []
        if resp is None or not resp.ok:
            return []
        out: List[ReleaseInfo] = []
        for link in parse_release_links(resp.text, kind=kind):
            out.append(_release_from_url(link.url, kind, name=link.name))
        return out

    # -- discovery -------------------------------------------------------
    def discover_releases(self, kind: str = "monthly") -> List[ReleaseInfo]:
        """List published releases of one series, newest first.

        Three tiers, in order. The data.gov CKAN mirror (``package_show``)
        is tried first, for historical reasons -- ``data.cms.gov`` itself
        renders client-side and exposes no scrapable links. As of 2026-09-10
        that API returns 404 for every action, so in practice the second tier
        does the work: the dataset's own landing page, which still lists
        every release. Only if both fail are the pinned
        ``cms_part_d.fallback_urls`` from ``config/sources.yaml`` used.

        Every resource whose URL ends in ``.zip`` becomes a
        :class:`ReleaseInfo`.

        Args:
            kind: ``"monthly"`` or ``"quarterly"``.

        Returns:
            Releases ordered newest first (may be empty).
        """
        if kind not in CKAN_SLUGS and kind not in (self._config.get("ckan_slugs") or {}):
            raise ValueError("unknown release kind: {0!r}".format(kind))
        url = self._ckan_url(kind)
        releases: List[ReleaseInfo] = []
        if url:
            try:
                resp = self.fetcher.get(url)
            except OfflineError:
                resp = None
            except Exception:
                resp = None
            if resp is not None and resp.ok:
                try:
                    payload = json.loads(resp.text)
                except Exception:
                    payload = None
                if isinstance(payload, dict):
                    result = payload.get("result") or {}
                    for res in (result.get("resources") or []):
                        if not isinstance(res, dict):
                            continue
                        res_url = (res.get("url") or "").strip()
                        if not res_url.lower().split("?")[0].endswith(".zip"):
                            continue
                        releases.append(_release_from_url(
                            res_url, kind, name=res.get("name"),
                            created=res.get("created")))
        if not releases:
            # CKAN is dead (see _dataset_page_releases); the dataset's own
            # HTML page still lists every release, so try that before falling
            # back to URLs pinned by hand months ago.
            releases = self._dataset_page_releases(kind)
        if not releases:
            releases = self._fallback_releases(kind)
        releases.sort(key=lambda r: r.sort_key, reverse=True)
        deduped: List[ReleaseInfo] = []
        seen: Set[str] = set()
        for release in releases:
            if release.url in seen:
                continue
            seen.add(release.url)
            deduped.append(release)
        return deduped

    def latest_release(self, kind: str = "monthly",
                       contract_year: Optional[int] = None) -> Optional[ReleaseInfo]:
        """Newest release of ``kind``, optionally pinned to a contract year.

        Args:
            kind: ``"monthly"`` or ``"quarterly"``.
            contract_year: When given, only releases whose name carries this
                contract year are considered.

        Returns:
            The newest matching :class:`ReleaseInfo`, or ``None``.
        """
        for release in self.discover_releases(kind):
            if contract_year is not None and release.contract_year != contract_year:
                continue
            return release
        return None

    def download(self, release: ReleaseInfo) -> Path:
        """Fetch a release zip into the cache directory and return its path.

        The file is written under ``<cache_dir>/cms_part_d/<release name>``.  A
        previously downloaded, non-empty file is reused as-is.

        Raises:
            RuntimeError: The download failed or returned an empty body.
        """
        dest_dir = Path(self.settings.cache_dir) / STAGE
        dest_dir.mkdir(parents=True, exist_ok=True)
        name = release.name if release.name.lower().endswith(".zip") else release.name + ".zip"
        dest = dest_dir / re.sub(r"[^A-Za-z0-9._-]+", "_", name)
        if dest.exists() and dest.stat().st_size > 0:
            # Non-empty is not sufficient: a prior run may have cached a
            # truncated/corrupt download (e.g. before max_download_mb was
            # raised, or from an interrupted transfer). Validate it actually
            # opens as a zip before trusting the cache; self-heal otherwise
            # instead of failing downstream with an opaque BadZipFile.
            if zipfile.is_zipfile(dest):
                return dest
            dest.unlink()
        resp = self.fetcher.get(release.url)
        if not resp.ok:
            raise RuntimeError("download failed for {0}: HTTP {1} {2}".format(
                release.url, resp.status, resp.error or ""))
        dest.write_bytes(resp.content)
        if not zipfile.is_zipfile(dest):
            dest.unlink()
            raise RuntimeError(
                "downloaded file for {0} is not a valid zip (got {1} bytes, "
                "status {2}); it was not cached".format(
                    release.url, len(resp.content), resp.status))
        return dest

    # -- ingestion -------------------------------------------------------
    def ingest_zip(self, zip_path: Union[str, Path],
                   contract_year: Optional[int] = None,
                   load_drugs: bool = True, load_excluded: bool = True,
                   load_indications: bool = True) -> Dict[str, Any]:
        """Parse a release zip end to end and write everything to the store.

        Order of work matters: the Geographic Locator is read first (region
        expansion needs it), then Beneficiary Cost (a bounded per-plan cost
        share summary that is attached to plan ``attrs``), then Plan
        Information, then the formulary members.

        Args:
            zip_path: Path to a downloaded release zip.
            contract_year: Override the contract year.  When omitted it is
                taken from the zip name, then from the Basic Drugs file's
                ``CONTRACT_YEAR`` column, then from ``settings.plan_year``.
            load_drugs: Load the Basic Drugs Formulary member.
            load_excluded: Load the Excluded Drugs Formulary member.
            load_indications: Load the Indication Based Coverage member.

        Returns:
            A statistics dict with at least the keys ``plans``, ``geo_rows``,
            ``geo_unmapped``, ``formularies``, ``drug_rows``, ``excluded_rows``,
            ``indication_rows``, ``suppressed_plans``, ``files_seen`` and
            ``warnings``.
        """
        path = Path(zip_path)
        run_id = uuid.uuid4().hex[:16]
        stats: Dict[str, Any] = {
            "run_id": run_id,
            "source": SOURCE_SYSTEM,
            "zip": path.name,
            "contract_year": contract_year,
            "plans": 0,
            "geo_rows": 0,
            "geo_unmapped": 0,
            "regions_expanded": 0,
            "regions_unexpanded": 0,
            "formularies": 0,
            "drug_rows": 0,
            "excluded_rows": 0,
            "indication_rows": 0,
            "benefit_cost_rows": 0,
            "suppressed_plans": 0,
            "files_seen": [],
            "files_matched": {},
            "files_skipped": [],
            "warnings": [],
        }
        self.store.log(run_id, "INFO", STAGE, path.name, "ingest started",
                       {"zip": str(path)})
        with zipfile.ZipFile(path) as zf:
            members = [info.filename for info in zf.infolist() if not info.is_dir()]
            stats["files_seen"] = sorted(members)
            matched: Dict[str, str] = {}
            for member in members:
                logical = classify_member(member)
                if logical is None:
                    stats["files_skipped"].append(member)
                    continue
                if logical in matched:
                    self._warn(stats, "duplicate {0} member ignored: {1}".format(
                        logical, member))
                    continue
                matched[logical] = member
            for logical in sorted(UNLOADED_MEMBERS & set(matched)):
                stats["files_skipped"].append(matched[logical])
            stats["files_matched"] = dict(matched)

            year = (contract_year
                    or self._year_from_name(path.name)
                    or self._year_from_basic_drugs(zf, matched.get("basic_drugs"))
                    or int(self.settings.plan_year))
            stats["contract_year"] = year

            locator = self._read_geo_locator(zf, matched.get("geo_locator"), stats)
            costs = self._read_beneficiary_cost(
                zf, matched.get("beneficiary_cost"), stats)

            if matched.get("plan_info"):
                self._read_plan_information(
                    zf, matched["plan_info"], year, locator, costs, path.name,
                    run_id, stats)
            else:
                self._warn(stats, "no Plan Information member found")

            if load_drugs and matched.get("basic_drugs"):
                self._read_basic_drugs(zf, matched["basic_drugs"], year, stats)
            elif load_drugs:
                self._warn(stats, "no Basic Drugs Formulary member found")

            if load_excluded and matched.get("excluded_drugs"):
                self._read_excluded_drugs(zf, matched["excluded_drugs"], stats)

            if load_indications and matched.get("indications"):
                self._read_indications(zf, matched["indications"], stats)

        stats["files_skipped"] = sorted(set(stats["files_skipped"]))
        self.store.log(run_id, "INFO", STAGE, path.name, "ingest finished",
                       {k: v for k, v in stats.items()
                        if k not in ("files_seen", "files_skipped", "warnings")})
        return stats

    def sync(self, kind: str = "monthly",
             contract_year: Optional[int] = None) -> Dict[str, Any]:
        """Discover, download and ingest the newest release in one call.

        Args:
            kind: ``"monthly"`` or ``"quarterly"``.
            contract_year: Pin to a contract year (also passed to the parser).

        Returns:
            The :meth:`ingest_zip` stats dict with ``release`` describing the
            release that was loaded, or a stats-shaped dict carrying a single
            warning when no release could be discovered.
        """
        release = self.latest_release(kind=kind, contract_year=contract_year)
        if release is None:
            run_id = uuid.uuid4().hex[:16]
            message = "no {0} release discoverable".format(kind)
            self.store.log(run_id, "WARN", STAGE, kind, message)
            return {
                "run_id": run_id, "source": SOURCE_SYSTEM, "release": None,
                "plans": 0, "geo_rows": 0, "geo_unmapped": 0, "formularies": 0,
                "drug_rows": 0, "excluded_rows": 0, "indication_rows": 0,
                "suppressed_plans": 0, "files_seen": [], "warnings": [message],
            }
        path = self.download(release)
        stats = self.ingest_zip(
            path, contract_year=contract_year or release.contract_year)
        stats["release"] = {
            "url": release.url, "name": release.name, "posted": release.posted,
            "contract_year": release.contract_year, "kind": release.kind,
        }
        return stats

    # -- member readers --------------------------------------------------
    @staticmethod
    def _year_from_name(name: str) -> Optional[int]:
        """Contract year parsed out of ``2026_20260819.zip`` style names."""
        match = _RELEASE_NAME_RE.search(name or "")
        return int(match.group("year")) if match else None

    @staticmethod
    def _year_from_basic_drugs(zf: zipfile.ZipFile,
                               member: Optional[str]) -> Optional[int]:
        """Peek the first Basic Drugs row for its ``CONTRACT_YEAR``."""
        if not member:
            return None
        try:
            with _open_table(zf, member) as reader:
                for row in reader:
                    return to_int(row.get("CONTRACT_YEAR"))
        except Exception:
            return None
        return None

    def _warn(self, stats: Dict[str, Any], message: str) -> None:
        """Append a bounded warning to the stats dict."""
        warnings = stats["warnings"]
        if len(warnings) < _MAX_WARNINGS:
            warnings.append(message)

    def _read_geo_locator(self, zf: zipfile.ZipFile, member: Optional[str],
                          stats: Dict[str, Any]) -> _GeoLocator:
        """Build the SSA-county / region index from the Geographic Locator."""
        locator = _GeoLocator()
        if not member:
            self._warn(stats, "no Geographic Locator member; regions cannot be expanded")
            return locator
        with _open_table(zf, member) as reader:
            names = reader.fieldnames or []
            used: Set[str] = set()
            cmap: Dict[str, Optional[str]] = {}
            for logical, candidates in (
                    ("county_code", ("COUNTY_CODE", "SSA_COUNTY_CODE", "COUNTY")),
                    ("state_name", ("STATENAME", "STATE_NAME", "STATE")),
                    ("county_name", ("COUNTY", "COUNTYNAME", "COUNTY_NAME")),
                    ("ma_region_code", ("MA_REGION_CODE",)),
                    ("ma_region", ("MA_REGION",)),
                    ("pdp_region_code", ("PDP_REGION_CODE",)),
                    ("pdp_region", ("PDP_REGION",))):
                col = pick_column(names, candidates, used)
                cmap[logical] = col
                if col:
                    used.add(col)
            for row in reader:
                ssa = _pad_ssa(_val(row, cmap, "county_code"))
                if not ssa:
                    continue
                locator.add(
                    ssa,
                    clean(_val(row, cmap, "state_name")),
                    clean(_val(row, cmap, "county_name")),
                    _norm_region(_val(row, cmap, "ma_region_code")),
                    clean(_val(row, cmap, "ma_region")),
                    _norm_region(_val(row, cmap, "pdp_region_code")),
                    clean(_val(row, cmap, "pdp_region")),
                )
        return locator

    def _read_beneficiary_cost(self, zf: zipfile.ZipFile, member: Optional[str],
                               stats: Dict[str, Any]
                               ) -> Dict[Tuple[str, str, str], Dict[str, Dict[str, Any]]]:
        """Summarise Beneficiary Cost into a bounded per-plan tier dictionary.

        The raw member is one row per plan x coverage level x tier x days
        supply, which has no home in this schema.  What is durable and small is
        the per-tier shape of the benefit, so each plan gets
        ``{tier: {"specialty": bool|None, "deductible_applies": bool|None}}``
        which is later attached to the plan's ``attrs``.
        """
        costs: Dict[Tuple[str, str, str], Dict[str, Dict[str, Any]]] = {}
        if not member:
            return costs
        with _open_table(zf, member) as reader:
            names = reader.fieldnames or []
            used: Set[str] = set()
            cmap: Dict[str, Optional[str]] = {}
            for logical, candidates in (
                    ("contract_id", ("CONTRACT_ID",)),
                    ("plan_id", ("PLAN_ID",)),
                    ("segment_id", ("SEGMENT_ID",)),
                    ("tier", ("TIER", "TIER_LEVEL_VALUE")),
                    ("specialty", ("TIER_SPECIALTY_YN",)),
                    ("ded_applies", ("DED_APPLIES_YN", "DEDUCTIBLE_APPLIES_YN"))):
                col = pick_column(names, candidates, used)
                cmap[logical] = col
                if col:
                    used.add(col)
            rows = 0
            for row in reader:
                contract = (clean(_val(row, cmap, "contract_id")) or "").upper()
                if not contract:
                    continue
                plan = (clean(_val(row, cmap, "plan_id")) or "").zfill(3)
                segment = (clean(_val(row, cmap, "segment_id")) or "000").zfill(3)
                tier = clean(_val(row, cmap, "tier"))
                if not tier:
                    continue
                rows += 1
                bucket = costs.setdefault((contract, plan, segment), {})
                entry = bucket.setdefault(tier, {})
                specialty = yn_to_bool(_val(row, cmap, "specialty"))
                ded = yn_to_bool(_val(row, cmap, "ded_applies"))
                if specialty is not None:
                    entry["specialty"] = specialty
                if ded is not None:
                    entry["deductible_applies"] = ded
            stats["benefit_cost_rows"] = rows
        return costs

    def _read_plan_information(self, zf: zipfile.ZipFile, member: str,
                               plan_year: int, locator: _GeoLocator,
                               costs: Dict[Tuple[str, str, str], Dict[str, Dict[str, Any]]],
                               source_detail: str, run_id: str,
                               stats: Dict[str, Any]) -> None:
        """Stream Plan Information (already at plan x county grain) into plans.

        Rows for one plan are contiguous in practice but that is not relied
        upon: plans accumulate in a bounded buffer that is flushed every
        :data:`BATCH_SIZE` plans, and both ``plans`` and ``plan_geo`` writes are
        upserts, so a plan split across two flushes simply gains geography.
        """
        with _open_table(zf, member) as reader:
            names = reader.fieldnames or []
            used: Set[str] = set()
            cmap: Dict[str, Optional[str]] = {}
            for logical, candidates in (
                    ("contract_id", ("CONTRACT_ID",)),
                    ("plan_id", ("PLAN_ID",)),
                    ("segment_id", ("SEGMENT_ID",)),
                    ("contract_name", ("CONTRACT_NAME",)),
                    ("plan_name", ("PLAN_NAME",)),
                    ("formulary_id", ("FORMULARY_ID",)),
                    ("premium", ("PREMIUM",)),
                    ("deductible", ("DEDUCTIBLE",)),
                    ("icl", ("ICL",)),
                    ("ma_region_code", ("MA_REGION_CODE",)),
                    ("pdp_region_code", ("PDP_REGION_CODE",)),
                    ("state", ("STATE",)),
                    ("county_code", ("COUNTY_CODE",)),
                    ("snp", ("SNP",)),
                    ("suppressed", ("PLAN_SUPPRESSED_YN", "PLAN_SUPPRESSED"))):
                col = pick_column(names, candidates, used)
                cmap[logical] = col
                if col:
                    used.add(col)
            known = set(used)

            pending: Dict[str, Plan] = {}
            geo_seen: Dict[str, Set[Tuple[Any, ...]]] = {}
            all_uids: Set[str] = set()
            suppressed_uids: Set[str] = set()

            for row in reader:
                contract = (clean(_val(row, cmap, "contract_id")) or "").upper()
                if not contract:
                    continue
                plan_id = (clean(_val(row, cmap, "plan_id")) or "").zfill(3)
                segment = (clean(_val(row, cmap, "segment_id")) or "000").zfill(3)
                lob = lob_for_contract(contract)
                contract_name = clean(_val(row, cmap, "contract_name")) or contract
                # Same class of bug as cms_landscape.py: prefer a registry
                # match over inventing an id from CMS's own freeform name, so
                # a contract whose sponsor name happens to overlap another
                # configured payer's alias does not get silently reattributed.
                recipe = self.registry.find(contract_name)
                payer_id = (recipe.payer_id if recipe is not None
                           else slugify(contract_name) or slugify(contract))
                key = PlanKey(lob=lob, plan_year=plan_year, contract_id=contract,
                              plan_id=plan_id, segment_id=segment,
                              state_code=clean(_val(row, cmap, "state")),
                              payer_id=payer_id)
                uid = key.uid()
                all_uids.add(uid)
                suppressed = yn_to_bool(_val(row, cmap, "suppressed")) or False
                if suppressed:
                    suppressed_uids.add(uid)

                plan = pending.get(uid)
                if plan is None:
                    attrs: Dict[str, Any] = {
                        "contract_id": contract,
                        "plan_id": plan_id,
                        "segment_id": segment,
                        "suppressed": suppressed,
                    }
                    icl = clean(_val(row, cmap, "icl"))
                    if icl:
                        attrs["initial_coverage_limit"] = icl
                    snp = clean(_val(row, cmap, "snp"))
                    ma_region = _norm_region(_val(row, cmap, "ma_region_code"))
                    pdp_region = _norm_region(_val(row, cmap, "pdp_region_code"))
                    if ma_region:
                        attrs["ma_region_code"] = ma_region
                    if pdp_region:
                        attrs["pdp_region_code"] = pdp_region
                    tiers = costs.get((contract, plan_id, segment))
                    if tiers:
                        attrs["cost_share_tiers"] = tiers
                    for column, value in row.items():
                        if not column or column in known or column is None:
                            continue
                        text = clean(value)
                        if text is not None:
                            attrs.setdefault(column.lower(), text)
                    plan = Plan(
                        key=key,
                        payer_id=payer_id,
                        payer_name=contract_name,
                        plan_name=clean(_val(row, cmap, "plan_name")) or contract_name,
                        snp_type=snp if snp and snp not in ("0",) else None,
                        formulary_id=clean(_val(row, cmap, "formulary_id")),
                        monthly_premium=clean(_val(row, cmap, "premium")),
                        deductible=clean(_val(row, cmap, "deductible")),
                        source=SOURCE_SYSTEM,
                        source_detail=source_detail,
                        attrs=attrs,
                    )
                    pending[uid] = plan
                    geo_seen[uid] = set()
                elif suppressed:
                    plan.attrs["suppressed"] = True

                for scope in self._scopes_for_row(row, cmap, contract, locator,
                                                  stats):
                    signature = (scope.state_code, scope.county_fips,
                                 scope.ssa_county_code, scope.region_code)
                    if signature in geo_seen[uid]:
                        continue
                    geo_seen[uid].add(signature)
                    plan.geo.append(scope)
                    stats["geo_rows"] += 1
                    if scope.county_fips is None and scope.ssa_county_code:
                        stats["geo_unmapped"] += 1

                if len(pending) >= BATCH_SIZE:
                    self.store.upsert_plans(list(pending.values()))
                    pending.clear()
                    geo_seen.clear()

            if pending:
                self.store.upsert_plans(list(pending.values()))
                pending.clear()
                geo_seen.clear()

        stats["plans"] = len(all_uids)
        stats["suppressed_plans"] = len(suppressed_uids)
        self.store.log(run_id, "INFO", STAGE, member,
                       "plan information loaded",
                       {"plans": stats["plans"], "geo_rows": stats["geo_rows"],
                        "geo_unmapped": stats["geo_unmapped"]})

    def _scopes_for_row(self, row: Dict[str, Any], cmap: Dict[str, Optional[str]],
                        contract: str, locator: _GeoLocator,
                        stats: Dict[str, Any]) -> List[GeoScope]:
        """Turn one Plan Information row into the geography it represents.

        Local plans carry a single SSA ``COUNTY_CODE``.  Regional MA (``R``) and
        PDP (``S``) contracts instead carry a region code, which is expanded to
        its member counties via the Geographic Locator.  When a region cannot be
        expanded a single region-only scope is emitted so the plan is never
        silently dropped.
        """
        prefix = contract[:1]
        state = state_code_from_any(clean(_val(row, cmap, "state")))
        ma_region = _norm_region(_val(row, cmap, "ma_region_code"))
        pdp_region = _norm_region(_val(row, cmap, "pdp_region_code"))
        county = _pad_ssa(_val(row, cmap, "county_code"))

        region_code: Optional[str] = None
        codes: List[str] = []
        if prefix == "R" and ma_region:
            region_code = ma_region
            codes = locator.ma_regions.get(ma_region, [])
        elif prefix == "S" and pdp_region:
            region_code = pdp_region
            codes = locator.pdp_regions.get(pdp_region, [])

        if region_code is not None:
            if codes:
                stats["regions_expanded"] += 1
                return [self._county_scope(code, locator, region_code, None)
                        for code in codes]
            if county:
                return [self._county_scope(county, locator, region_code, state)]
            stats["regions_unexpanded"] += 1
            self._warn(stats, "region {0} for {1} could not be expanded".format(
                region_code, contract))
            return [GeoScope(state_code=state or "", region_code=region_code)]

        if county:
            return [self._county_scope(county, locator, None, state)]
        if state:
            return [GeoScope(state_code=state)]
        self._warn(stats, "no geography on a {0} plan row".format(contract))
        return []

    def _county_scope(self, ssa: str, locator: _GeoLocator,
                      region_code: Optional[str],
                      fallback_state: Optional[str]) -> GeoScope:
        """Build a :class:`GeoScope` for one SSA county code.

        The SSA code is always stored.  ``county_fips`` is populated only from
        the real crosswalk -- never derived, never guessed -- so an unmapped
        code yields ``county_fips=None`` and is counted by the caller.
        """
        info = locator.counties.get(ssa) or {}
        fips = self.geo.fips_for_ssa(ssa) if self.geo is not None else None
        state = (state_code_from_any(info.get("state_name"))
                 or fallback_state
                 or (STATE_FIPS.get(fips[:2]) if fips else None)
                 or "")
        name = info.get("county") or (self.geo.county_name(fips)
                                      if (fips and self.geo is not None) else None)
        return GeoScope(state_code=state, county_fips=fips, ssa_county_code=ssa,
                        county_name=name, region_code=region_code)

    # -- formulary members -----------------------------------------------
    def _flush_records(self, buffer: List[DrugRecord]) -> None:
        """Write and clear a pending drug-record batch."""
        if buffer:
            self.store.insert_drug_records(buffer)
            buffer.clear()

    def _purge_once(self, formulary_key: str, purged: Set[str]) -> None:
        """Delete this source's previous rows for a formulary, exactly once.

        Called the first time a formulary key is seen in a run, before any of
        its rows are inserted, which makes re-ingesting a release idempotent
        without needing a unique index on ``drug_records``.
        """
        if formulary_key not in purged:
            purged.add(formulary_key)
            self.store.delete_drug_records(formulary_key, SOURCE_SYSTEM)

    def _read_basic_drugs(self, zf: zipfile.ZipFile, member: str,
                          plan_year: int, stats: Dict[str, Any]) -> None:
        """Stream the Basic Drugs Formulary, one row set per ``FORMULARY_ID``.

        Columns that are not part of the documented layout (for example the
        CY2026 IRA "selected drug" flag, whose exact name is not fixed) are
        carried through verbatim into ``DrugRecord.attrs`` under their
        lower-cased header name.
        """
        with _open_table(zf, member) as reader:
            names = reader.fieldnames or []
            used: Set[str] = set()
            cmap: Dict[str, Optional[str]] = {}
            for logical, candidates in (
                    ("formulary_id", ("FORMULARY_ID",)),
                    ("formulary_version", ("FORMULARY_VERSION",)),
                    ("contract_year", ("CONTRACT_YEAR",)),
                    ("rxcui", ("RXCUI",)),
                    ("ndc", ("NDC",)),
                    ("tier", ("TIER_LEVEL_VALUE", "TIER_LEVEL", "TIER")),
                    ("ql_yn", ("QUANTITY_LIMIT_YN",)),
                    ("ql_amount", ("QUANTITY_LIMIT_AMOUNT",)),
                    ("ql_days", ("QUANTITY_LIMIT_DAYS",)),
                    ("prior_auth", ("PRIOR_AUTHORIZATION_YN", "PRIOR_AUTH_YN")),
                    ("step_therapy", ("STEP_THERAPY_YN",))):
                col = pick_column(names, candidates, used)
                cmap[logical] = col
                if col:
                    used.add(col)
            known = set(used)

            buffer: List[DrugRecord] = []
            purged: Set[str] = set()
            formularies: Set[str] = set()
            for row in reader:
                formulary_id = clean(_val(row, cmap, "formulary_id"))
                if not formulary_id:
                    continue
                formularies.add(formulary_id)
                self._purge_once(formulary_id, purged)
                attrs: Dict[str, Any] = {}
                version = clean(_val(row, cmap, "formulary_version"))
                if version:
                    attrs["formulary_version"] = version
                year = to_int(_val(row, cmap, "contract_year")) or plan_year
                attrs["contract_year"] = year
                for column, value in row.items():
                    if not column or column in known:
                        continue
                    text = clean(value)
                    if text is not None:
                        attrs.setdefault(column.lower(), text)
                tier_raw = clean(_val(row, cmap, "tier"))
                buffer.append(DrugRecord(
                    formulary_key=formulary_id,
                    source=SOURCE_SYSTEM,
                    rxcui=clean_rxcui(_val(row, cmap, "rxcui")),
                    ndc=clean_ndc(_val(row, cmap, "ndc")),
                    tier_raw=tier_raw,
                    tier=to_int(tier_raw),
                    prior_auth=yn_to_bool(_val(row, cmap, "prior_auth")),
                    step_therapy=yn_to_bool(_val(row, cmap, "step_therapy")),
                    quantity_limit=yn_to_bool(_val(row, cmap, "ql_yn")),
                    quantity_limit_amount=clean(_val(row, cmap, "ql_amount")),
                    quantity_limit_days=clean(_val(row, cmap, "ql_days")),
                    attrs=attrs,
                ))
                stats["drug_rows"] += 1
                if len(buffer) >= BATCH_SIZE:
                    self._flush_records(buffer)
            self._flush_records(buffer)
            stats["formularies"] = len(formularies)

    def _read_excluded_drugs(self, zf: zipfile.ZipFile, member: str,
                             stats: Dict[str, Any]) -> None:
        """Stream the Excluded Drugs Formulary (keyed by plan, not formulary).

        Excluded (enhanced-alternative) coverage differs between plans that
        share a formulary, so these rows cannot live under a ``FORMULARY_ID``.
        They are stored under ``EXCL:<CONTRACT>-<PLAN>`` and flagged with
        ``attrs['excluded_drug'] = True``.  Note the layout's ``PRIOR_AUTH_YN``
        spelling, which differs from the basic file.
        """
        with _open_table(zf, member) as reader:
            names = reader.fieldnames or []
            used: Set[str] = set()
            cmap: Dict[str, Optional[str]] = {}
            for logical, candidates in (
                    ("contract_id", ("CONTRACT_ID",)),
                    ("plan_id", ("PLAN_ID",)),
                    ("rxcui", ("RXCUI",)),
                    ("tier", ("TIER", "TIER_LEVEL_VALUE")),
                    ("ql_yn", ("QUANTITY_LIMIT_YN",)),
                    ("ql_amount", ("QUANTITY_LIMIT_AMOUNT",)),
                    ("ql_days", ("QUANTITY_LIMIT_DAYS",)),
                    ("prior_auth", ("PRIOR_AUTH_YN", "PRIOR_AUTHORIZATION_YN")),
                    ("step_therapy", ("STEP_THERAPY_YN",)),
                    ("capped_benefit", ("CAPPED_BENEFIT_YN",))):
                col = pick_column(names, candidates, used)
                cmap[logical] = col
                if col:
                    used.add(col)
            known = set(used)

            buffer: List[DrugRecord] = []
            purged: Set[str] = set()
            for row in reader:
                contract = (clean(_val(row, cmap, "contract_id")) or "").upper()
                if not contract:
                    continue
                plan_id = (clean(_val(row, cmap, "plan_id")) or "").zfill(3)
                key = "EXCL:{0}-{1}".format(contract, plan_id)
                self._purge_once(key, purged)
                attrs: Dict[str, Any] = {
                    "excluded_drug": True,
                    "contract_id": contract,
                    "plan_id": plan_id,
                }
                capped = yn_to_bool(_val(row, cmap, "capped_benefit"))
                if capped is not None:
                    attrs["capped_benefit"] = capped
                for column, value in row.items():
                    if not column or column in known:
                        continue
                    text = clean(value)
                    if text is not None:
                        attrs.setdefault(column.lower(), text)
                tier_raw = clean(_val(row, cmap, "tier"))
                buffer.append(DrugRecord(
                    formulary_key=key,
                    source=SOURCE_SYSTEM,
                    rxcui=clean_rxcui(_val(row, cmap, "rxcui")),
                    tier_raw=tier_raw,
                    tier=to_int(tier_raw),
                    prior_auth=yn_to_bool(_val(row, cmap, "prior_auth")),
                    step_therapy=yn_to_bool(_val(row, cmap, "step_therapy")),
                    quantity_limit=yn_to_bool(_val(row, cmap, "ql_yn")),
                    quantity_limit_amount=clean(_val(row, cmap, "ql_amount")),
                    quantity_limit_days=clean(_val(row, cmap, "ql_days")),
                    attrs=attrs,
                ))
                stats["excluded_rows"] += 1
                if len(buffer) >= BATCH_SIZE:
                    self._flush_records(buffer)
            self._flush_records(buffer)

    def _read_indications(self, zf: zipfile.ZipFile, member: str,
                          stats: Dict[str, Any]) -> None:
        """Stream Indication Based Coverage rows (plan x rxcui x disease).

        Stored under ``IND:<CONTRACT>-<PLAN>`` with the disease in
        ``DrugRecord.indication`` and ``attrs['indication_based'] = True``.
        """
        with _open_table(zf, member) as reader:
            names = reader.fieldnames or []
            used: Set[str] = set()
            cmap: Dict[str, Optional[str]] = {}
            for logical, candidates in (
                    ("contract_id", ("CONTRACT_ID",)),
                    ("plan_id", ("PLAN_ID",)),
                    ("rxcui", ("RXCUI",)),
                    ("disease", ("DISEASE", "INDICATION"))):
                col = pick_column(names, candidates, used)
                cmap[logical] = col
                if col:
                    used.add(col)
            known = set(used)

            buffer: List[DrugRecord] = []
            purged: Set[str] = set()
            for row in reader:
                contract = (clean(_val(row, cmap, "contract_id")) or "").upper()
                if not contract:
                    continue
                plan_id = (clean(_val(row, cmap, "plan_id")) or "").zfill(3)
                key = "IND:{0}-{1}".format(contract, plan_id)
                self._purge_once(key, purged)
                attrs: Dict[str, Any] = {
                    "indication_based": True,
                    "contract_id": contract,
                    "plan_id": plan_id,
                }
                for column, value in row.items():
                    if not column or column in known:
                        continue
                    text = clean(value)
                    if text is not None:
                        attrs.setdefault(column.lower(), text)
                buffer.append(DrugRecord(
                    formulary_key=key,
                    source=SOURCE_SYSTEM,
                    rxcui=clean_rxcui(_val(row, cmap, "rxcui")),
                    indication=clean(_val(row, cmap, "disease")),
                    attrs=attrs,
                ))
                stats["indication_rows"] += 1
                if len(buffer) >= BATCH_SIZE:
                    self._flush_records(buffer)
            self._flush_records(buffer)


def _val(row: Dict[str, Any], cmap: Dict[str, Optional[str]],
         logical: str) -> Optional[Any]:
    """Read a logical column out of a row using a resolved column map."""
    column = cmap.get(logical)
    if not column:
        return None
    return row.get(column)
