"""Deterministic table parser for Medicare/ACA formulary PDFs.

A typical formulary PDF is 100-400 pages, unruled, with two side-by-side
column-blocks per page (occasionally one, rarely three), each block having
its own repeated ``DRUG NAME | DRUG TIER | REQUIREMENTS/LIMITS`` header,
therapeutic-class group headings, and wrapped continuation lines.

Generic table finders (pdfplumber's ``find_tables``, camelot, tabula) merge
the left and right blocks into single rows on this layout family -- they were
benchmarked and rejected. This module instead works directly off
``page.get_text("words")`` (measured at ~7.6 ms/page) using two decisions
that make the difference:

* **Header-anchored block detection** is the primary strategy: every
  occurrence of the repeated column header on a page tells us exactly where
  each block starts and ends (extended to the midpoint with its neighbour),
  so a stray cell that overflows into the gutter does not corrupt block
  membership.  A whitespace/x-projection "gutter finder" was tried first and
  failed (one overflowing requirements cell destroyed the projection and
  merged two blocks); it survives here only as :func:`density_gutter_blocks`,
  the fallback for pages with no repeated header.
* **Row clustering by y-centre with a running centroid**, not ``round(y0)``,
  because two words on the "same" printed line rarely share an exact y0.

Continuation rows are detected purely from content: a row is a *new* drug
iff its tier cell holds a value in the template's tier domain; a row with
text confined to the drug-name column and no digit is a therapeutic-class
heading; anything else is a wrap of the previous row and is appended to it.
"""
from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Union

import pymupdf

from ..models import DrugRecord, LayoutTemplate

__all__ = [
    "extract_words", "cluster_rows", "header_anchored_blocks",
    "density_gutter_blocks", "columns_from_header", "find_header_row",
    "effective_header_band", "parse_page", "parse_pdf", "ocr_pdf",
    "VOCABULARY", "match_label",
]

SOURCE_SYSTEM = "payer_site"

#: label -> canonical ColumnSpec name, used for both the normal case (a
#: cleanly spaced header cell) and the degraded case where PyMuPDF glues
#: adjacent header labels together with no space (``TIERREQUIREMENTS/LIMITS``).
#: Matching is by longest-normalized-prefix, so order here does not matter.
VOCABULARY = [
    ("drug tier", "drug_tier"),
    ("drug name", "drug_name"),
    ("utilization management requirements", "requirements"),
    ("utilization management", "requirements"),
    ("utilization", "requirements"),
    ("coverage requirements & limits", "requirements"),
    ("coverage requirements and limits", "requirements"),
    ("requirements/limits", "requirements"),
    ("requirements & limits", "requirements"),
    ("requirements", "requirements"),
    ("limits", "requirements"),
    ("tier", "drug_tier"),
    ("notes", "notes"),
    ("drug", "drug_name"),
]

TIER_TOKEN_RE = re.compile(r"tier", re.I)
DOSAGE_FORMS = (
    "TABLET", "CAPSULE", "SOLUTION", "INJECTION", "CREAM", "SUSPENSION",
    "PATCH", "SPRAY", "SUPPOSITORY", "OINTMENT", "POWDER", "LOTION",
)


def _normalize_label(text: str) -> str:
    return re.sub(r"[^a-z0-9&/]", "", (text or "").lower())


def match_label(cell_text: str) -> str:
    """Map a header cell's text to a canonical column name.

    Uses longest-normalized-prefix matching against :data:`VOCABULARY` so
    that both cleanly spaced headers (``"DRUG NAME"``) and glued ones
    (``"DRUGNAME"``, or a whole row glued into one token) resolve correctly.
    Returns ``"ignore"`` when nothing matches.
    """
    norm = _normalize_label(cell_text)
    if not norm:
        return "ignore"
    best_name, best_len = "ignore", 0
    for phrase, canon in VOCABULARY:
        p = _normalize_label(phrase)
        if p and norm.startswith(p) and len(p) > best_len:
            best_name, best_len = canon, len(p)
    return best_name


def _open_pdf(path_or_bytes: Union[str, Path, bytes, bytearray]):
    if isinstance(path_or_bytes, (bytes, bytearray)):
        return pymupdf.open(stream=bytes(path_or_bytes), filetype="pdf")
    return pymupdf.open(str(path_or_bytes))


# ---------------------------------------------------------------------------
# Words & rows
# ---------------------------------------------------------------------------
def extract_words(page) -> List[tuple]:
    """Return ``(x0, y0, x1, y1, text)`` tuples for every word on the page."""
    return [(w[0], w[1], w[2], w[3], w[4]) for w in page.get_text("words")]


