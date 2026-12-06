"""Ingestion of the CMS Medicare plan *Landscape* source file.

The Landscape file is the marketing-facing companion to the Part D PUF.  From
CY2025 onward CMS ships a single combined CSV (MA, MA-PD, PDP and cost plans in
one table) inside a zip such as ``cy2026-landscape-202608.zip``.

Why it matters here: the Landscape file is the only free CMS artifact that
carries **Parent Organization Name** and **Organization Marketing Name**.  The
Part D PUF has neither -- it only has ``CONTRACT_NAME``, which is a legal entity
string, not a brand.  Those two columns are how the discovery layer knows which
payer website to visit for a plan's published formulary PDF, so this source
exists primarily to stamp them onto plans the PUF already loaded.

What it does *not* carry: a formulary id and any document URL.  Nothing in this
module ever invents either.

Quirks handled
--------------
* The real header row is usually preceded by one to four title / preamble lines
  ("Medicare Advantage / Part D Landscape Source File", a month, a blank line).
  The reader sniffs forward for the first line that contains ``Contract ID``.
* Column names drift between plan years, so every column is resolved by fuzzy
  header matching rather than by position.
* Geography may arrive as separate ``State`` / ``County`` columns or as one
  combined ``State/County Name`` column.
* Existing plans are *enriched*, not replaced: PUF-sourced formulary ids,
  geography and provenance survive, while payer identity, plan type, SNP type,
  premium and the star rating are written on top.  Plans the PUF did not carry
  (MA-only plans, for instance) are inserted outright.
"""
from __future__ import annotations

import csv
import io
import itertools
import json
import re
import uuid
import zipfile
from contextlib import contextmanager
from pathlib import Path
from typing import (
    Any, Dict, Iterable, Iterator, List, Optional, Sequence, Set, Tuple, Union,
)

from ..config import Settings, get_settings, load_yaml
from ..discovery.registry import PayerRegistry, get_registry
from ..db import Store
from ..geo import STATE_FIPS, GeoIndex, get_geo, state_code_from_any
from ..http import Fetcher
from ..models import GeoScope, Plan, PlanKey, slugify
from .cms_part_d import (
    BATCH_SIZE, ReleaseInfo, clean, lob_for_contract, norm_header, pick_column,
    to_int, yn_to_bool,
)

__all__ = ["CmsLandscapeSource", "SOURCE_SYSTEM"]

SOURCE_SYSTEM = "cms_landscape"
STAGE = "cms_landscape"

#: Default download-name template; ``{year}`` is the contract year and
#: ``{yyyymm}`` the month of the refresh (CMS re-posts the file mid-year).
URL_TEMPLATE = "https://www.cms.gov/files/zip/cy{year}-landscape-{yyyymm}.zip"

_ZIP_MAGIC = b"PK\x03\x04"
_HEADER_TOKEN = "contract id"
_MAX_PREAMBLE_LINES = 24
_MAX_WARNINGS = 500
_LANDSCAPE_NAME_RE = re.compile(
    r"cy(?P<year>(?:19|20)\d{2})[^0-9]*(?P<posted>\d{6}(?:\d{2})?)?", re.IGNORECASE)

