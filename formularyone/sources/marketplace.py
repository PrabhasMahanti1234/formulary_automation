"""ACA / QHP marketplace ingestion.

45 CFR 156.122(d) obliges every QHP issuer to publish machine-readable formulary
JSON at a public URL with no login. In practice the regime produces three tiers
of data, and this module ingests all of them:

  1. CMS marketplace PUFs (``plan-attributes-puf``, ``service-area-puf``,
     ``machine-readable-url-puf``). Cheap, tabular, and the *only* reliable place
     to get a payer-published ``FormularyURL`` together with the plan identity and
     the geography it is sold in.
  2. Per-issuer ``index.json`` -> ``plans.json`` / ``drugs.json``. Rich, but
     hostile: multi-GB bodies with no ``content-length``, HTML error pages served
     with a ``.json`` suffix, invalid UTF-8, and files that simply stop mid-object.
  3. Whatever the payer site yields later (not this module's job).

Design rules that fall out of that:

* **Never load a drugs.json into memory.** :class:`StreamingJSONArrayReader` walks
  a byte iterator, tracking brace depth plus string/escape state, and yields one
  complete top-level object at a time. Everything downstream is batched.
* **Never raise on bad payer data.** ~46% of issuers emit at least one error and
  ~26% of error volume is missing formulary content. Errors are collected and
  returned as data so the pipeline can rank issuers by quality.
* **State-based exchange (SBE) states are absent from the PUFs entirely.** That is
  a structural coverage gap, recorded explicitly rather than silently accepted.
"""
from __future__ import annotations

import codecs
import csv
import io
import json
import re
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

from ..config import Settings, get_settings, load_yaml
from ..discovery.registry import PayerRegistry, get_registry
from ..db import Store
from ..geo import GeoIndex, get_geo, state_code_from_any
from ..http import Fetcher, OfflineError
from ..models import (
    DrugRecord, FormularyDocument, GeoScope, Plan, PlanDocumentLink, PlanKey,
    Verification, slugify,
)

UTC = timezone.utc

# Confidence assigned to a formulary link that came straight out of a CMS PUF.
# It is a payer-attested URL in a government file: high, but not 1.0, because the
# URL is self-reported and is not verified to still resolve.
PUF_FORMULARY_CONFIDENCE = 0.95
# plans.json is equally structured but issuer-hosted and mutable, so a notch lower.
MRF_FORMULARY_CONFIDENCE = 0.90

# States running their own exchange platform for PY2026. Their QHPs never appear
# in the CMS marketplace PUFs, so PUF-driven discovery has a hole exactly here.
SBE_STATES = frozenset({
    "CA", "CO", "CT", "DC", "GA", "ID", "IL", "KY", "ME", "MD", "MA", "MN",
    "NV", "NJ", "NM", "NY", "PA", "RI", "VA", "VT", "WA",
})

_DEFAULT_PUF_URLS = {
    "machine_readable_url_puf":
        "https://download.cms.gov/marketplace-puf/{year}/machine-readable-url-puf.zip",
    "plan_attributes_puf":
        "https://download.cms.gov/marketplace-puf/{year}/plan-attributes-puf.zip",
    "service_area_puf":
        "https://download.cms.gov/marketplace-puf/{year}/service-area-puf.zip",
}

_ZIP_MAGIC = b"PK\x03\x04"
_CHUNK = 1 << 16


# ===========================================================================
# Streaming JSON array reader
# ===========================================================================
class StreamingJSONArrayReader:
    """Incremental reader that yields top-level objects out of a JSON array.

    Written by hand rather than pulled from ``ijson`` because the requirement is
    narrow (an array of flat-ish objects) and the failure modes are wide: we must
    keep every object that arrived before a file was truncated, tolerate invalid
    UTF-8 mid-stream, and notice when an "endpoint" is really an HTML error page.

    The scanner is a 3-state machine over characters:

    ``depth == 0``
        between objects - skip whitespace and commas, open on ``{``, finish on ``]``.
    ``depth > 0``, not in string
        ``{``/``[`` deepen, ``}``/``]`` shallow; ``"`` enters string state.
    in string
        only ``\\`` (escape) and an unescaped ``"`` matter - braces and commas
        inside a string are literal text and must not move the depth counter.

    Diagnostics land in :attr:`warnings`; the reader never raises on bad input.
    """

    def __init__(self, max_object_chars: int = 32_000_000) -> None:
        self.max_object_chars = max_object_chars
        self.warnings: List[str] = []
        self.objects = 0          # objects successfully parsed and yielded
        self.bad_objects = 0      # objects that closed but failed json.loads
        self.chars = 0            # characters consumed
        self.saw_open = False     # saw the opening '[' (or a bare leading '{')
        self.saw_close = False    # saw the matching ']'
        self._depth = 0
        self._in_string = False
        self._escape = False
        self._buf: List[str] = []
        self._stopped = False

    # -- public -------------------------------------------------------------
    def iter_objects(self, chunks: Iterable[bytes]) -> Iterator[Dict[str, Any]]:
        """Yield one dict per top-level object in the array."""
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        for raw in chunks:
            if self._stopped:
                break
            if not raw:
                continue
            text = decoder.decode(raw)
            if text:
                for obj in self._feed(text):
                    yield obj
        if not self._stopped:
            tail = decoder.decode(b"", True)
            if tail:
                for obj in self._feed(tail):
                    yield obj
        self._finish()

    @property
    def truncated(self) -> bool:
        return self.saw_open and not self.saw_close and not self._stopped

    # -- scanner ------------------------------------------------------------
    def _feed(self, text: str) -> Iterator[Dict[str, Any]]:
        for ch in text:
            self.chars += 1
            if self._depth == 0:
                if not self.saw_open:
                    if ch.isspace() or ch == "﻿":
                        continue
                    if ch == "[":
                        self.saw_open = True
                        continue
                    if ch == "{":
                        # Some issuers wrap the array, or emit one bare object.
                        self.saw_open = True
                        self.saw_close = True   # nothing to close
                        self._open_object()
                        continue
                    if ch == "<":
                        self.warnings.append("html_instead_of_json")
                        self._stopped = True
                        return
                    self.warnings.append(f"unexpected_leading_char:{ch!r}")
                    self._stopped = True
                    return
                if ch.isspace() or ch == ",":
                    continue
                if ch == "]":
                    self.saw_close = True
                    continue
                if ch == "{":
                    self._open_object()
                    continue
                # Junk between elements (a stray scalar, a NUL, a BOM mid-file).
                if len(self.warnings) < 25:
                    self.warnings.append(f"skipped_char_between_objects:{ch!r}")
                continue

            # Inside an object.
            self._buf.append(ch)
            if self._in_string:
                if self._escape:
                    self._escape = False
                elif ch == "\\":
                    self._escape = True
                elif ch == '"':
                    self._in_string = False
            else:
                if ch == '"':
                    self._in_string = True
                elif ch in "{[":
                    self._depth += 1
                elif ch in "}]":
                    self._depth -= 1
                    if self._depth == 0:
                        obj = self._close_object()
                        if obj is not None:
                            yield obj
                        continue
            if len(self._buf) > self.max_object_chars:
                self.warnings.append("object_exceeded_max_chars")
                self._stopped = True
                return

    def _open_object(self) -> None:
        self._depth = 1
        self._in_string = False
        self._escape = False
        self._buf = ["{"]

    def _close_object(self) -> Optional[Dict[str, Any]]:
        raw = "".join(self._buf)
        self._buf = []
        try:
            obj = json.loads(raw)
        except Exception as exc:
            self.bad_objects += 1
            if len(self.warnings) < 25:
                self.warnings.append(f"unparseable_object:{type(exc).__name__}")
            return None
        if not isinstance(obj, dict):
            self.bad_objects += 1
            return None
        self.objects += 1
        return obj

    def _finish(self) -> None:
        if self._stopped:
            return
        if not self.saw_open:
            self.warnings.append("empty_or_non_json_body")
            return
        if self._depth > 0:
            # The classic failure: the payer's response was cut short.
            self.warnings.append(
                f"truncated_json: unterminated object after {self.objects} complete objects")
            self._buf = []
            self._depth = 0
        elif not self.saw_close:
            self.warnings.append(
                f"truncated_json: array never closed after {self.objects} objects")