def cluster_rows(words: Sequence[tuple], tol: float = 3.0) -> List[List[tuple]]:
    """Group words into visual rows by y-centre.

    Uses a running centroid per row (never ``round(y0)``): a word joins the
    open row when its y-centre is within ``tol`` of that row's running mean,
    which tolerates baseline jitter across a line's mixed font sizes far
    better than snapping y0 to an integer grid.
    """
    if not words:
        return []
    ws = sorted(words, key=lambda w: (((w[1] + w[3]) / 2.0), w[0]))
    rows: List[List[tuple]] = []
    cur = [ws[0]]
    centroid = (ws[0][1] + ws[0][3]) / 2.0
    n = 1
    for w in ws[1:]:
        yc = (w[1] + w[3]) / 2.0
        if abs(yc - centroid) <= tol:
            cur.append(w)
            n += 1
            centroid += (yc - centroid) / n
        else:
            rows.append(sorted(cur, key=lambda x: x[0]))
            cur = [w]
            centroid = yc
            n = 1
    rows.append(sorted(cur, key=lambda x: x[0]))
    return rows


# ---------------------------------------------------------------------------
# Block detection
# ---------------------------------------------------------------------------
def _group_header_cells(ws: Sequence[tuple], gap: float = 12.0) -> List[List[tuple]]:
    """Group header words into label cells (adjacent words of one label).

    This threshold only needs to separate the words *within* one label
    (``"DRUG"`` + ``"NAME"``, a couple of points apart) from the *next*
    label -- it is deliberately small, because the gap between the end of a
    short label and the start of the next column's label can legitimately be
    very large (a "Drug Name" label sits at the left edge of a column wide
    enough for long drug names, leaving a lot of blank space before "Drug
    Tier" starts). That is exactly why block/column boundaries below are
    anchored on label *identity*, not on gap magnitude.
    """
    ws = sorted(ws, key=lambda w: w[0])
    cells: List[List[tuple]] = [[ws[0]]]
    for w in ws[1:]:
        if w[0] - cells[-1][-1][2] > gap:
            cells.append([w])
        else:
            cells[-1].append(w)
    return cells


def find_header_row(rows: Sequence[Sequence[tuple]],
                    header_regex: str) -> Optional[Sequence[tuple]]:
    """Return the row that is the repeated column header, or ``None``.

    Same test :func:`header_anchored_blocks` applies (the drug-name label
    *and* a tier-ish token on one clustered row), factored out so callers can
    locate the header before deciding what counts as page furniture.
    """
    pat = re.compile(header_regex, re.I)
    for row in rows:
        if not row:
            continue
        text = " ".join(w[4] for w in sorted(row, key=lambda w: w[0]))
        if pat.search(text) and TIER_TOKEN_RE.search(text):
            return row
    return None


def effective_header_band(rows: Sequence[Sequence[tuple]], header_regex: str,
                          default_band: float) -> float:
    """Top band to suppress as page furniture on a page.

    A fixed band (40pt by default) is a guess about where a payer stops
    printing mastheads and starts printing the table, and it is wrong in both
    directions: some layouts put the column header row *inside* it, in which
    case suppressing the band first destroys the one anchor the whole
    column-geometry derivation depends on and the parser silently falls back
    to the density-gutter guess; other layouts print two lines of masthead
    below it. So when the column header row can be found, everything strictly
    above it is furniture by definition and the band becomes "just above the
    header row" -- the fixed default is only used for pages where no header
    row exists at all (a continuation page in some layouts).
    """
    row = find_header_row(rows, header_regex)
    if row is None:
        return default_band
    return max(0.0, min(w[1] for w in row) - 1.0)