#: Logical column -> candidate header names, resolved in this order so that a
#: specific name always claims its column before a looser one can.
COLUMN_CANDIDATES: Sequence[Tuple[str, Tuple[str, ...]]] = (
    ("contract_year", ("CONTRACT_YEAR", "PLAN_YEAR")),
    ("contract_id", ("CONTRACT_ID",)),
    ("plan_id", ("PLAN_ID", "PBP_ID", "PBP")),
    ("segment_id", ("SEGMENT_ID", "SEGMENT")),
    ("parent_org", ("PARENT_ORGANIZATION_NAME", "PARENT_ORGANIZATION",
                    "PARENT_ORG_NAME", "PARENT_ORG")),
    ("org_marketing", ("ORGANIZATION_MARKETING_NAME", "ORGANIZATION_NAME",
                       "MARKETING_NAME")),
    ("plan_name", ("PLAN_NAME",)),
    ("plan_type", ("PLAN_TYPE",)),
    ("contract_category", ("CONTRACT_CATEGORY_TYPE", "CONTRACT_CATEGORY",
                           "ORGANIZATION_TYPE")),
    ("snp_type", ("SNP_TYPE", "SNP_PLAN_TYPE", "SPECIAL_NEEDS_PLAN_TYPE")),
    ("snp_indicator", ("SNP_INDICATOR", "SNP_PLAN", "SNP")),
    ("part_d_indicator", ("PART_D_COVERAGE_INDICATOR", "PART_D_COVERAGE",
                          "OFFERS_PART_D")),
    ("premium", ("MONTHLY_CONSOLIDATED_PREMIUM_INCLUDES_PART_C_+_D",
                 "MONTHLY_CONSOLIDATED_PREMIUM", "TOTAL_MONTHLY_PREMIUM",
                 "PART_D_TOTAL_PREMIUM", "PART_C_PREMIUM", "PREMIUM")),
    ("part_d_basic_premium", ("PART_D_BASIC_PREMIUM",)),
    ("deductible", ("PART_D_DEDUCTIBLE", "ANNUAL_DRUG_DEDUCTIBLE", "DEDUCTIBLE")),
    ("moop", ("IN_NETWORK_MOOP", "MOOP_AMOUNT", "MOOP")),
    ("star_rating", ("OVERALL_STAR_RATING", "OVERALL_STAR", "STAR_RATING")),
    ("state_county", ("STATE/COUNTY_NAME", "STATE_COUNTY_NAME", "STATE/COUNTY")),
    ("state", ("STATE", "STATE_NAME", "STATE_ABBREVIATION")),
    ("county", ("COUNTY", "COUNTY_NAME")),
    ("ma_region_code", ("MA_REGION_CODE",)),
    ("ma_region", ("MA_REGION_NAME", "MA_REGION")),
    ("pdp_region_code", ("PDP_REGION_CODE",)),
    ("pdp_region", ("PDP_REGION_NAME", "PDP_REGION")),
)


def _norm_county_name(name: Optional[str]) -> str:
    """Reduce a county label to a joinable token (``"Ramsey County"`` -> ``ramsey``)."""
    text = re.sub(r"[^a-z0-9 ]+", " ", (name or "").lower())
    text = re.sub(r"\b(county|parish|borough|municipality|census area|city and borough)\b",
                  " ", text)
    return re.sub(r"\s+", " ", text).strip()


_STATEWIDE_LABELS = {"all counties", "all", "statewide", "entire state",
                     "all counties in state", "nationwide"}


def _is_statewide_label(county: Optional[str]) -> bool:
    """``"All Counties"`` (a PDP row, or a state-wide MA plan) names no county."""
    return (county or "").strip().lower() in _STATEWIDE_LABELS


