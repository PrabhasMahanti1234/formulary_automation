"""Parsers for non-PDF formulary documents: HTML tables and XLSX/CSV exports.

These carry the same continuation/class-heading/tier-domain logic as
:mod:`formularyone.ingest.parse_pdf` (a payer HTML page or spreadsheet export
still wraps a long drug name across two ``<tr>``s or two spreadsheet rows
often enough that ignoring it would silently drop text), but column
*positions* don't need geometric detection here -- header cells are matched
by fuzzy name instead of by x-range, since HTML/XLSX give us real columns.
"""
from __future__ import annotations

import io
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Union

import openpyxl
import pandas as pd
from bs4 import BeautifulSoup
from rapidfuzz import fuzz

from ..models import DrugRecord

__all__ = ["parse_html_formulary", "parse_tabular_formulary"]

SOURCE_SYSTEM = "payer_site"

_TIER_DOMAIN_DEFAULT = frozenset("12345678")

COLUMN_CANDIDATES = {
    "drug_name": ["drug name", "medication name", "generic name", "brand name",
                  "drug", "medication"],
    "drug_tier": ["drug tier", "tier", "coverage tier", "formulary tier"],
    "requirements": ["requirements/limits", "requirements & limits", "requirements",
                     "limits", "utilization management", "notes/restrictions",
                     "coverage requirements & limits"],
    "therapeutic_class": ["therapeutic class", "drug class", "class"],
    "notes": ["notes", "comments"],
}

FLAG_KEYWORDS = {
    "prior_auth": ("prior auth",),
    "step_therapy": ("step therapy",),
    "quantity_limit": ("quantity limit",),
    "part_b_vs_d": ("part b", "b vs d", "b/d"),
    "limited_access": ("limited access", "limited distribution"),
    "specialty": ("specialty",),
}
BARE_CODE_FLAGS = {
    "PA": "prior_auth", "ST": "step_therapy", "QL": "quantity_limit",
    "QLL": "quantity_limit", "B/D": "part_b_vs_d", "BD": "part_b_vs_d",
    "LA": "limited_access", "SP": "specialty",
}


def _resolve_flags(requirements_raw: Optional[str], legend: Dict[str, str]) -> Dict[str, bool]:
    flags = {k: False for k in FLAG_KEYWORDS}
    if not requirements_raw:
        return flags
    for code in re.split(r"[;,]", requirements_raw):
        code = code.strip().upper()
        if not code:
            continue
        desc = (legend.get(code) or "").lower()
        haystack = f"{code.lower()} {desc}"
        for flag, kws in FLAG_KEYWORDS.items():
            if any(kw in haystack for kw in kws):
                flags[flag] = True
        bare = BARE_CODE_FLAGS.get(code)
        if bare:
            flags[bare] = True
    return flags


def _join(existing: Optional[str], addition: str, sep: str) -> str:
    existing = existing or ""
    addition = addition or ""
    if existing and addition:
        return existing + sep + addition
    return existing or addition


def _best_column_match(header_text: str, threshold: float = 65.0) -> Optional[str]:
    header_norm = re.sub(r"\s+", " ", (header_text or "").strip().lower())
    if not header_norm:
        return None
    best_name, best_score = None, 0.0
    for canon, candidates in COLUMN_CANDIDATES.items():
        for cand in candidates:
            score = fuzz.token_set_ratio(header_norm, cand)
            if score > best_score:
                best_name, best_score = canon, score
    return best_name if best_score >= threshold else None


def _row_is_new_drug(tier_txt: str, tier_domain: Sequence[str]) -> bool:
    t = (tier_txt or "").strip()
    if not t:
        return False
    return t in set(tier_domain) or re.sub(r"[^0-9]", "", t) in set(tier_domain)


def _tier_value(tier_txt: str) -> Optional[int]:
    digits = re.sub(r"[^0-9]", "", tier_txt or "")
    return int(digits) if digits else None


# ---------------------------------------------------------------------------
# HTML
# ---------------------------------------------------------------------------
def _detect_header_row(rows) -> "tuple[Optional[int], Dict[int, str]]":
    for idx, tr in enumerate(rows[:5]):
        cells = tr.find_all(["th", "td"])
        if len(cells) < 2:
            continue
        col_map: Dict[int, str] = {}
        for i, c in enumerate(cells):
            name = _best_column_match(c.get_text(" ", strip=True))
            if name:
                col_map[i] = name
        if "drug_name" in col_map.values() and "drug_tier" in col_map.values():
            return idx, col_map
    return None, {}