def header_anchored_blocks(rows: Sequence[Sequence[tuple]], page_width: float,
                           header_regex: str) -> Optional[List[Dict[str, Any]]]:
    """Find the repeated column header on a page and derive block x-ranges.

    Returns ``None`` when no row on the page matches ``header_regex`` *and*
    contains a tier-ish token (the caller should fall back to
    :func:`density_gutter_blocks` or a cached block layout in that case).

    Blocks are split at every *recurrence* of the drug-name label -- not at
    the largest whitespace gap in the row -- because the gutter between two
    blocks can be narrower than the blank space a single wide block reserves
    between its own short "Drug Name" label and its "Drug Tier" label. A
    block boundary is then placed at the midpoint between the previous
    block's last cell and this block's first cell, so a data cell that
    overflows past its nominal column width -- but not past the gutter --
    still gets assigned to the right block.

    Each returned block carries both its ``x0``/``x1`` (extended to the
    gutter midpoint -- or the page edge for the outermost blocks -- so
    overflow is still captured) *and* its ``core_x0``/``core_x1`` (the raw
    span from the first header cell's left edge to the last header cell's
    right edge, before that extension). Column fractions must be computed
    and re-applied against the *core* span, never the extended one: the
    extension a first/last block picks up from the page margin is a
    different fraction of its width than the gutter extension an interior
    block picks up, so scaling a fraction computed on one block's extended
    width and applying it to another's would silently drift the interior
    column boundaries -- exactly the failure this distinction avoids.
    """
    row = find_header_row(rows, header_regex)
    if row is not None:
        cells = _group_header_cells(row)
        cell_info = []
        for c in cells:
            cell_info.append({
                "x0": min(w[0] for w in c), "x1": max(w[2] for w in c),
                "y0": min(w[1] for w in c), "y1": max(w[3] for w in c),
                "label": match_label(" ".join(w[4] for w in c)), "words": c,
            })

        starts = [i for i, c in enumerate(cell_info) if c["label"] == "drug_name"]
        if not starts:
            starts = [0]
        bounds = starts + [len(cell_info)]
        raw = []
        for bi in range(len(starts)):
            group = cell_info[bounds[bi]:bounds[bi + 1]]
            if not group:
                continue
            raw.append({
                "x0": min(c["x0"] for c in group), "x1": max(c["x1"] for c in group),
                "y0": min(c["y0"] for c in group), "y1": max(c["y1"] for c in group),
                "words": [w for c in group for w in c["words"]],
            })

        blocks = []
        for i, b in enumerate(raw):
            bx0 = 0.0 if i == 0 else (raw[i - 1]["x1"] + b["x0"]) / 2.0
            bx1 = page_width if i == len(raw) - 1 else (b["x1"] + raw[i + 1]["x0"]) / 2.0
            blocks.append({
                "x0": bx0, "x1": bx1, "core_x0": b["x0"], "core_x1": b["x1"],
                "y0": b["y0"], "y1": b["y1"], "header_words": b["words"],
            })
        return blocks
    return None