def _split_state_county(value: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """Split a combined ``State/County Name`` cell into (state, county)."""
    text = clean(value)
    if text is None:
        return None, None
    for sep in (" - ", " — ", "/", ",", " - "):
        if sep in text:
            left, _, right = text.partition(sep)
            return clean(left), clean(right)
    return text, None


def _landscape_release(url: str, contract_year: Optional[int] = None,
                       name: Optional[str] = None) -> ReleaseInfo:
    """Build a :class:`ReleaseInfo` for a landscape zip URL."""
    base = (name or url.rsplit("/", 1)[-1] or url).strip()
    match = _LANDSCAPE_NAME_RE.search(base) or _LANDSCAPE_NAME_RE.search(url)
    year = contract_year
    posted = None
    if match:
        if year is None:
            year = int(match.group("year"))
        raw_posted = match.group("posted")
        if raw_posted:
            posted = raw_posted if len(raw_posted) == 8 else raw_posted + "01"
    return ReleaseInfo(url=url, name=base, posted=posted, contract_year=year,
                       kind="landscape")


def _pick_member(zf: zipfile.ZipFile) -> Optional[str]:
    """Choose the combined CSV inside a landscape zip.

    Prefers ``.csv`` over ``.txt``, a name mentioning "landscape" over one that
    does not, and the largest candidate as the final tie-break.
    """
    candidates: List[Tuple[int, int, int, str]] = []
    for info in zf.infolist():
        if info.is_dir() or info.filename.startswith("__MACOSX"):
            continue
        base = info.filename.rsplit("/", 1)[-1]
        if not base or base.startswith("."):
            continue
        lower = base.lower()
        if lower.endswith((".pdf", ".xlsx", ".xls", ".doc", ".docx", ".zip")):
            continue
        if not lower.endswith((".csv", ".txt", ".dat")):
            continue
        candidates.append((
            1 if lower.endswith(".csv") else 0,
            1 if "landscape" in lower else 0,
            info.file_size,
            info.filename,
        ))
    if not candidates:
        return None
    candidates.sort(reverse=True)
    return candidates[0][3]


@contextmanager
def _open_binary(path_or_bytes: Union[str, Path, bytes, bytearray]
                 ) -> Iterator[Tuple[str, Any, List[str]]]:
    """Yield ``(label, binary stream, members)`` for a zip, CSV path or bytes.

    The stream is never fully materialised: a zip member is opened through
    ``ZipFile.open`` and a plain file with ``open(..., 'rb')``.  Raw ``bytes``
    are, by definition, already in memory and are wrapped in a ``BytesIO``.
    """
    if isinstance(path_or_bytes, (bytes, bytearray)):
        data = bytes(path_or_bytes)
        if data[:4] == _ZIP_MAGIC:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                members = [i.filename for i in zf.infolist() if not i.is_dir()]
                member = _pick_member(zf)
                if member is None:
                    raise ValueError("no CSV member inside the landscape zip")
                with zf.open(member) as raw:
                    yield member, raw, members
            return
        yield "<bytes>", io.BytesIO(data), ["<bytes>"]
        return

    path = Path(path_or_bytes)
    if not path.exists():
        raise FileNotFoundError(str(path))
    with open(path, "rb") as probe:
        magic = probe.read(4)
    if magic == _ZIP_MAGIC or path.suffix.lower() == ".zip":
        with zipfile.ZipFile(path) as zf:
            members = [i.filename for i in zf.infolist() if not i.is_dir()]
            member = _pick_member(zf)
            if member is None:
                raise ValueError("no CSV member inside {0}".format(path))
            with zf.open(member) as raw:
                yield member, raw, members
        return
    handle = open(path, "rb")
    try:
        yield path.name, handle, [path.name]
    finally:
        handle.close()


def _sniff_header(text_stream: Iterable[str]) -> Tuple[Optional[str], Iterator[str], int]:
    """Advance past title/preamble lines to the real header row.

    Returns ``(header_line, remaining_line_iterator, preamble_line_count)``.
    ``header_line`` is ``None`` when no line mentioning "Contract ID" was found
    within :data:`_MAX_PREAMBLE_LINES`.
    """
    lines = iter(text_stream)
    skipped = 0
    for line in lines:
        probe = re.sub(r"[^a-z0-9]+", " ", line.lower()).strip()
        if _HEADER_TOKEN in probe:
            return line, lines, skipped
        skipped += 1
        if skipped >= _MAX_PREAMBLE_LINES:
            break
    return None, lines, skipped


def _detect_delimiter(header_line: str) -> str:
    """Pick the delimiter implied by the header row (comma by default)."""
    counts = {",": header_line.count(","), "|": header_line.count("|"),
              "\t": header_line.count("\t"), ";": header_line.count(";")}
    best = max(counts, key=lambda key: counts[key])
    return best if counts[best] > 0 else ","


class CmsLandscapeSource:
    """Load the CMS Landscape source file and enrich the plan universe."""

    def __init__(self, store: Store, fetcher: Fetcher,
                 settings: Optional[Settings] = None,
                 geo: Optional[GeoIndex] = None,
                 registry: Optional[PayerRegistry] = None) -> None:
        """Bind the source to a store, fetcher, settings and geography index.

        Args:
            store: Destination :class:`~formularyone.db.Store`.
            fetcher: Polite HTTP layer (also serves offline fixtures).
            settings: Runtime settings; ``get_settings()`` when omitted.
            geo: County crosswalk used to resolve county names to FIPS.
            registry: The curated payer registry, used to resolve each row's
                ``payer_id`` correctly. See the note on ``payer_id`` in
                :meth:`_consume` for why this matters -- CMS's own "Parent
                Organization Name" column is not a safe key on its own.
        """
        self.store = store
        self.fetcher = fetcher
        self.settings = settings or get_settings()
        self.geo = geo if geo is not None else get_geo()
        self.registry = registry if registry is not None else get_registry()
        self._config = load_yaml("sources.yaml").get("cms_landscape", {}) or {}
        self._county_index: Optional[Dict[Tuple[str, str], str]] = None

    # -- discovery -------------------------------------------------------
    def _configured_releases(self) -> List[ReleaseInfo]:
        """Pinned landscape URLs from ``config/sources.yaml``."""
        out: List[ReleaseInfo] = []
        for entry in self._config.get("fallback_urls") or []:
            if isinstance(entry, str):
                url, year, name = entry, None, None
            elif isinstance(entry, dict):
                url = entry.get("url")
                year = entry.get("contract_year")
                name = entry.get("name")
            else:
                continue
            if not url:
                continue
            out.append(_landscape_release(url, contract_year=year, name=name))
        out.sort(key=lambda r: (r.contract_year or 0, r.posted or ""), reverse=True)
        return out

    def _candidate_urls(self, contract_year: int) -> List[str]:
        """Generate plausible landscape URLs for a contract year, newest first.

        CMS posts the file around September of the prior year and re-posts
        refreshes through the contract year, so the month suffix is enumerated
        from the current month backwards to September of the prior year.
        """
        template = self._config.get("url_template") or URL_TEMPLATE
        months: List[str] = []
        for year in (contract_year, contract_year - 1):
            for month in range(12, 0, -1):
                if year == contract_year - 1 and month < 9:
                    continue
                months.append("{0}{1:02d}".format(year, month))
        return [template.format(year=contract_year, yyyymm=stamp) for stamp in months]

    def _probe(self, url: str) -> bool:
        """Cheap existence check for a generated URL (skipped when offline)."""
        if getattr(self.settings, "offline", False):
            return False
        try:
            resp = self.fetcher.client.head(url, timeout=15)
        except Exception:
            return False
        return 200 <= resp.status_code < 400

    def latest_release(self, contract_year: Optional[int] = None
                       ) -> Optional[ReleaseInfo]:
        """Newest landscape release, optionally pinned to a contract year.

        Configured URLs win; the landscape file has no CKAN mirror, so when
        nothing is configured the conventional
        ``cy{year}-landscape-{yyyymm}.zip`` names are generated and probed with
        a HEAD request (skipped entirely in offline mode, which then returns
        ``None`` rather than guessing).

        Args:
            contract_year: Restrict to this contract year.

        Returns:
            The best matching :class:`ReleaseInfo`, or ``None``.
        """
        for release in self._configured_releases():
            if contract_year is not None and release.contract_year != contract_year:
                continue
            return release
        year = contract_year or int(self.settings.plan_year)
        for url in self._candidate_urls(year):
            if self._probe(url):
                return _landscape_release(url, contract_year=year)
        return None

    # -- geography -------------------------------------------------------
    def _counties(self) -> Dict[Tuple[str, str], str]:
        """Lazy ``(state, normalised county name) -> FIPS`` index."""
        if self._county_index is None:
            index: Dict[Tuple[str, str], str] = {}
            names = getattr(self.geo, "fips_to_name", None) or {}
            for fips, name in names.items():
                state = STATE_FIPS.get(str(fips)[:2])
                token = _norm_county_name(name)
                if state and token:
                    index[(state, token)] = str(fips)
            self._county_index = index
        return self._county_index

    def _geo_scope(self, state_raw: Optional[str], county_raw: Optional[str],
                   region_code: Optional[str]) -> Optional[GeoScope]:
        """Build a :class:`GeoScope` from a landscape row's geography columns.

        The landscape file has no SSA code, so ``county_fips`` is resolved from
        the county *name* when the crosswalk knows it and left ``None``
        otherwise -- never fabricated.
        """
        state = state_code_from_any(state_raw)
        county = clean(county_raw)
        if state is None and county is None and region_code is None:
            return None
        fips = None
        if state and county and not _is_statewide_label(county):
            finder = getattr(self.geo, "fips_for_county", None)
            if callable(finder):
                fips = finder(state, county)
            if not fips:
                fips = self._counties().get((state, _norm_county_name(county)))
        return GeoScope(state_code=state or "", county_fips=fips,
                        county_name=county, region_code=region_code)

    # -- ingestion -------------------------------------------------------
    def ingest(self, path_or_bytes: Union[str, Path, bytes, bytearray],
               contract_year: Optional[int] = None) -> Dict[str, Any]:
        """Parse a landscape file and merge it into the plan universe.

        Accepts a ``.zip``, a ``.csv``/``.txt`` path, or raw bytes of either.
        Plans already loaded from the Part D PUF are enriched in place --
        ``payer_id``, ``payer_name``, ``parent_org``, ``plan_type``,
        ``snp_type`` and the premium are written, and the star rating, MOOP,
        Part D indicator and contract category go into ``attrs`` -- while the
        PUF's ``formulary_id``, geography, source and source detail are
        preserved.  Plans the PUF did not carry are inserted with
        ``source='cms_landscape'`` and whatever geography the row provides.

        Args:
            path_or_bytes: Zip path, CSV path, or raw bytes.
            contract_year: Override the contract year (otherwise taken from the
                file's ``Contract Year`` column, then the file name, then
                ``settings.plan_year``).

        Returns:
            A statistics dict: ``rows``, ``plans``, ``plans_enriched``,
            ``plans_inserted``, ``geo_rows``, ``geo_unmapped``,
            ``preamble_lines``, ``contract_year``, ``files_seen`` and
            ``warnings``.
        """
        run_id = uuid.uuid4().hex[:16]
        label = str(path_or_bytes) if not isinstance(path_or_bytes, (bytes, bytearray)) \
            else "<bytes>"
        stats: Dict[str, Any] = {
            "run_id": run_id,
            "source": SOURCE_SYSTEM,
            "input": label,
            "contract_year": contract_year,
            "rows": 0,
            "plans": 0,
            "plans_enriched": 0,
            "plans_inserted": 0,
            "geo_rows": 0,
            "geo_unmapped": 0,
            "preamble_lines": 0,
            "files_seen": [],
            "columns": {},
            "warnings": [],
        }
        self.store.log(run_id, "INFO", STAGE, label, "landscape ingest started")

        with _open_binary(path_or_bytes) as opened:
            member, raw, members = opened
            stats["files_seen"] = sorted(members)
            stats["input"] = member
            text = io.TextIOWrapper(raw, encoding="utf-8-sig", errors="replace",
                                    newline="")
            header_line, rest, skipped = _sniff_header(text)
            stats["preamble_lines"] = skipped
            if header_line is None:
                self._warn(stats, "no header row containing 'Contract ID' was found")
                self.store.log(run_id, "ERROR", STAGE, label, "header row not found")
                return stats
            delimiter = _detect_delimiter(header_line)
            reader = csv.reader(itertools.chain([header_line], rest),
                                delimiter=delimiter)
            try:
                header = next(reader)
            except StopIteration:  # pragma: no cover - header_line guarantees one
                return stats
            columns = [norm_header(name) for name in header]
            cmap = self._resolve_columns(columns)
            stats["columns"] = {k: v for k, v in cmap.items() if v}
            self._consume(reader, columns, cmap, contract_year, member, run_id,
                          stats)

        self.store.log(run_id, "INFO", STAGE, label, "landscape ingest finished",
                       {k: v for k, v in stats.items()
                        if k not in ("files_seen", "warnings", "columns")})
        return stats

    # -- internals -------------------------------------------------------
    def _warn(self, stats: Dict[str, Any], message: str) -> None:
        """Append a bounded warning to the stats dict."""
        if len(stats["warnings"]) < _MAX_WARNINGS:
            stats["warnings"].append(message)

    @staticmethod
    def _resolve_columns(columns: Sequence[str]) -> Dict[str, Optional[str]]:
        """Resolve every logical column against the file's actual headers.

        ``state_county`` (the combined ``State/County Name`` layout) is
        resolved with ``allow_reverse=False``: its candidates are plain
        column names joined together (``STATE_COUNTY_NAME``), and
        ``pick_column``'s loose third pass would otherwise match that
        compound candidate against a lone ``STATE`` or ``COUNTY`` header
        (each is literally a substring of it), stealing the column that the
        separate-column layout's own ``state``/``county`` logicals need.  A
        genuine combined column is still found via an exact or
        candidate-in-header match, both unaffected by this flag.
        """
        used: Set[str] = set()
        cmap: Dict[str, Optional[str]] = {}
        for logical, candidates in COLUMN_CANDIDATES:
            col = pick_column(columns, candidates, used,
                              allow_reverse=(logical != "state_county"))
            cmap[logical] = col
            if col:
                used.add(col)
        return cmap

    def _existing_plans(self, plan_year: int) -> Dict[str, Dict[str, Any]]:
        """Load the plan rows already stored for a plan year, keyed by uid."""
        rows = self.store.query(
            "SELECT * FROM plans WHERE plan_year = ?", (plan_year,))
        return {row["plan_uid"]: row for row in rows}

    def _consume(self, reader: Iterable[Sequence[str]], columns: Sequence[str],
                 cmap: Dict[str, Optional[str]], contract_year: Optional[int],
                 source_detail: str, run_id: str, stats: Dict[str, Any]) -> None:
        """Stream data rows into batched plan upserts."""
        index = {name: pos for pos, name in enumerate(columns) if name}
        known = {col for col in cmap.values() if col}
        pending: Dict[str, Plan] = {}
        geo_seen: Dict[str, Set[Tuple[Any, ...]]] = {}
        existing: Optional[Dict[str, Dict[str, Any]]] = None
        plan_year: Optional[int] = contract_year
        enriched: Set[str] = set()
        inserted: Set[str] = set()

        def get(row: Sequence[str], logical: str) -> Optional[str]:
            col = cmap.get(logical)
            if not col:
                return None
            pos = index.get(col)
            if pos is None or pos >= len(row):
                return None
            return row[pos]

        for row in reader:
            if not row or not any((cell or "").strip() for cell in row):
                continue
            contract = (clean(get(row, "contract_id")) or "").upper()
            if not contract or contract in ("CONTRACT ID", "CONTRACT_ID"):
                continue
            stats["rows"] += 1
            if plan_year is None:
                plan_year = (to_int(get(row, "contract_year"))
                             or self._year_from_name(source_detail)
                             or int(self.settings.plan_year))
                stats["contract_year"] = plan_year
            if existing is None:
                existing = self._existing_plans(plan_year)

            plan_id = (clean(get(row, "plan_id")) or "").zfill(3)
            segment = (clean(get(row, "segment_id")) or "000").zfill(3)
            parent_org = clean(get(row, "parent_org"))
            marketing = clean(get(row, "org_marketing"))
            # CMS's own "Parent Organization Name" column is NOT a safe key
            # for payer_id. Real-world evidence: CDPHP's own Medicare contract
            # (H3388) carries Parent Organization Name = "Lifetime Healthcare,
            # Inc." -- the holding company name Excellus BCBS uses as one of
            # its own configured aliases. `slugify(parent_org)` alone turned
            # CDPHP's contract into payer_id="lifetime-healthcare-inc", and
            # the resolver's alias-matching fallback then let a completely
            # unrelated payer's query pull those plans in and crawl CDPHP's
            # own site under Excellus's name.
            #
            # The marketing name ("CDPHP Medicare Advantage") is far more
            # specific than the parent-org string and is tried first; only
            # when NEITHER resolves to one of our curated payers do we fall
            # back to inventing an id from the raw CMS text, which is the
            # right behaviour for a payer we have not configured at all.
            recipe = self.registry.find(marketing) or self.registry.find(parent_org)
            payer_id = (recipe.payer_id if recipe is not None
                       else slugify(parent_org or marketing or "") or slugify(contract))
            state_raw = clean(get(row, "state"))
            county_raw = clean(get(row, "county"))
            if state_raw is None and county_raw is None:
                state_raw, county_raw = _split_state_county(get(row, "state_county"))
            state_code = state_code_from_any(state_raw)

            key = PlanKey(lob=lob_for_contract(contract), plan_year=plan_year,
                          contract_id=contract, plan_id=plan_id,
                          segment_id=segment, state_code=state_code,
                          payer_id=payer_id)
            uid = key.uid()
            prior = existing.get(uid)

            plan = pending.get(uid)
            if plan is None:
                plan = self._build_plan(row, get, key, prior, parent_org,
                                        marketing, payer_id, columns, known,
                                        index, source_detail)
                pending[uid] = plan
                geo_seen[uid] = set()
                if prior is not None:
                    enriched.add(uid)
                else:
                    inserted.add(uid)

            # The Landscape's county list is written for EVERY plan it lists.
            # It used to be written only on first insert, so a re-ingest could
            # never repair a plan's county list -- and the county list is
            # exactly what a ZIP lookup joins on. PUF-sourced plans get the
            # Landscape's counties too: the PUF codes counties in SSA codes,
            # which need a crosswalk that is often missing, and a PUF plan
            # with no usable geography is invisible to every ZIP query.
            # plan_geo upserts are additive, so the PUF's own rows survive.
            owns_geo = True
            region_code = (clean(get(row, "pdp_region_code"))
                           if key.lob == "medicare_pdp"
                           else clean(get(row, "ma_region_code")))
            scope = (self._geo_scope(state_raw, county_raw, region_code)
                     if owns_geo else None)
            if scope is not None:
                signature = (scope.state_code, scope.county_fips,
                             scope.county_name, scope.region_code)
                if signature not in geo_seen[uid]:
                    geo_seen[uid].add(signature)
                    plan.geo.append(scope)
                    stats["geo_rows"] += 1
                    if scope.county_fips is None and scope.county_name \
                            and not _is_statewide_label(scope.county_name):
                        stats["geo_unmapped"] += 1

            if len(pending) >= BATCH_SIZE:
                self.store.upsert_plans(list(pending.values()))
                pending.clear()
                geo_seen.clear()

        if pending:
            self.store.upsert_plans(list(pending.values()))
            pending.clear()
            geo_seen.clear()

        stats["plans_enriched"] = len(enriched)
        stats["plans_inserted"] = len(inserted)
        stats["plans"] = len(enriched) + len(inserted)
        if plan_year is not None:
            stats["contract_year"] = plan_year
        self.store.log(run_id, "INFO", STAGE, source_detail, "plans merged",
                       {"enriched": stats["plans_enriched"],
                        "inserted": stats["plans_inserted"],
                        "rows": stats["rows"]})

    @staticmethod
    def _year_from_name(name: str) -> Optional[int]:
        """Contract year parsed from a ``cy2026-landscape-...`` style name."""
        match = _LANDSCAPE_NAME_RE.search(name or "")
        return int(match.group("year")) if match else None

    def _build_plan(self, row: Sequence[str], get, key: PlanKey,
                    prior: Optional[Dict[str, Any]], parent_org: Optional[str],
                    marketing: Optional[str], payer_id: str,
                    columns: Sequence[str], known: Set[str],
                    index: Dict[str, int], source_detail: str) -> Plan:
        """Merge one landscape row with any existing plan row into a `Plan`.

        Enrichment rules: landscape wins on payer identity, plan type, SNP type
        and premium; the PUF wins on ``formulary_id``, ``plan_name`` (when it
        has one), source and source detail; ``attrs`` from both are merged with
        landscape values taking precedence for keys it owns.
        """
        attrs: Dict[str, Any] = {}
        if prior is not None:
            try:
                attrs = json.loads(prior.get("attrs") or "{}") or {}
            except (TypeError, ValueError):
                attrs = {}
            if prior.get("payer_id"):
                attrs.setdefault("puf_payer_id", prior["payer_id"])

        star = clean(get(row, "star_rating"))
        moop = clean(get(row, "moop"))
        part_d = clean(get(row, "part_d_indicator"))
        category = clean(get(row, "contract_category"))
        basic_premium = clean(get(row, "part_d_basic_premium"))
        deductible = clean(get(row, "deductible"))
        premium = clean(get(row, "premium"))
        snp_type = clean(get(row, "snp_type"))
        snp_indicator = clean(get(row, "snp_indicator"))

        if star:
            attrs["overall_star_rating"] = star
        if moop:
            attrs["in_network_moop"] = moop
        if part_d:
            attrs["part_d_coverage"] = part_d
            flag = yn_to_bool(part_d)
            if flag is not None:
                attrs["offers_part_d"] = flag
        if category:
            attrs["contract_category_type"] = category
        if basic_premium:
            attrs["part_d_basic_premium"] = basic_premium
        if snp_indicator:
            attrs["snp_indicator"] = snp_indicator
        if parent_org:
            attrs["parent_organization_name"] = parent_org
        if marketing:
            attrs["organization_marketing_name"] = marketing
        attrs["landscape_source_detail"] = source_detail

        for name in columns:
            if not name or name in known:
                continue
            pos = index.get(name)
            if pos is None or pos >= len(row):
                continue
            text = clean(row[pos])
            if text is not None:
                attrs.setdefault(name.lower(), text)

        resolved_snp = snp_type
        if not resolved_snp and snp_indicator and yn_to_bool(snp_indicator) is False:
            resolved_snp = None
        prior_name = clean(prior.get("plan_name")) if prior else None
        plan_name = prior_name or clean(get(row, "plan_name")) or key.contract_id or ""

        return Plan(
            key=key,
            payer_id=payer_id,
            payer_name=marketing or parent_org or (prior or {}).get("payer_name")
            or key.contract_id or "",
            parent_org=parent_org or (clean(prior.get("parent_org")) if prior else None),
            plan_name=plan_name,
            plan_type=clean(get(row, "plan_type"))
            or (clean(prior.get("plan_type")) if prior else None),
            snp_type=resolved_snp or (clean(prior.get("snp_type")) if prior else None),
            formulary_id=(clean(prior.get("formulary_id")) if prior else None),
            formulary_version=(clean(prior.get("formulary_version")) if prior else None),
            monthly_premium=premium
            or (clean(prior.get("monthly_premium")) if prior else None),
            deductible=deductible
            or (clean(prior.get("deductible")) if prior else None),
            source=(prior.get("source") or SOURCE_SYSTEM) if prior else SOURCE_SYSTEM,
            source_detail=(prior.get("source_detail") if prior else source_detail)
            or source_detail,
            attrs=attrs,
        )