def iter_json_objects(chunks: Iterable[bytes]) -> Iterator[Dict[str, Any]]:
    """Convenience wrapper when the caller does not need the diagnostics."""
    return StreamingJSONArrayReader().iter_objects(chunks)


# ===========================================================================
# small helpers
# ===========================================================================
def _norm_key(name: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(name or "").lower())


def _is_url(value: Any) -> bool:
    return isinstance(value, str) and value.strip().lower().startswith(("http://", "https://"))


def guess_kind_from_url(url: str) -> str:
    path = (url or "").split("?", 1)[0].split("#", 1)[0].lower()
    for ext, kind in ((".pdf", "pdf"), (".xlsx", "xlsx"), (".xlsm", "xlsx"),
                      (".xls", "xlsx"), (".csv", "csv"), (".json", "json"),
                      (".htm", "html"), (".html", "html")):
        if path.endswith(ext):
            return kind
    return "unknown"


def as_bool(value: Any) -> Optional[bool]:
    """Payers send real booleans, "true"/"Y"/"1", and empty strings. All of them."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    token = str(value).strip().lower()
    if token in {"true", "t", "yes", "y", "1"}:
        return True
    if token in {"false", "f", "no", "n", "0"}:
        return False
    return None


_TIER_DIGIT = re.compile(r"(?:^|[^0-9])([1-9])(?:[^0-9]|$)")


def parse_tier(tier_raw: Optional[str]) -> Tuple[Optional[int], Optional[str], bool]:
    """``drug_tier`` is UPPERCASE-HYPHENATED free text with no controlled vocabulary.

    Returns ``(tier_number_or_None, human_label, is_specialty)``. The raw string is
    always preserved verbatim by the caller in ``DrugRecord.tier_raw`` - this is a
    convenience projection, never a replacement.
    """
    if not tier_raw:
        return None, None, False
    raw = str(tier_raw).strip()
    match = _TIER_DIGIT.search(raw)
    tier = int(match.group(1)) if match else None
    label = re.sub(r"[-_]+", " ", raw).strip().title() or None
    specialty = "SPECIALTY" in raw.upper()
    return tier, label, specialty


def _chunked(data: bytes, size: int = _CHUNK) -> Iterator[bytes]:
    for i in range(0, len(data), size):
        yield data[i:i + size]


def _read_bytes(path_or_bytes: Any) -> bytes:
    if isinstance(path_or_bytes, (bytes, bytearray)):
        return bytes(path_or_bytes)
    return Path(str(path_or_bytes)).read_bytes()


def iter_puf_rows(path_or_bytes: Any,
                  warnings: Optional[List[str]] = None) -> Iterator[Dict[str, str]]:
    """Yield normalized-key rows from a CMS PUF given as ``.zip``, ``.csv`` or bytes.

    Keys are squashed to ``[a-z0-9]`` so ``"Standard Component Id"``,
    ``StandardComponentId`` and ``STANDARD_COMPONENT_ID`` all land on the same key.
    Row iteration is lazy; the zip member is streamed, not materialized.
    """
    warnings = warnings if warnings is not None else []
    is_zip = False
    if isinstance(path_or_bytes, (bytes, bytearray)):
        is_zip = bytes(path_or_bytes[:4]) == _ZIP_MAGIC
        handle: Any = io.BytesIO(bytes(path_or_bytes))
    else:
        path = Path(str(path_or_bytes))
        if not path.exists():
            warnings.append(f"missing_file:{path}")
            return
        with open(path, "rb") as probe:
            is_zip = probe.read(4) == _ZIP_MAGIC
        handle = str(path)

    if is_zip:
        try:
            zf = zipfile.ZipFile(handle)
        except Exception as exc:
            warnings.append(f"bad_zip:{type(exc).__name__}")
            return
        with zf:
            members = [n for n in zf.namelist() if n.lower().endswith((".csv", ".txt"))]
            if not members:
                warnings.append("zip_contains_no_csv")
                return
            for member in members:
                with zf.open(member) as raw:
                    text = io.TextIOWrapper(raw, encoding="utf-8-sig", errors="replace",
                                            newline="")
                    for row in csv.DictReader(text):
                        yield {_norm_key(k): (v or "").strip()
                               for k, v in row.items() if k is not None}
        return

    if isinstance(handle, str):
        with open(handle, "r", encoding="utf-8-sig", errors="replace", newline="") as fh:
            for row in csv.DictReader(fh):
                yield {_norm_key(k): (v or "").strip()
                       for k, v in row.items() if k is not None}
    else:
        text = io.StringIO(handle.getvalue().decode("utf-8-sig", "replace"))
        for row in csv.DictReader(text):
            yield {_norm_key(k): (v or "").strip()
                   for k, v in row.items() if k is not None}


def _pick(row: Dict[str, str], *names: str) -> str:
    for name in names:
        value = row.get(_norm_key(name))
        if value:
            return value
    return ""


# ===========================================================================
# MarketplaceSource
# ===========================================================================
class MarketplaceSource:
    """Ingests the ACA/QHP tier of the platform.

    Args:
        store: persistence layer.
        fetcher: HTTP layer (fixture-backed and therefore offline-safe in tests).
        settings: overrides; defaults to the fetcher's settings, then the global.
        geo: a :class:`GeoIndex` for FIPS -> SSA / county-name enrichment.
    """

    source_system = "cms_marketplace_puf"
    mrf_source_system = "aca_mrf"

    def __init__(self, store: Store, fetcher: Fetcher,
                 settings: Optional[Settings] = None,
                 geo: Optional[GeoIndex] = None,
                 registry: Optional[PayerRegistry] = None) -> None:
        self.store = store
        self.fetcher = fetcher
        self.s = settings or getattr(fetcher, "s", None) or get_settings()
        self._geo = geo
        self._sources_cfg: Optional[Dict[str, Any]] = None
        # Same defensive registry-first payer_id resolution as
        # cms_landscape.py and cms_part_d.py -- see the note there. HIOS
        # issuer names are more specific than Landscape's "Parent
        # Organization Name" and less likely to collide, but the fix is
        # cheap insurance against the same class of bug.
        self.registry = registry if registry is not None else get_registry()

    # -- config -------------------------------------------------------------
    @property
    def geo(self) -> GeoIndex:
        if self._geo is None:
            self._geo = get_geo()
        return self._geo

    @property
    def sources_cfg(self) -> Dict[str, Any]:
        if self._sources_cfg is None:
            cfg = load_yaml("sources.yaml") or {}
            self._sources_cfg = cfg.get("marketplace") or {}
        return self._sources_cfg

    def puf_url(self, key: str, plan_year: int) -> str:
        """Resolve a PUF URL from config, falling back to the pinned pattern."""
        entry = (self.sources_cfg.get(key) or {}) if isinstance(self.sources_cfg, dict) else {}
        template = entry.get("url_template") if isinstance(entry, dict) else None
        if template:
            return (template.replace("{year}", str(plan_year))
                            .replace("{YYYY}", str(plan_year)))
        if isinstance(entry, dict) and entry.get("url"):
            return str(entry["url"])
        return _DEFAULT_PUF_URLS[key].format(year=plan_year)

    # -- byte sources -------------------------------------------------------
    def _open_stream(self, url_or_path: Any,
                     max_bytes: Optional[int] = None) -> Tuple[Iterator[bytes], Dict[str, Any]]:
        """Return ``(chunk_iterator, meta)`` for a URL, a local path, or raw bytes.

        Fixtures and local files are streamed off disk, so the "must not load the
        whole file into memory" guarantee holds in tests exactly as it does in
        production.
        """
        meta: Dict[str, Any] = {"source": None, "http_status": None,
                                "error": None, "bytes": 0, "truncated_at_max_bytes": False}

        if isinstance(url_or_path, (bytes, bytearray)):
            meta["source"] = "<bytes>"
            payload = bytes(url_or_path)
            meta["bytes"] = len(payload)
            return _chunked(payload), meta

        target = str(url_or_path)
        meta["source"] = target
        local: Optional[Path] = None
        if _is_url(target):
            fixture = self.fetcher.fixtures.get(target)
            if fixture:
                local = Path(fixture)
                meta["http_status"] = 200
        else:
            local = Path(target)

        if local is not None:
            if not local.exists():
                meta["error"] = f"missing_file:{local}"
                return iter(()), meta
            return self._iter_file(local, meta, max_bytes), meta

        # Real network read (or OfflineError when there is no fixture).
        try:
            resp = self.fetcher.get(target, max_bytes=max_bytes)
        except OfflineError as exc:
            meta["error"] = f"offline:{exc}"
            return iter(()), meta
        except Exception as exc:  # pragma: no cover - defensive
            meta["error"] = f"{type(exc).__name__}: {exc}"
            return iter(()), meta
        meta["http_status"] = resp.status
        meta["final_url"] = resp.final_url
        if resp.error:
            meta["error"] = resp.error
        meta["bytes"] = len(resp.content)
        return _chunked(resp.content), meta

    @staticmethod
    def _iter_file(path: Path, meta: Dict[str, Any],
                   max_bytes: Optional[int]) -> Iterator[bytes]:
        with open(path, "rb") as fh:
            while True:
                chunk = fh.read(_CHUNK)
                if not chunk:
                    break
                if max_bytes is not None and meta["bytes"] + len(chunk) > max_bytes:
                    chunk = chunk[: max(0, max_bytes - meta["bytes"])]
                    meta["bytes"] += len(chunk)
                    meta["truncated_at_max_bytes"] = True
                    if chunk:
                        yield chunk
                    return
                meta["bytes"] += len(chunk)
                yield chunk

    # -- persistence helpers -----------------------------------------------
    def _register_document(self, url: str, plan_year: int,
                           payer_id: Optional[str] = None,
                           title: Optional[str] = None) -> Optional[str]:
        url = (url or "").strip()
        if not _is_url(url):
            return None
        doc = FormularyDocument(
            doc_id=FormularyDocument.id_for_url(url),
            url=url,
            kind=guess_kind_from_url(url),
            payer_id=payer_id,
            plan_year=plan_year,
            title=title,
        )
        self.store.upsert_document(doc)
        return doc.doc_id

    def _link(self, plan_uid: str, doc_id: str, method: str, confidence: float,
              reasons: Sequence[str] = ()) -> None:
        # link_plan_document upserts on (plan_uid, doc_id) and always overwrites
        # confidence with the latest value. Several sources can point at the same
        # document (e.g. the Plan Attributes PUF's FormularyURL and plans.json's
        # formulary_url are frequently identical) with different confidence, so a
        # later, lower-confidence source must not downgrade an existing link.
        existing = self.store.one(
            "SELECT confidence FROM plan_documents WHERE plan_uid=? AND doc_id=?",
            (plan_uid, doc_id),
        )
        if existing is not None and existing.get("confidence") is not None:
            confidence = max(confidence, float(existing["confidence"]))
        self.store.link_plan_document(PlanDocumentLink(
            plan_uid=plan_uid,
            doc_id=doc_id,
            method=method,  # type: ignore[arg-type]
            confidence=confidence,
            verification=Verification(
                verified=confidence >= PUF_FORMULARY_CONFIDENCE,
                confidence=confidence,
                signals={"structured_source": 1.0},
                reasons=list(reasons),
            ),
            is_primary=True,
            discovered_at=datetime.now(UTC),
        ))

    def _upsert_payer(self, payer_id: str, name: str) -> None:
        self.store.execute(
            """INSERT INTO payers (payer_id, name, parent_org, domains, lobs, attrs, updated_at)
               VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(payer_id) DO UPDATE SET
                 name=COALESCE(excluded.name, payers.name),
                 updated_at=excluded.updated_at""",
            (payer_id, name, None, "[]", '["aca_individual"]', "{}",
             datetime.now(UTC).isoformat()),
        )

    # ------------------------------------------------------------------
    # 1. Plan Attributes PUF
    # ------------------------------------------------------------------
    def ingest_plan_attributes(self, path_or_bytes: Any, plan_year: int) -> Dict[str, Any]:
        """Ingest the Plan Attributes PUF into ``Plan`` rows and formulary documents.

        One :class:`Plan` per ``StandardComponentId`` (the 14-char HIOS plan id that
        ``drugs.json`` also keys on). The 17-char ``PlanId`` CSR variants collapse
        into ``attrs['csr_variants']`` rather than becoming separate plans - they
        share a formulary.

        Every non-empty ``FormularyURL`` becomes a :class:`FormularyDocument` linked
        to its plan with ``method='structured_source'`` and confidence 0.95. Blank
        URLs produce nothing at all (no placeholder document).
        """
        warnings: List[str] = []
        stats: Dict[str, Any] = {
            "rows": 0, "plans": 0, "with_formulary_url": 0, "issuers": 0,
            "documents": 0, "links": 0, "skipped_rows": 0, "states": [],
            "sbe_states_seen": [], "warnings": warnings,
        }

        grouped: Dict[str, Dict[str, Any]] = {}
        issuers: Dict[str, str] = {}
        for row in iter_puf_rows(path_or_bytes, warnings):
            stats["rows"] += 1
            scid = _pick(row, "StandardComponentId", "StandardComponentID")
            if not scid:
                stats["skipped_rows"] += 1
                if len(warnings) < 25:
                    warnings.append("row_missing_standard_component_id")
                continue
            issuer_id = _pick(row, "IssuerId", "IssuerID")
            state = state_code_from_any(_pick(row, "StateCode", "State")) or ""
            if not state and len(scid) >= 7:
                # SCID layout: 5-digit issuer + 2-letter state + 7 chars.
                state = state_code_from_any(scid[5:7]) or ""
            issuer_name = _pick(row, "IssuerMarketPlaceMarketingName", "IssuerName",
                                "IssuerMarketplaceMarketingName")
            if issuer_id and issuer_name:
                issuers.setdefault(issuer_id, issuer_name)

            entry = grouped.get(scid)
            if entry is None:
                entry = {
                    "scid": scid,
                    "issuer_id": issuer_id,
                    "state": state,
                    "plan_name": _pick(row, "PlanMarketingName") or scid,
                    "plan_type": _pick(row, "PlanType") or None,
                    "metal_level": _pick(row, "MetalLevel") or None,
                    "service_area_id": _pick(row, "ServiceAreaId", "ServiceAreaID") or None,
                    "formulary_id": _pick(row, "FormularyId", "FormularyID") or None,
                    "formulary_urls": [],
                    "csr_variants": [],
                    "network_id": _pick(row, "NetworkId", "NetworkID") or None,
                    "market_coverage": _pick(row, "MarketCoverage") or None,
                    "dental_only": _pick(row, "DentalOnlyPlan") or None,
                }
                grouped[scid] = entry
            else:
                entry["issuer_id"] = entry["issuer_id"] or issuer_id
                entry["state"] = entry["state"] or state
                entry["formulary_id"] = entry["formulary_id"] or (
                    _pick(row, "FormularyId", "FormularyID") or None)
                entry["service_area_id"] = entry["service_area_id"] or (
                    _pick(row, "ServiceAreaId", "ServiceAreaID") or None)

            variant = _pick(row, "PlanId", "PlanID")
            if variant and variant != scid and variant not in entry["csr_variants"]:
                entry["csr_variants"].append(variant)
            furl = _pick(row, "FormularyURL", "FormularyUrl")
            if furl and _is_url(furl) and furl not in entry["formulary_urls"]:
                entry["formulary_urls"].append(furl)
            elif furl and not _is_url(furl) and len(warnings) < 25:
                warnings.append(f"non_http_formulary_url:{furl[:80]}")

        plans: List[Plan] = []
        doc_links: List[Tuple[str, str, str]] = []   # (plan_uid, doc_id, url)
        states_seen: set = set()
        for entry in grouped.values():
            issuer_id = entry["issuer_id"] or (entry["scid"][:5] if entry["scid"] else "")
            issuer_name = issuers.get(issuer_id) or f"HIOS Issuer {issuer_id}"
            recipe = self.registry.find(issuer_name) if issuers.get(issuer_id) else None
            payer_id = (recipe.payer_id if recipe is not None
                       else slugify(issuer_name) if issuers.get(issuer_id)
                       else f"hios-{issuer_id}")
            key = PlanKey(lob="aca_individual", plan_year=plan_year,
                          hios_plan_id=entry["scid"], state_code=entry["state"] or None)
            plan = Plan(
                key=key,
                payer_id=payer_id,
                payer_name=issuer_name,
                plan_name=entry["plan_name"],
                plan_type=entry["plan_type"],
                formulary_id=entry["formulary_id"],
                geo=[],
                source="cms_marketplace_puf",
                source_detail="plan-attributes-puf",
                attrs={
                    "issuer_id": issuer_id,
                    "state_code": entry["state"],
                    "metal_level": entry["metal_level"],
                    "service_area_id": entry["service_area_id"],
                    "network_id": entry["network_id"],
                    "market_coverage": entry["market_coverage"],
                    "csr_variants": entry["csr_variants"],
                    "formulary_urls": entry["formulary_urls"],
                },
            )
            plans.append(plan)
            if entry["state"]:
                states_seen.add(entry["state"])
            if issuer_id:
                self._upsert_payer(payer_id, issuer_name)
            for url in entry["formulary_urls"]:
                doc_id = self._register_document(
                    url, plan_year, payer_id=payer_id,
                    title=f"{entry['plan_name']} formulary (Plan Attributes PUF)")
                if doc_id:
                    doc_links.append((plan.uid(), doc_id, url))

        if plans:
            self.store.upsert_plans(plans)
        seen_docs: set = set()
        for plan_uid, doc_id, url in doc_links:
            self._link(plan_uid, doc_id, "structured_source", PUF_FORMULARY_CONFIDENCE,
                       reasons=["plan-attributes-puf FormularyURL"])
            seen_docs.add(doc_id)

        stats["plans"] = len(plans)
        stats["issuers"] = len({p.attrs.get("issuer_id") for p in plans} - {None, ""})
        stats["with_formulary_url"] = sum(1 for p in plans if p.attrs.get("formulary_urls"))
        stats["documents"] = len(seen_docs)
        stats["links"] = len(doc_links)
        stats["states"] = sorted(states_seen)
        stats["sbe_states_seen"] = sorted(states_seen & SBE_STATES)
        if stats["plans"] and not stats["with_formulary_url"]:
            warnings.append("no_formulary_urls_in_puf")
        return stats

    # ------------------------------------------------------------------
    # 2. Service Area PUF -> GeoScope
    # ------------------------------------------------------------------
    def ingest_service_area(self, path_or_bytes: Any, plan_year: int) -> Dict[str, Any]:
        """Map ``ServiceAreaId`` -> county FIPS (or statewide) and attach to plans.

        The PUF's ``County`` column is a 5-digit **FIPS** code. It is deliberately
        not passed through the SSA crosswalk; instead the SSA code is looked up and
        stored alongside, so a later Medicare-style join cannot silently pick up the
        wrong code system.
        """
        warnings: List[str] = []
        stats: Dict[str, Any] = {
            "rows": 0, "service_areas": 0, "counties": 0, "statewide_areas": 0,
            "plans_updated": 0, "geo_rows": 0, "unmatched_service_areas": [],
            "warnings": warnings,
        }

        areas: Dict[Tuple[str, str], Dict[str, Any]] = {}
        by_id: Dict[str, Dict[str, Any]] = {}
        for row in iter_puf_rows(path_or_bytes, warnings):
            stats["rows"] += 1
            sa_id = _pick(row, "ServiceAreaId", "ServiceAreaID")
            if not sa_id:
                continue
            issuer_id = _pick(row, "IssuerId", "IssuerID")
            state = state_code_from_any(_pick(row, "StateCode", "State")) or ""
            statewide = (as_bool(_pick(row, "CoverEntireState")) or False)
            county = re.sub(r"\D", "", _pick(row, "County", "CountyFIPS", "FIPS"))
            entry = areas.setdefault((issuer_id, sa_id), {
                "state": state, "statewide": False, "counties": set(),
                "name": _pick(row, "ServiceAreaName") or None,
            })
            entry["state"] = entry["state"] or state
            if statewide:
                entry["statewide"] = True
            if county:
                entry["counties"].add(county.zfill(5)[:5])
            by_id.setdefault(sa_id, entry)

        stats["service_areas"] = len(areas)
        stats["statewide_areas"] = sum(1 for e in areas.values() if e["statewide"])
        stats["counties"] = len({c for e in areas.values() for c in e["counties"]})

        plan_rows = self.store.query(
            "SELECT plan_uid, state_code, attrs FROM plans WHERE lob=? AND plan_year=?",
            ("aca_individual", plan_year))
        geo_rows: List[Tuple[Any, ...]] = []
        unmatched: set = set()
        for row in plan_rows:
            try:
                attrs = json.loads(row.get("attrs") or "{}")
            except Exception:
                attrs = {}
            sa_id = attrs.get("service_area_id")
            if not sa_id:
                continue
            issuer_id = attrs.get("issuer_id") or ""
            entry = areas.get((issuer_id, sa_id)) or by_id.get(sa_id)
            if not entry:
                unmatched.add(sa_id)
                continue
            state = entry["state"] or row.get("state_code") or ""
            scopes: List[GeoScope] = []
            if entry["counties"]:
                for fips in sorted(entry["counties"]):
                    scopes.append(GeoScope(
                        state_code=self.geo.state_for_fips(fips) or state or "",
                        county_fips=fips,
                        ssa_county_code=self.geo.ssa_for_fips(fips),
                        county_name=self.geo.county_name(fips),
                    ))
            elif entry["statewide"] and state:
                scopes.append(GeoScope(state_code=state, county_fips=None,
                                       county_name=None, nationwide=False))
            if not scopes:
                continue
            for scope in scopes:
                geo_rows.append((row["plan_uid"], scope.state_code,
                                 scope.county_fips or "", scope.ssa_county_code,
                                 scope.county_name, scope.region_code,
                                 1 if scope.nationwide else 0))
            stats["plans_updated"] += 1

        if geo_rows:
            self.store.executemany(
                """INSERT INTO plan_geo (plan_uid, state_code, county_fips,
                    ssa_county_code, county_name, region_code, nationwide)
                   VALUES (?,?,?,?,?,?,?)
                   ON CONFLICT(plan_uid, state_code, county_fips) DO UPDATE SET
                     ssa_county_code=excluded.ssa_county_code,
                     county_name=excluded.county_name,
                     region_code=excluded.region_code""",
                geo_rows)
        stats["geo_rows"] = len(geo_rows)
        stats["unmatched_service_areas"] = sorted(unmatched)[:50]
        if unmatched:
            warnings.append(f"unmatched_service_areas:{len(unmatched)}")
        return stats

    # ------------------------------------------------------------------
    # 3. Machine-readable URL PUF
    # ------------------------------------------------------------------
    def load_issuer_index(self, plan_year: int,
                          path_or_bytes: Any = None) -> List[Dict[str, Any]]:
        """Return ``[{'state','issuer_id','index_url', ...}]`` from the MR-PUF.

        ``Issuer Name`` is only populated in the 2016 vintage, so it is carried
        through when present but never relied on. Duplicate (issuer, url) pairs are
        collapsed - issuers routinely file the same index once per state.
        """
        warnings: List[str] = []
        if path_or_bytes is None:
            url = self.puf_url("machine_readable_url_puf", plan_year)
            chunks, meta = self._open_stream(url)
            payload = b"".join(chunks)
            if meta.get("error") or not payload:
                return []
            path_or_bytes = payload

        out: List[Dict[str, Any]] = []
        seen: set = set()
        for row in iter_puf_rows(path_or_bytes, warnings):
            index_url = _pick(row, "URLSubmitted", "URL Submitted", "IndexURL", "URL")
            issuer_id = _pick(row, "IssuerID", "Issuer ID", "IssuerId")
            state = state_code_from_any(_pick(row, "State", "StateCode")) or ""
            if not _is_url(index_url):
                continue
            dedupe = (issuer_id, index_url)
            if dedupe in seen:
                continue
            seen.add(dedupe)
            out.append({
                "state": state,
                "issuer_id": issuer_id,
                "index_url": index_url.strip(),
                "issuer_name": _pick(row, "IssuerName", "Issuer Name") or None,
                "tech_poc_email": _pick(row, "TechPOCEmail", "Tech POC Email") or None,
                "plan_year": plan_year,
            })
        return out

    def coverage_gaps(self, rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
        """Which SBE states the MR-PUF simply does not describe."""
        present = {r.get("state") for r in rows if r.get("state")}
        return {
            "states_in_puf": sorted(present),
            "sbe_states_missing": sorted(SBE_STATES - present),
            "note": "SBE states are absent from the CMS marketplace PUFs entirely; "
                    "their QHP formularies require per-exchange discovery.",
        }

    # ------------------------------------------------------------------
    # 4. index.json
    # ------------------------------------------------------------------
    def fetch_index_document(self, index_url: str) -> Dict[str, Any]:
        """GET an issuer ``index.json``, surviving everything issuers actually serve.

        Handled without raising: an HTML error/landing page, invalid UTF-8, a body
        truncated mid-document, a JSON array instead of an object, and string values
        where arrays were promised. Problems are returned in ``errors``.
        """
        result: Dict[str, Any] = {
            "url": index_url, "provider_urls": [], "formulary_urls": [],
            "plan_urls": [], "errors": [], "http_status": None,
        }
        try:
            resp = self.fetcher.get(index_url)
        except OfflineError as exc:
            result["errors"].append(f"offline: {exc}")
            return result
        except Exception as exc:  # pragma: no cover - defensive
            result["errors"].append(f"fetch_failed: {type(exc).__name__}: {exc}")
            return result

        result["http_status"] = resp.status
        result["final_url"] = resp.final_url
        if resp.error:
            result["errors"].append(f"transport: {resp.error}")
        if not resp.content:
            result["errors"].append("empty_body")
            return result
        if resp.status and not (200 <= resp.status < 300):
            result["errors"].append(f"http_status:{resp.status}")

        text = resp.content.decode("utf-8", errors="replace")
        if "�" in text:
            result["errors"].append("invalid_utf8_replaced")
        stripped = text.lstrip("﻿ \t\r\n")
        if stripped[:1] == "<" or re.match(r"(?is)^\s*<!doctype|^\s*<html", stripped):
            result["errors"].append("html_instead_of_json")
            return result

        payload: Any = None
        try:
            payload = json.loads(stripped)
        except Exception as exc:
            result["errors"].append(f"json_decode_failed: {type(exc).__name__}")
            payload = self._salvage_index(stripped, result)

        if payload is None:
            return result
        if isinstance(payload, list):
            # A handful of issuers publish a list of index objects.
            merged: Dict[str, List[str]] = {"provider_urls": [], "formulary_urls": [],
                                            "plan_urls": []}
            for item in payload:
                if isinstance(item, dict):
                    for field in merged:
                        merged[field].extend(_as_url_list(item.get(field)))
            payload = merged
        if not isinstance(payload, dict):
            result["errors"].append("index_not_an_object")
            return result

        for field in ("provider_urls", "formulary_urls", "plan_urls"):
            urls = _as_url_list(payload.get(field))
            if payload.get(field) is not None and not isinstance(payload.get(field), list):
                result["errors"].append(f"{field}_not_a_list")
            result[field] = _dedupe(urls)
        if not result["formulary_urls"]:
            # The single largest error class in the wild.
            result["errors"].append("missing_formulary_content")
        return result

    @staticmethod
    def _salvage_index(text: str, result: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Pull the three arrays out of a truncated/garbled index by brute force."""
        salvaged: Dict[str, List[str]] = {}
        for field in ("provider_urls", "formulary_urls", "plan_urls"):
            match = re.search(rf'"{field}"\s*:\s*\[(.*?)(?:\]|$)', text, re.S)
            if not match:
                continue
            salvaged[field] = re.findall(r'"(https?://[^"\\]+)"', match.group(1))
        if salvaged:
            result["errors"].append("salvaged_truncated_index")
            return salvaged
        return None

    # ------------------------------------------------------------------
    # 5. drugs.json
    # ------------------------------------------------------------------
    def ingest_drugs_json(self, url_or_path: Any, plan_year: int,
                          issuer_id: Optional[str] = None,
                          max_bytes: Optional[int] = None) -> Dict[str, Any]:
        """Stream a ``drugs.json`` array into :class:`DrugRecord` rows.

        The file is walked one object at a time by
        :class:`StreamingJSONArrayReader` and flushed to the store in batches, so
        peak memory is a batch, not a file. Each ``(drug, plan)`` pair becomes one
        record keyed ``formulary_key = f'hios:{plan_id}'``; the payer's
        ``drug_tier`` free text is preserved verbatim in ``tier_raw``.

        Records whose ``years`` list is present and excludes ``plan_year`` are
        skipped and counted, not silently mixed into the wrong year.
        """
        warnings: List[str] = []
        errors: List[str] = []
        stats: Dict[str, Any] = {
            "source": str(url_or_path), "drugs": 0, "records": 0, "formularies": 0,
            "skipped_off_year": 0, "malformed_drugs": 0, "bytes": 0,
            "warnings": warnings, "errors": errors, "truncated": False,
        }

        doc_id = None
        if _is_url(str(url_or_path)):
            doc_id = self._register_document(str(url_or_path), plan_year,
                                             title="issuer drugs.json")
        chunks, meta = self._open_stream(url_or_path, max_bytes=max_bytes)
        if meta.get("error"):
            errors.append(str(meta["error"]))
            return stats

        reader = StreamingJSONArrayReader()
        batch: List[DrugRecord] = []
        seen_keys: set = set()
        for drug in reader.iter_objects(chunks):
            stats["drugs"] += 1
            name = drug.get("drug_name") or drug.get("drugName") or ""
            rxcui = drug.get("rxnorm_id") or drug.get("rxnormId")
            plan_entries = drug.get("plans")
            if not isinstance(plan_entries, list) or not plan_entries:
                stats["malformed_drugs"] += 1
                if len(warnings) < 25:
                    warnings.append("drug_without_plans")
                continue
            for entry in plan_entries:
                if not isinstance(entry, dict):
                    stats["malformed_drugs"] += 1
                    continue
                plan_id = str(entry.get("plan_id") or "").strip()
                if not plan_id:
                    stats["malformed_drugs"] += 1
                    continue
                years = entry.get("years")
                if isinstance(years, list) and years:
                    try:
                        year_ints = {int(y) for y in years}
                    except Exception:
                        year_ints = set()
                    if year_ints and plan_year not in year_ints:
                        stats["skipped_off_year"] += 1
                        continue
                formulary_key = f"hios:{plan_id}"
                if formulary_key not in seen_keys:
                    # Idempotent re-ingest: clear this formulary's previous MRF rows
                    # the first time we touch it in this run.
                    self.store.delete_drug_records(formulary_key,
                                                   source=self.mrf_source_system)
                    seen_keys.add(formulary_key)
                tier_raw = entry.get("drug_tier")
                tier_raw = None if tier_raw is None else str(tier_raw)
                tier, tier_label, specialty = parse_tier(tier_raw)
                batch.append(DrugRecord(
                    formulary_key=formulary_key,
                    source=self.mrf_source_system,   # type: ignore[arg-type]
                    doc_id=doc_id,
                    drug_name_raw=str(name or ""),
                    rxcui=str(rxcui) if rxcui not in (None, "") else None,
                    tier_raw=tier_raw,
                    tier=tier,
                    tier_label=tier_label,
                    specialty=specialty or None,
                    prior_auth=as_bool(entry.get("prior_authorization")),
                    step_therapy=as_bool(entry.get("step_therapy")),
                    quantity_limit=as_bool(entry.get("quantity_limit")),
                    attrs={
                        "plan_id": plan_id,
                        "plan_id_type": entry.get("plan_id_type"),
                        "years": years,
                        "issuer_id": issuer_id or (plan_id[:5] if len(plan_id) >= 5 else None),
                        "plan_year": plan_year,
                    },
                ))
                if len(batch) >= 2000:
                    stats["records"] += self.store.insert_drug_records(batch)
                    batch = []
        if batch:
            stats["records"] += self.store.insert_drug_records(batch)

        stats["formularies"] = len(seen_keys)
        stats["bytes"] = meta.get("bytes", 0)
        warnings.extend(reader.warnings)
        if meta.get("truncated_at_max_bytes"):
            warnings.append("stopped_at_max_bytes")
        stats["truncated"] = any(w.startswith("truncated_json") for w in reader.warnings) \
            or bool(meta.get("truncated_at_max_bytes"))
        stats["bad_objects"] = reader.bad_objects
        if stats["drugs"] == 0 and not errors:
            errors.append("no_drug_objects_parsed")
        return stats

    # ------------------------------------------------------------------
    # 6. plans.json
    # ------------------------------------------------------------------
    def ingest_plans_json(self, url_or_path: Any, plan_year: int) -> Dict[str, Any]:
        """Stream a ``plans.json`` array into plan attributes + formulary documents.

        Tier cost-sharing lands in ``Plan.attrs['cost_sharing']`` (a list, one entry
        per tier, each with its pharmacy-type rows), and every ``formulary_url``
        becomes a document linked with ``method='structured_source'``.

        Existing ``attrs`` are merged rather than replaced, so a plan already loaded
        from the Plan Attributes PUF keeps its metal level and service area.
        """
        warnings: List[str] = []
        errors: List[str] = []
        stats: Dict[str, Any] = {
            "source": str(url_or_path), "plans": 0, "with_formulary_url": 0,
            "documents": 0, "links": 0, "tiers": 0, "cost_sharing_rows": 0,
            "skipped_off_year": 0, "bytes": 0,
            "warnings": warnings, "errors": errors,
        }
        chunks, meta = self._open_stream(url_or_path)
        if meta.get("error"):
            errors.append(str(meta["error"]))
            return stats

        reader = StreamingJSONArrayReader()
        to_upsert: List[Plan] = []
        links: List[Tuple[str, str]] = []
        doc_ids: set = set()
        for obj in reader.iter_objects(chunks):
            plan_id = str(obj.get("plan_id") or "").strip()
            if not plan_id:
                if len(warnings) < 25:
                    warnings.append("plan_object_without_plan_id")
                continue
            years = obj.get("years")
            if isinstance(years, list) and years:
                try:
                    year_ints = {int(y) for y in years}
                except Exception:
                    year_ints = set()
                if year_ints and plan_year not in year_ints:
                    stats["skipped_off_year"] += 1
                    continue

            tiers: List[Dict[str, Any]] = []
            for tier_entry in (obj.get("formulary") or []):
                if not isinstance(tier_entry, dict):
                    continue
                cost_rows = []
                for cs in (tier_entry.get("cost_sharing") or []):
                    if not isinstance(cs, dict):
                        continue
                    cost_rows.append({
                        "pharmacy_type": cs.get("pharmacy_type"),
                        "copay_amount": cs.get("copay_amount"),
                        "copay_opt": cs.get("copay_opt"),
                        "coinsurance_rate": cs.get("coinsurance_rate"),
                        "coinsurance_opt": cs.get("coinsurance_opt"),
                    })
                tier_raw = tier_entry.get("drug_tier")
                tier_num, tier_label, specialty = parse_tier(
                    None if tier_raw is None else str(tier_raw))
                tiers.append({
                    "drug_tier": tier_raw,
                    "tier": tier_num,
                    "tier_label": tier_label,
                    "specialty": specialty,
                    "mail_order": as_bool(tier_entry.get("mail_order")),
                    "cost_sharing": cost_rows,
                })
                stats["cost_sharing_rows"] += len(cost_rows)
            stats["tiers"] += len(tiers)

            key = PlanKey(lob="aca_individual", plan_year=plan_year,
                          hios_plan_id=plan_id,
                          state_code=(plan_id[5:7] if len(plan_id) >= 7 else None))
            uid = key.uid()
            existing = self.store.one(
                """SELECT payer_id, payer_name, plan_name, plan_type, formulary_id, attrs
                   FROM plans WHERE plan_uid=?""", (uid,)) or {}
            try:
                attrs = json.loads(existing.get("attrs") or "{}")
            except Exception:
                attrs = {}
            issuer_id = attrs.get("issuer_id") or (plan_id[:5] if len(plan_id) >= 5 else "")
            payer_id = existing.get("payer_id") or (f"hios-{issuer_id}" if issuer_id else "unknown")
            payer_name = existing.get("payer_name") or f"HIOS Issuer {issuer_id}"
            marketing_name = obj.get("marketing_name") or existing.get("plan_name") or plan_id

            formulary_url = obj.get("formulary_url")
            attrs.update({
                "issuer_id": issuer_id or attrs.get("issuer_id"),
                "cost_sharing": tiers,
                "tier_names": [t["drug_tier"] for t in tiers],
                "formulary_url": formulary_url,
                "summary_url": obj.get("summary_url"),
                "marketing_url": obj.get("marketing_url"),
                "plan_contact": obj.get("plan_contact"),
                "last_updated_on": obj.get("last_updated_on"),
                "network": obj.get("network"),
                "years": years,
                "mrf_plan_id_type": obj.get("plan_id_type"),
            })
            to_upsert.append(Plan(
                key=key,
                payer_id=payer_id,
                payer_name=payer_name,
                plan_name=str(marketing_name),
                plan_type=existing.get("plan_type"),
                formulary_id=existing.get("formulary_id"),
                source="aca_mrf",
                source_detail="plans.json",
                attrs=attrs,
            ))
            stats["plans"] += 1

            if _is_url(str(formulary_url or "")):
                stats["with_formulary_url"] += 1
                doc_id = self._register_document(
                    str(formulary_url), plan_year, payer_id=payer_id,
                    title=f"{marketing_name} formulary (plans.json)")
                if doc_id:
                    doc_ids.add(doc_id)
                    links.append((uid, doc_id))
            if len(to_upsert) >= 500:
                self.store.upsert_plans(to_upsert)
                to_upsert = []
        if to_upsert:
            self.store.upsert_plans(to_upsert)
        for uid, doc_id in links:
            self._link(uid, doc_id, "structured_source", MRF_FORMULARY_CONFIDENCE,
                       reasons=["plans.json formulary_url"])

        stats["documents"] = len(doc_ids)
        stats["links"] = len(links)
        stats["bytes"] = meta.get("bytes", 0)
        warnings.extend(reader.warnings)
        return stats

    # ------------------------------------------------------------------
    # 7. whole-issuer sync
    # ------------------------------------------------------------------
    def sync_issuer(self, index_url: str, plan_year: int,
                    issuer_id: Optional[str] = None,
                    load_drugs: bool = True) -> Dict[str, Any]:
        """Walk one issuer end to end: index.json -> plans.json -> drugs.json.

        Returns an aggregate report. Nothing here raises: a broken issuer produces
        a report full of errors, which is how issuer data quality gets measured.
        """
        report: Dict[str, Any] = {
            "index_url": index_url, "issuer_id": issuer_id, "plan_year": plan_year,
            "errors": [], "plan_files": [], "drug_files": [],
            "plans": 0, "records": 0, "documents": 0, "formularies": 0,
            "ok": False,
        }
        index = self.fetch_index_document(index_url)
        report["index"] = index
        report["errors"].extend(index.get("errors") or [])

        for url in index.get("plan_urls") or []:
            stats = self.ingest_plans_json(url, plan_year)
            report["plan_files"].append(stats)
            report["plans"] += stats.get("plans", 0)
            report["documents"] += stats.get("documents", 0)
            report["errors"].extend(f"plans.json {url}: {e}" for e in stats.get("errors", []))

        if load_drugs:
            for url in index.get("formulary_urls") or []:
                stats = self.ingest_drugs_json(url, plan_year, issuer_id=issuer_id)
                report["drug_files"].append(stats)
                report["records"] += stats.get("records", 0)
                report["formularies"] += stats.get("formularies", 0)
                report["errors"].extend(
                    f"drugs.json {url}: {e}" for e in stats.get("errors", []))

        report["ok"] = bool(report["plans"] or report["records"]) and \
            "html_instead_of_json" not in (index.get("errors") or [])
        return report


def _as_url_list(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value.strip()] if _is_url(value) else []
    if isinstance(value, list):
        out = []
        for item in value:
            if isinstance(item, str) and _is_url(item):
                out.append(item.strip())
            elif isinstance(item, dict):
                for candidate in item.values():
                    if isinstance(candidate, str) and _is_url(candidate):
                        out.append(candidate.strip())
        return out
    return []


def _dedupe(values: Iterable[str]) -> List[str]:
    seen: set = set()
    out: List[str] = []
    for value in values:
        if value not in seen:
            seen.add(value)
            out.append(value)
    return out