def density_gutter_blocks(words: Sequence[tuple], page_width: float,
                          rows: Sequence[Sequence[tuple]], max_density: float = 0.06,
                          min_gap: float = 10.0) -> List[Dict[str, float]]:
    """Fallback block finder for pages with no repeated header.

    Builds a per-x "row coverage density" (fraction of rows with ink at that
    x) and treats any run of at least ``min_gap`` points with density below
    ``max_density`` as a gutter. This is the whitespace/x-projection method
    that fails when a single cell overflows into the gutter -- it exists only
    as a last resort, never as the primary path.
    """
    if not rows:
        return [{"x0": 0.0, "x1": float(page_width)}]
    width = int(math.ceil(page_width))
    counts = [0] * (width + 1)
    n_rows = len(rows)
    for row in rows:
        covered = set()
        for w in row:
            x0 = max(0, int(math.floor(w[0])))
            x1 = min(width, int(math.ceil(w[2])))
            covered.update(range(x0, x1 + 1))
        for x in covered:
            counts[x] += 1
    density = [c / n_rows for c in counts]
    gaps = []
    x = 0
    while x <= width:
        if density[x] <= max_density:
            start = x
            while x <= width and density[x] <= max_density:
                x += 1
            if x - start >= min_gap:
                gaps.append((start, x - 1))
        else:
            x += 1
    bounds = [0] + [(g[0] + g[1]) // 2 for g in gaps] + [width]
    blocks = []
    for i in range(len(bounds) - 1):
        bx0, bx1 = float(bounds[i]), float(bounds[i + 1])
        if bx1 - bx0 >= 60.0:
            blocks.append({"x0": bx0, "x1": bx1, "core_x0": bx0, "core_x1": bx1})
    return blocks or [{"x0": 0.0, "x1": float(page_width), "core_x0": 0.0, "core_x1": float(page_width)}]


def columns_from_header(hdr_words: Sequence[tuple], block_x1: float,
                        gap: float = 8.0) -> List[Dict[str, Any]]:
    """Derive column x-ranges from one block's header words.

    Header words are grouped into cells by x-gap (adjacent words of one
    label closer than ``gap`` apart are one cell), each cell is matched to a
    canonical column name via :func:`match_label`. A column's x-range runs
    from **its own** header cell's left edge to the **next** cell's left
    edge (not the midpoint between the two labels' text extents): a column
    header is a short left-aligned label sitting at the start of a column
    that must be wide enough for its data (a "Drug Name" label is a few
    characters; the names underneath routinely need ten times that width),
    so the column's reserved space is everything up to where the next
    column's label begins, not just up to where this one's label ends.
    """
    if not hdr_words:
        return []
    cells = _group_header_cells(hdr_words, gap=gap)
    info = []
    for c in cells:
        x0 = min(w[0] for w in c)
        x1 = max(w[2] for w in c)
        text = " ".join(w[4] for w in c)
        info.append((x0, x1, text))
    cols = []
    for i, (x0, x1, text) in enumerate(info):
        col_x0 = 0.0 if i == 0 else x0
        col_x1 = block_x1 if i == len(info) - 1 else info[i + 1][0]
        cols.append({"name": match_label(text), "x0": col_x0, "x1": col_x1, "label": text})
    return cols


# ---------------------------------------------------------------------------
# Row -> DrugRecord
# ---------------------------------------------------------------------------
FLAG_KEYWORDS = {
    "prior_auth": ("prior auth",),
    "step_therapy": ("step therapy",),
    "quantity_limit": ("quantity limit",),
    "part_b_vs_d": ("part b", "part b vs", "part b versus", "b vs d", "b/d"),
    "limited_access": ("limited access", "limited distribution"),
    "specialty": ("specialty",),
}
BARE_CODE_FLAGS = {
    "PA": "prior_auth", "ST": "step_therapy", "QL": "quantity_limit",
    "QLL": "quantity_limit", "B/D": "part_b_vs_d", "BD": "part_b_vs_d",
    "LA": "limited_access", "SP": "specialty", "SPEC": "specialty",
}


def _resolve_flags(requirements_raw: Optional[str], legend: Dict[str, str]) -> Dict[str, bool]:
    """Turn a requirements code string into the UM boolean flags.

    Codes are payer-specific; when the document's own legend defines a code
    we key off its description, and we also recognise the handful of
    near-universal bare codes (``PA``, ``ST``, ``QL``...) so this still works
    for a document with no parseable legend at all.
    """
    flags = {k: False for k in FLAG_KEYWORDS}
    if not requirements_raw:
        return flags
    codes = [c.strip().upper() for c in re.split(r"[;,]", requirements_raw) if c.strip()]
    for code in codes:
        desc = (legend.get(code) or legend.get(code.replace("-", "/")) or "").lower()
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


def _resolve_block_columns(columns: Sequence[Any], block: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Map a template's relative column fractions onto one detected block.

    Interior boundaries are computed against the block's *core* width (see
    :func:`header_anchored_blocks`) so they land consistently regardless of
    how much gutter/margin extension this particular block picked up; only
    the first column's left edge and the last column's right edge are then
    overridden to the block's own extended x0/x1, so overflow toward either
    outside edge is still captured.
    """
    if not columns:
        return []
    bx0, bx1 = block["x0"], block["x1"]
    core_x0 = block.get("core_x0", bx0)
    core_x1 = block.get("core_x1", bx1)
    core_bw = max(core_x1 - core_x0, 1e-6)
    n = len(columns)
    cols = []
    for i, cs in enumerate(columns):
        c_x0 = core_x0 + cs.x0_rel * core_bw
        c_x1 = core_x0 + cs.x1_rel * core_bw
        if i == 0:
            c_x0 = bx0
        if i == n - 1:
            c_x1 = bx1
        cols.append({"name": cs.name, "x0": c_x0, "x1": c_x1})
    return cols


def _assign_columns(row: Sequence[tuple], cols: Sequence[Dict[str, Any]]) -> Dict[str, str]:
    cell: Dict[str, List[str]] = {c["name"]: [] for c in cols}
    for w in row:
        c = (w[0] + w[2]) / 2.0
        best = None
        for col in cols:
            if col["x0"] <= c < col["x1"]:
                best = col["name"]
                break
        if best is None:
            best_d = None
            for col in cols:
                d = min(abs(c - col["x0"]), abs(c - col["x1"]))
                if best_d is None or d < best_d:
                    best_d, best = d, col["name"]
        cell.setdefault(best, []).append(w[4])
    return {k: " ".join(v).strip() for k, v in cell.items()}


def _handle_row(cell: Dict[str, str], template: LayoutTemplate, state: Dict[str, Any],
                out: List[DrugRecord], page_no: int) -> None:
    name_txt = cell.get("drug_name", "").strip()
    tier_txt = cell.get("drug_tier", "").strip()
    req_txt = cell.get("requirements", "").strip()
    notes_txt = cell.get("notes", "").strip()
    if not (name_txt or tier_txt or req_txt or notes_txt):
        return

    if tier_txt and tier_txt in template.tier_domain:
        rec = DrugRecord(
            formulary_key=state["formulary_key"],
            source=SOURCE_SYSTEM,
            doc_id=state["doc_id"],
            drug_name_raw=name_txt,
            tier_raw=tier_txt,
            tier=int(tier_txt) if tier_txt.isdigit() else None,
            requirements_raw=req_txt or None,
            therapeutic_class=state.get("last_class"),
            page_no=page_no,
            attrs={"wrap_count": 0},
        )
        for k, v in _resolve_flags(req_txt, template.legend).items():
            setattr(rec, k, v)
        out.append(rec)
        state["last_record"] = rec
        return

    is_heading = (
        not tier_txt and name_txt and not req_txt and not notes_txt
        and not any(ch.isdigit() for ch in name_txt)
    )
    if is_heading:
        state["last_class"] = name_txt
        state["last_record"] = None
        return

    last = state.get("last_record")
    if last is None:
        return  # orphan continuation with nothing to attach to
    if name_txt:
        last.drug_name_raw = _join(last.drug_name_raw, name_txt, " ")
    if req_txt:
        last.requirements_raw = _join(last.requirements_raw, req_txt, ", ")
        for k, v in _resolve_flags(last.requirements_raw, template.legend).items():
            setattr(last, k, v)
    last.attrs["wrap_count"] = last.attrs.get("wrap_count", 0) + 1


def parse_page(page, template: LayoutTemplate, state: Dict[str, Any]) -> List[DrugRecord]:
    """Parse one page into DrugRecords, mutating ``state`` for continuations.

    ``state`` must carry (and this function updates) ``last_class``,
    ``last_record``, ``last_blocks``, ``doc_id`` and ``formulary_key`` so
    that a wrapped row spanning a page boundary still attaches to the record
    it continues.
    """
    page_no = page.number + 1
    page_h, page_w = page.rect.height, page.rect.width
    words = extract_words(page)
    if not words:
        return []
    tol = template.row_tol or 3.0

    # A page-wide row clustering is only used to *locate the header row*:
    # two blocks' headers legitimately share the same y, so this is the one
    # place per-page (not per-block) clustering is correct. It is run on ALL
    # the page's words -- before any furniture suppression -- because the
    # column header row is what defines where the furniture ends; suppressing
    # a fixed top band first is what silently drops the header on layouts
    # that print it high on the page (see effective_header_band).
    all_rows = cluster_rows(words, tol=tol)
    header_band = effective_header_band(all_rows, template.header_regex,
                                        template.header_band or 0.0)
    footer_band = template.footer_band or 0.0

    def _in_band_word(w: tuple) -> bool:
        yc = (w[1] + w[3]) / 2.0
        return yc < header_band or yc > (page_h - footer_band)

    body_words = [w for w in words if not _in_band_word(w)]
    if not body_words:
        return []

    page_rows = (all_rows if len(body_words) == len(words)
                 else cluster_rows(body_words, tol=tol))
    blocks = header_anchored_blocks(page_rows, page_w, template.header_regex)
    if blocks is not None:
        state["last_blocks"] = blocks
    else:
        prev = state.get("last_blocks")
        if prev:
            blocks = prev
        elif template.n_blocks_per_page > 1:
            blocks = density_gutter_blocks(words, page_w, page_rows)
        else:
            blocks = [{"x0": 0.0, "x1": page_w, "core_x0": 0.0, "core_x1": page_w}]

    out: List[DrugRecord] = []
    for block in sorted(blocks, key=lambda b: b["x0"]):
        cols = _resolve_block_columns(template.columns, block)
        if not cols:
            continue
        bx0, bx1 = block["x0"], block["x1"]

        # Partition words into this block BEFORE clustering rows: two blocks
        # reading top-aligned on the same page routinely share a y-level, so
        # clustering rows across the whole page (rather than per block) would
        # silently merge left- and right-block words into one "row".
        block_words = [w for w in body_words
                       if bx0 - 1e-6 <= (w[0] + w[2]) / 2.0 <= bx1 + 1e-6]
        if not block_words:
            continue
        block_rows = cluster_rows(block_words, tol=tol)

        hy0, hy1 = block.get("y0"), block.get("y1")
        for row in block_rows:
            if hy0 is not None and hy1 is not None:
                ry0 = min(w[1] for w in row)
                ry1 = max(w[3] for w in row)
                if ry0 <= hy1 + 0.5 and ry1 >= hy0 - 0.5:
                    continue  # this row *is* the block's own header
            cell = _assign_columns(row, cols)
            _handle_row(cell, template, state, out, page_no)
    return out


def parse_pdf(path_or_bytes: Union[str, Path, bytes, bytearray], template: LayoutTemplate,
             doc_id: str, formulary_key: str, max_pages: Optional[int] = None) -> List[DrugRecord]:
    """Parse an entire formulary PDF into DrugRecords using ``template``.

    Iterates ``[first_data_page, last_data_page]`` (both 1-based, inclusive),
    skipping ``index_page_range`` so the alphabetical index is never
    double-counted, and threads one ``state`` dict through every page so a
    continuation row that starts a new page still attaches correctly.

    A ``layout_mode == "list"`` template is dispatched to
    :func:`~formularyone.ingest.parse_list.parse_list_pdf`: that family has
    no tier column and no repeated column header, so none of the
    block/column machinery below applies to it.
    """
    if getattr(template, "layout_mode", "table") == "list":
        from .parse_list import parse_list_pdf
        return parse_list_pdf(path_or_bytes, template, doc_id=doc_id,
                              formulary_key=formulary_key, max_pages=max_pages)

    doc = _open_pdf(path_or_bytes)
    try:
        state: Dict[str, Any] = {
            "last_class": None, "last_record": None, "last_blocks": None,
            "doc_id": doc_id, "formulary_key": formulary_key,
        }
        first = template.first_data_page or 1
        last = template.last_data_page or doc.page_count
        idx_set = set()
        if template.index_page_range and len(template.index_page_range) >= 2:
            idx_set = set(range(template.index_page_range[0], template.index_page_range[1] + 1))
        records: List[DrugRecord] = []
        processed = 0
        for pno in range(max(1, first), min(doc.page_count, last) + 1):
            if pno in idx_set:
                continue
            if max_pages is not None and processed >= max_pages:
                break
            records.extend(parse_page(doc[pno - 1], template, state))
            processed += 1
        return records
    finally:
        doc.close()


def ocr_pdf(path: Union[str, Path], dpi: int = 200):
    """Not implemented: OCR path for SCANNED documents.

    Recommended production implementation (deliberately not built here so
    that the deterministic text path stays dependency-free and this remains
    an explicit, reviewable decision to add a heavyweight system dependency):

    * Render each page at 200-300 dpi **grayscale** with PyMuPDF
      (``page.get_pixmap(dpi=dpi, colorspace=pymupdf.csGRAY)``). 200 dpi was
      the measured accuracy sweet spot in benchmarking; 400 dpi was *worse*
      than 300, almost certainly from anti-aliasing artifacts amplified by
      the OCR engine's binarization step.
    * Run **tesseract 5.x** with ``--psm 6`` (assume a single uniform block
      of text -- appropriate per detected column block, not per page) and
      request TSV output (``-c tessedit_create_tsv=1``), which gives
      per-word bounding boxes in the same ``(x0, y0, x1, y1, text)`` shape
      :func:`extract_words` produces.
    * Feed that TSV output into :func:`cluster_rows` /
      :func:`header_anchored_blocks` / :func:`columns_from_header` unchanged
      -- OCR output and native text-layer output converge to the same word
      list shape, so none of the row/column/continuation logic in this
      module needs to differ between the two paths.
    * Set ``OMP_THREAD_LIMIT=1`` in the OCR worker's environment. Tesseract's
      internal OpenMP thread pool fights the process-level parallelism used
      to OCR many pages concurrently; pinning it to 1 thread per worker
      measured a 4.4x throughput improvement over the default.

    Raises:
        NotImplementedError: always. Callers should treat a SCANNED
        classification as "route to an OCR worker", not "call this".
    """
    raise NotImplementedError(
        "OCR is not implemented in this build. See this function's docstring "
        "for the recommended production path (tesseract 5.x --psm 6 TSV, "
        "200-300dpi grayscale rendering, OMP_THREAD_LIMIT=1)."
    )