def parse_html_formulary(html: str, doc_id: str, formulary_key: str,
                         base_url: Optional[str] = None) -> List[DrugRecord]:
    """Parse drug rows out of an HTML formulary page's ``<table>`` elements.

    Header columns are matched by fuzzy name (rapidfuzz), not position.
    Continuation rows (empty tier cell) are appended to the previous record
    exactly like the PDF path; a row with a name but no tier and no digits is
    a therapeutic-class heading, not a drug.
    """
    soup = BeautifulSoup(html, "lxml")
    records: List[DrugRecord] = []
    for table in soup.find_all("table"):
        rows = table.find_all("tr")
        if not rows:
            continue
        header_idx, col_map = _detect_header_row(rows)
        if header_idx is None:
            continue
        last_class: Optional[str] = None
        last_record: Optional[DrugRecord] = None
        for tr in rows[header_idx + 1:]:
            cells = tr.find_all(["td", "th"])
            if not cells:
                continue
            cell_text: Dict[str, str] = {}
            for i, c in enumerate(cells):
                name = col_map.get(i)
                if name:
                    cell_text[name] = _join(cell_text.get(name, ""),
                                           c.get_text(" ", strip=True), " ")
            name_txt = cell_text.get("drug_name", "").strip()
            tier_txt = cell_text.get("drug_tier", "").strip()
            req_txt = cell_text.get("requirements", "").strip()
            if not (name_txt or tier_txt or req_txt):
                continue

            if _row_is_new_drug(tier_txt, _TIER_DOMAIN_DEFAULT):
                rec = DrugRecord(
                    formulary_key=formulary_key, source=SOURCE_SYSTEM, doc_id=doc_id,
                    drug_name_raw=name_txt, tier_raw=tier_txt, tier=_tier_value(tier_txt),
                    requirements_raw=req_txt or None, therapeutic_class=last_class,
                    attrs={"wrap_count": 0},
                )
                for k, v in _resolve_flags(req_txt, {}).items():
                    setattr(rec, k, v)
                records.append(rec)
                last_record = rec
                continue

            is_heading = (not tier_txt and name_txt and not req_txt
                         and not any(ch.isdigit() for ch in name_txt))
            if is_heading:
                last_class = name_txt
                last_record = None
                continue

            if last_record is not None:
                if name_txt:
                    last_record.drug_name_raw = _join(last_record.drug_name_raw, name_txt, " ")
                if req_txt:
                    last_record.requirements_raw = _join(last_record.requirements_raw, req_txt, ", ")
                last_record.attrs["wrap_count"] = last_record.attrs.get("wrap_count", 0) + 1
    return records


# ---------------------------------------------------------------------------
# XLSX / CSV
# ---------------------------------------------------------------------------
def _find_header_row_df(df: pd.DataFrame, max_scan: int = 8) -> "tuple[Optional[int], Dict[int, str]]":
    for idx in range(min(max_scan, len(df))):
        row = df.iloc[idx]
        col_map: Dict[int, str] = {}
        for pos, val in enumerate(row.tolist()):
            name = _best_column_match(str(val) if val is not None else "")
            if name:
                col_map[pos] = name
        if "drug_name" in col_map.values() and "drug_tier" in col_map.values():
            return idx, col_map
    return None, {}


def _parse_frame(df: pd.DataFrame, doc_id: str, formulary_key: str) -> List[DrugRecord]:
    df = df.reset_index(drop=True)
    header_idx, col_map = _find_header_row_df(df)
    if header_idx is None:
        return []
    records: List[DrugRecord] = []
    last_class: Optional[str] = None
    last_record: Optional[DrugRecord] = None
    for i in range(header_idx + 1, len(df)):
        row = df.iloc[i]
        cell_text: Dict[str, str] = {}
        for pos, name in col_map.items():
            if pos >= len(row):
                continue
            val = row.iloc[pos]
            text = "" if pd.isna(val) else str(val).strip()
            if text:
                cell_text[name] = _join(cell_text.get(name, ""), text, " ")
        name_txt = cell_text.get("drug_name", "").strip()
        tier_txt = cell_text.get("drug_tier", "").strip()
        req_txt = cell_text.get("requirements", "").strip()
        if not (name_txt or tier_txt or req_txt):
            continue

        if _row_is_new_drug(tier_txt, _TIER_DOMAIN_DEFAULT):
            rec = DrugRecord(
                formulary_key=formulary_key, source=SOURCE_SYSTEM, doc_id=doc_id,
                drug_name_raw=name_txt, tier_raw=tier_txt, tier=_tier_value(tier_txt),
                requirements_raw=req_txt or None, therapeutic_class=last_class,
                attrs={"wrap_count": 0},
            )
            for k, v in _resolve_flags(req_txt, {}).items():
                setattr(rec, k, v)
            records.append(rec)
            last_record = rec
            continue

        is_heading = (not tier_txt and name_txt and not req_txt
                     and not any(ch.isdigit() for ch in name_txt))
        if is_heading:
            last_class = name_txt
            last_record = None
            continue

        if last_record is not None:
            if name_txt:
                last_record.drug_name_raw = _join(last_record.drug_name_raw, name_txt, " ")
            if req_txt:
                last_record.requirements_raw = _join(last_record.requirements_raw, req_txt, ", ")
            last_record.attrs["wrap_count"] = last_record.attrs.get("wrap_count", 0) + 1
    return records


def parse_tabular_formulary(path_or_bytes: Union[str, Path, bytes, bytearray], doc_id: str,
                            formulary_key: str, kind: str = "xlsx") -> List[DrugRecord]:
    """Parse a payer-published XLSX or CSV formulary export.

    Handles multi-sheet workbooks by scanning every sheet independently (a
    sheet without a recognizable drug-name/tier header pair contributes no
    records rather than raising). Header row detection is fuzzy-name based,
    scanning the first few rows of each sheet for the header (some payer
    exports have a title/date banner above the real header row).
    """
    records: List[DrugRecord] = []
    if kind == "csv":
        data = path_or_bytes
        if isinstance(data, (bytes, bytearray)):
            df = pd.read_csv(io.BytesIO(data), header=None, dtype=str, keep_default_na=False)
        else:
            df = pd.read_csv(str(data), header=None, dtype=str, keep_default_na=False)
        records.extend(_parse_frame(df, doc_id, formulary_key))
        return records

    if isinstance(path_or_bytes, (bytes, bytearray)):
        source: Any = io.BytesIO(path_or_bytes)
    else:
        source = str(path_or_bytes)
    sheets = pd.read_excel(source, sheet_name=None, header=None, dtype=str,
                           engine="openpyxl", keep_default_na=False)
    for _sheet_name, df in sheets.items():
        records.extend(_parse_frame(df, doc_id, formulary_key))
    return records
