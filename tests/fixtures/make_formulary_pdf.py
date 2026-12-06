"""Synthetic formulary PDF generator used across the ingest test suite.

Builds a genuinely realistic multi-page 2-block (or 1-block) Medicare
formulary with PyMuPDF, placing every word with ``page.insert_text`` at
explicit coordinates so the exact ground-truth records can be computed
alongside the PDF rather than guessed at afterwards.

:func:`make_formulary_pdf` is the file's one required export (see the
ingest task spec); :func:`make_boundary_continuation_pdf` and
:func:`make_gutter_overflow_pdf` are small, fully deterministic companion
builders for the two trickiest edge cases (a wrapped drug name split across
a page boundary, and a requirements cell that visually overflows into the
gutter) -- both are easier to reason about as focused hand-built fixtures
than as emergent behaviour of the general-purpose paginator below.
"""
from __future__ import annotations

import random
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

import pymupdf

PAGE_W, PAGE_H = 612.0, 792.0
MARGIN = 40.0
BLOCK_GAP = 60.0

FONT_BODY = "helv"
FONT_BOLD = "Helvetica-Bold"
SIZE_BODY = 8.0
SIZE_HEADER = 7.5
SIZE_TITLE = 16.0
SIZE_MASTHEAD = 7.0

#: Column layout as fractions/offsets of one block's own width. A header
#: label is short ("Drug Name") but the column beneath it must be wide
#: enough for long data (a 30-char drug name), so the name column claims
#: most of the block and the header labels are simply left-aligned at each
#: column's start -- exactly mirroring real formulary tables, and exactly
#: what the production `columns_from_header` (next-cell-start boundaries)
#: expects.
NAME_COL_FRAC = 0.60
TIER_COL_WIDTH = 52.0  # must comfortably exceed the "DRUG TIER" label's own width (~41pt)

LINE_H = 11.0
HEADER_Y = 112.0
CONTENT_TOP = 128.0
CONTENT_BOTTOM = 730.0
MASTHEAD_Y = 25.0
FOOTER_Y = 775.0
HEADER_BAND = 40.0
FOOTER_BAND = 45.0

PLAN_NAME = "HealthPartners Journey Pace H4882-009 2026 Comprehensive Formulary"

LEGEND_CODES: List[Tuple[str, str]] = [
    ("PA", "Prior Authorization required"),
    ("QL", "Quantity Limit applies"),
    ("ST", "Step Therapy required"),
    ("B/D", "Part B versus Part D coverage determination required"),
    ("LA", "Limited Access - available only through certain pharmacies"),
    ("NDS", "Not available for standard 90-day supply"),
]

THERAPEUTIC_CLASSES = [
    "ANALGESICS", "ANTIBIOTICS", "ANTIDEPRESSANTS", "ANTIDIABETIC AGENTS",
    "ANTIHYPERTENSIVES", "ANTIHISTAMINES", "CARDIOVASCULAR AGENTS",
    "DERMATOLOGICAL AGENTS", "GASTROINTESTINAL", "RESPIRATORY AGENTS",
    "ANTINEOPLASTIC AGENTS", "IMMUNOSUPPRESSANTS", "OPHTHALMIC AGENTS",
    "METABOLIC AGENTS", "NEUROLOGICAL AGENTS",
]

_SYL_A = ["ab", "am", "an", "ar", "at", "be", "ca", "cel", "dex", "el", "fen",
         "gab", "hy", "lo", "met", "nor", "ox", "pra", "ris", "sim", "tram",
         "val", "vor", "zol", "flu", "lam", "quet"]
_SYL_B = ["an", "az", "ex", "ib", "in", "ol", "on", "or", "os", "ox", "ron",
         "sar", "tan", "vir", "zin", "dine", "pine", "mide", "stat"]
DOSAGE_FORMS = ["TABLET", "CAPSULE", "SOLUTION", "CREAM", "PATCH", "SPRAY"]
STRENGTHS = ["5 MG", "10 MG", "20 MG", "25 MG", "40 MG", "50 MG", "100 MG",
            "0.5 MG", "1 MG", "2.5 MG"]


def _gen_stem(rng: random.Random) -> str:
    return (rng.choice(_SYL_A) + rng.choice(_SYL_B)).upper()


def _gen_requirements(rng: random.Random, codes: List[str]) -> str:
    if not codes or rng.random() < 0.35:
        return ""
    k = rng.choices([1, 2], weights=[0.7, 0.3])[0]
    chosen = rng.sample(codes, k=min(k, len(codes)))
    return ", ".join(chosen)


def _join_name(a: str, b: str) -> str:
    a, b = a or "", b or ""
    return (a + (" " if a and b else "") + b) if (a or b) else ""


def _join_req(a: str, b: str) -> str:
    a, b = a or "", b or ""
    return (a + (", " if a and b else "") + b) if (a or b) else ""


class _DrugPlan:
    """A drug's content plus how it is laid out across one or two lines."""

    def __init__(self, name: str, tier: str, requirements: str,
                therapeutic_class: str, wrap: bool, name_part1: str = "",
                name_part2: str = "", req_part1: str = "", req_part2: str = ""):
        self.name = name
        self.tier = tier
        self.requirements = requirements
        self.therapeutic_class = therapeutic_class
        self.wrap = wrap
        self.name_part1 = name_part1
        self.name_part2 = name_part2
        self.req_part1 = req_part1
        self.req_part2 = req_part2


def _build_drug_plans(rng: random.Random, n_drugs: int, wrapped_rows: bool,
                      class_headings: bool,
                      name_col_width: float = 1e9) -> List[Tuple[Optional[str], List[_DrugPlan]]]:
    """Return an ordered list of (class_heading_or_None, [drugs sorted by name]).

    ``name_col_width`` is the pixel budget the *first* physical line of a
    drug row has for its name text; any full name that would not fit gets
    wrapped (name/dose-form on a continuation line) regardless of
    ``wrapped_rows``, exactly as a real formulary PDF would rather than
    silently overflowing into the tier column.
    """
    codes = [c for c, _ in LEGEND_CODES]
    n_classes = max(1, min(len(THERAPEUTIC_CLASSES),
                          (n_drugs + 24) // 25)) if class_headings else 1
    classes = THERAPEUTIC_CLASSES[:n_classes] if class_headings else [None]

    per_class = [n_drugs // n_classes] * n_classes
    for i in range(n_drugs - sum(per_class)):
        per_class[i % n_classes] += 1

    tiers = ["1", "2", "3", "4", "5"]
    wrap_i = [0]
    margin = 10.0
    out = []
    for ci, cls_name in enumerate(classes):
        drugs = []
        seen_names = set()
        for _ in range(per_class[ci]):
            while True:
                suffix = rng.choices(["", "AZOLE", "MYCIN", "PRIL", "OLOL"],
                                     weights=[55, 12, 12, 12, 9])[0]
                base = f"{_gen_stem(rng)}{suffix}"
                if base not in seen_names:
                    seen_names.add(base)
                    break
            strength = rng.choice(STRENGTHS)
            form = rng.choice(DOSAGE_FORMS)
            tier = rng.choice(tiers)
            req = _gen_requirements(rng, codes)

            full_width = pymupdf.get_text_length(f"{base} {strength} {form}",
                                                 fontname=FONT_BODY, fontsize=SIZE_BODY)
            forced = wrapped_rows and (wrap_i[0] % 11 == 5)
            do_wrap = forced or (full_width > name_col_width - margin)
            wrap_i[0] += 1
            if do_wrap:
                name_part1 = base
                name_part2 = f"{strength} {form}"
                full_name = _join_name(name_part1, name_part2)
                # Every third wrapped row also continues the requirements
                # text onto the wrap line, exercising that join path too.
                if req and wrap_i[0] % 3 == 0:
                    req_part1, req_part2 = "", req
                    req_on_line1 = ""
                else:
                    req_part1, req_part2 = req, ""
                    req_on_line1 = req
                drugs.append(_DrugPlan(full_name, tier, req, cls_name, True,
                                       name_part1, name_part2, req_part1, req_part2))
            else:
                full_name = f"{base} {strength} {form}"
                drugs.append(_DrugPlan(full_name, tier, req, cls_name, False))
        drugs.sort(key=lambda d: d.name)
        out.append((cls_name, drugs))
    return out


class _PdfBuilder:
    """Shared page/block/row bookkeeping for the generic paginator."""

    def __init__(self, blocks_per_page: int):
        self.doc = pymupdf.open()
        self.blocks_per_page = blocks_per_page
        if blocks_per_page >= 2:
            self.blocks = [(MARGIN, MARGIN + (PAGE_W - 2 * MARGIN - BLOCK_GAP) / 2),
                          (MARGIN + (PAGE_W - 2 * MARGIN - BLOCK_GAP) / 2 + BLOCK_GAP, PAGE_W - MARGIN)]
        else:
            self.blocks = [(MARGIN, PAGE_W - MARGIN)]
        # NOTE: pymupdf invalidates a held `Page` object as soon as another
        # page is created on the same `Document` (its `.parent` goes stale).
        # So this builder tracks page *indices*, never Page objects, and
        # re-fetches `self.doc[i]` fresh every time it needs to write.
        self.pages: List[int] = []
        self.page_index: Optional[int] = None
        self._data_started = False  # True once the first data page exists
        self.block_i = 0
        self.y = CONTENT_TOP
        self.data_page_numbers: List[int] = []

    def current_page(self):
        return self.doc[self.page_index]

    # -- page scaffolding -------------------------------------------------
    def _write_masthead(self, page) -> None:
        page.insert_text((MARGIN, MASTHEAD_Y), PLAN_NAME, fontsize=SIZE_MASTHEAD, fontname=FONT_BODY)
        page.insert_text((PAGE_W - 140, MASTHEAD_Y), "2026 Formulary", fontsize=SIZE_MASTHEAD,
                         fontname=FONT_BODY)

    def _write_footer_disclaimer(self, page) -> None:
        page.insert_text((MARGIN, FOOTER_Y),
                         "This formulary may change during the plan year. Confidential.",
                         fontsize=SIZE_MASTHEAD, fontname=FONT_BODY)

    def new_plain_page(self):
        """A page with no data rows (title/legend/index). Deliberately does
        NOT touch ``self.page_index``/``self._data_started`` -- those track
        the *data* cursor only, so a title/legend/index page created after
        data rows have started never gets mistaken for the active data page.
        """
        page = self.doc.new_page(width=PAGE_W, height=PAGE_H)
        self._write_masthead(page)
        self._write_footer_disclaimer(page)
        self.pages.append(page.number)
        return page

    def _col_offsets(self, x0: float, x1: float) -> Tuple[float, float, float]:
        width = x1 - x0
        name_x = x0
        tier_x = x0 + NAME_COL_FRAC * width
        req_x = tier_x + TIER_COL_WIDTH
        return name_x, tier_x, req_x

    def name_col_width(self, block_idx: int = 0) -> float:
        x0, x1 = self.blocks[block_idx]
        return NAME_COL_FRAC * (x1 - x0)

    def _write_block_header(self, page, x0: float, x1: float) -> None:
        name_x, tier_x, req_x = self._col_offsets(x0, x1)
        page.insert_text((name_x, HEADER_Y), "DRUG NAME", fontsize=SIZE_HEADER, fontname=FONT_BOLD)
        page.insert_text((tier_x, HEADER_Y), "DRUG TIER", fontsize=SIZE_HEADER, fontname=FONT_BOLD)
        page.insert_text((req_x, HEADER_Y), "REQUIREMENTS/LIMITS", fontsize=SIZE_HEADER, fontname=FONT_BOLD)

    def new_data_page(self):
        page = self.new_plain_page()
        for (x0, x1) in self.blocks:
            self._write_block_header(page, x0, x1)
        self.data_page_numbers.append(len(self.pages))
        self.page_index = page.number
        self._data_started = True
        self.block_i = 0
        self.y = CONTENT_TOP
        return page

    def _column_x(self, block_idx: int) -> Tuple[float, float, float]:
        x0, x1 = self.blocks[block_idx]
        return self._col_offsets(x0, x1)

    def _advance_row(self) -> None:
        self.y += LINE_H
        if self.y > CONTENT_BOTTOM:
            self.block_i += 1
            self.y = CONTENT_TOP
            if self.block_i >= len(self.blocks):
                self.new_data_page()

    def write_row(self, name: str, tier: str, req: str) -> int:
        """Write one physical row line; returns the 1-based page number used."""
        if not self._data_started:
            self.new_data_page()
        name_x, tier_x, req_x = self._column_x(self.block_i)
        page = self.current_page()
        page_no = len(self.pages)
        if name:
            page.insert_text((name_x, self.y), name, fontsize=SIZE_BODY, fontname=FONT_BODY)
        if tier:
            page.insert_text((tier_x, self.y), tier, fontsize=SIZE_BODY, fontname=FONT_BODY)
        if req:
            page.insert_text((req_x, self.y), req, fontsize=SIZE_BODY, fontname=FONT_BODY)
        self._advance_row()
        return page_no

    def finalize_footers(self) -> None:
        total = len(self.pages)
        for i, page_index in enumerate(self.pages, start=1):
            self.doc[page_index].insert_text((PAGE_W - MARGIN - 60, FOOTER_Y), f"Page {i} of {total}",
                                             fontsize=SIZE_MASTHEAD, fontname=FONT_BODY)


def _write_title_page(builder: "_PdfBuilder") -> None:
    page = builder.new_plain_page()
    page.insert_text((MARGIN, 300), PLAN_NAME, fontsize=SIZE_TITLE, fontname=FONT_BOLD)
    page.insert_text((MARGIN, 330), "Effective January 1, 2026", fontsize=10, fontname=FONT_BODY)
    page.insert_text((MARGIN, 350),
                     "This document lists the drugs covered under this plan's Part D benefit.",
                     fontsize=9, fontname=FONT_BODY)


def _write_legend_page(builder: "_PdfBuilder") -> None:
    page = builder.new_plain_page()
    page.insert_text((MARGIN, 100), "REQUIREMENTS AND LIMITATIONS LEGEND", fontsize=13,
                     fontname=FONT_BOLD)
    y = 130.0
    for code, desc in LEGEND_CODES:
        page.insert_text((MARGIN, y), f"{code} - {desc}", fontsize=9, fontname=FONT_BODY)
        y += 16.0


def _write_index_pages(builder: "_PdfBuilder", names: List[str]) -> None:
    per_col = 55
    per_page = per_col * 2
    for start in range(0, len(names), per_page):
        page = builder.new_plain_page()
        page.insert_text((MARGIN, 100), "ALPHABETICAL INDEX", fontsize=13, fontname=FONT_BOLD)
        chunk = names[start:start + per_page]
        col_x = [MARGIN, MARGIN + (PAGE_W - 2 * MARGIN) / 2 + 10]
        for i, name in enumerate(chunk):
            col = i // per_col
            row = i % per_col
            x = col_x[min(col, 1)]
            y = 128.0 + row * LINE_H
            page.insert_text((x, y), name[:34], fontsize=7.5, fontname=FONT_BODY)
            page.insert_text((x + 220, y), str((start + i) % 397 + 1), fontsize=7.5, fontname=FONT_BODY)


def make_formulary_pdf(path: Union[str, Path], n_drugs: int = 400, blocks_per_page: int = 2,
                       with_index: bool = True, with_legend: bool = True,
                       wrapped_rows: bool = True, class_headings: bool = True,
                       seed: int = 0) -> Dict[str, Any]:
    """Build a synthetic multi-page formulary PDF and return its ground truth.

    Returns ``{"records": [...], "legend": {...}, "index_count": int,
    "n_pages": int}`` where each record is
    ``{"name", "tier", "requirements", "therapeutic_class"}`` -- the exact
    values a correct parse of the PDF must reproduce.
    """
    rng = random.Random(seed)
    builder = _PdfBuilder(blocks_per_page)

    _write_title_page(builder)
    legend = dict(LEGEND_CODES) if with_legend else {}
    if with_legend:
        _write_legend_page(builder)

    plan_groups = _build_drug_plans(rng, n_drugs, wrapped_rows, class_headings,
                                    name_col_width=builder.name_col_width(0))
    all_names = [d.name for _, drugs in plan_groups for d in drugs]
    if with_index:
        _write_index_pages(builder, sorted(all_names))

    ground_truth: List[Dict[str, Any]] = []
    for cls_name, drugs in plan_groups:
        if cls_name is not None:
            # A class heading must stay entirely inside the name column (the
            # production parser treats "text confined to the name column,
            # no digits" as the heading rule); overflowing into the tier or
            # requirements column would misclassify it as a continuation.
            heading_w = pymupdf.get_text_length(cls_name, fontname=FONT_BODY, fontsize=SIZE_BODY)
            assert heading_w < builder.name_col_width(0) - 8, (
                f"class heading {cls_name!r} ({heading_w:.1f}pt) too wide for the "
                f"name column ({builder.name_col_width(0):.1f}pt)")
            builder.write_row(cls_name, "", "")
        for d in drugs:
            if d.wrap:
                builder.write_row(d.name_part1, d.tier, d.req_part1)
                builder.write_row(d.name_part2, "", d.req_part2)
            else:
                builder.write_row(d.name, d.tier, d.requirements)
            ground_truth.append({
                "name": d.name, "tier": d.tier, "requirements": d.requirements,
                "therapeutic_class": cls_name,
            })

    builder.finalize_footers()
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    builder.doc.save(str(path))
    builder.doc.close()

    return {
        "records": ground_truth,
        "legend": legend,
        "index_count": len(all_names) if with_index else None,
        "n_pages": len(builder.pages),
    }


# ---------------------------------------------------------------------------
# Focused edge-case builders
# ---------------------------------------------------------------------------
def make_boundary_continuation_pdf(path: Union[str, Path], seed: int = 0) -> Dict[str, Any]:
    """A tiny single-block fixture where a wrapped drug name is split so its
    second line is the very first row of the second page.

    This deliberately does not go through the generic paginator so the split
    point is exact and independent of any pagination arithmetic.
    """
    rng = random.Random(seed)
    builder = _PdfBuilder(blocks_per_page=1)
    builder.new_data_page()

    ground_truth: List[Dict[str, Any]] = []
    # Fill the first page's single block up to exactly one row before the
    # bottom, so the next write lands as page 1's last row.
    filler_n = int((CONTENT_BOTTOM - CONTENT_TOP) / LINE_H) - 1
    for _ in range(filler_n):
        base = _gen_stem(rng)
        name = f"{base} {rng.choice(STRENGTHS)} {rng.choice(DOSAGE_FORMS)}"
        tier = rng.choice(["1", "2", "3"])
        req = _gen_requirements(rng, [c for c, _ in LEGEND_CODES])
        builder.write_row(name, tier, req)
        ground_truth.append({"name": name, "tier": tier, "requirements": req,
                             "therapeutic_class": None})

    # This drug's first line is the last row that fits on page 1; its second
    # (wrap) line is forced onto page 2 by _advance_row's overflow check.
    name_part1, name_part2 = "BOUNDARYSPAN", "10 MG TABLET"
    tier = "2"
    req = "PA"
    full_name = _join_name(name_part1, name_part2)
    assert abs(builder.y - CONTENT_BOTTOM) < 1e-6 or builder.y <= CONTENT_BOTTOM
    builder.write_row(name_part1, tier, req)   # lands on page 1, last row
    builder.write_row(name_part2, "", "")      # overflows -> page 2, first row
    ground_truth.append({"name": full_name, "tier": tier, "requirements": req,
                         "therapeutic_class": None})

    # A couple more ordinary rows on page 2 to prove parsing continues normally.
    for _ in range(3):
        base = _gen_stem(rng)
        name = f"{base} {rng.choice(STRENGTHS)} {rng.choice(DOSAGE_FORMS)}"
        tier = rng.choice(["1", "2", "3"])
        req = _gen_requirements(rng, [c for c, _ in LEGEND_CODES])
        builder.write_row(name, tier, req)
        ground_truth.append({"name": name, "tier": tier, "requirements": req,
                             "therapeutic_class": None})

    builder.finalize_footers()
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    builder.doc.save(str(path))
    n_pages = len(builder.pages)
    builder.doc.close()
    return {"records": ground_truth, "legend": dict(LEGEND_CODES), "index_count": None,
           "n_pages": n_pages}


def make_gutter_overflow_pdf(path: Union[str, Path], seed: int = 0) -> Dict[str, Any]:
    """A 2-block fixture where one row's requirements text visually overflows
    past its nominal column width into the gutter between blocks.

    This is exactly the case that breaks a naive whitespace/x-projection
    gutter finder (the overflow reduces the empty gap the projection relies
    on); header-anchored block detection must still get it exactly right.
    """
    builder = _PdfBuilder(blocks_per_page=2)
    builder.new_data_page()
    rng = random.Random(seed)
    ground_truth: List[Dict[str, Any]] = []

    def add(name, tier, req, block=0):
        builder.block_i = block
        page = builder.current_page()
        name_x, tier_x, req_x = builder._column_x(builder.block_i)
        page.insert_text((name_x, builder.y), name, fontsize=SIZE_BODY, fontname=FONT_BODY)
        page.insert_text((tier_x, builder.y), tier, fontsize=SIZE_BODY, fontname=FONT_BODY)
        page.insert_text((req_x, builder.y), req, fontsize=SIZE_BODY, fontname=FONT_BODY)
        builder._advance_row()
        ground_truth.append({"name": name, "tier": tier, "requirements": req,
                             "therapeutic_class": None})

    x0_left, x1_left = builder.blocks[0]
    nominal_edge = x1_left  # block 1's nominal right edge (before gutter)

    for i in range(6):
        add(f"NORMDRUG{i}A 10 MG TAB", "2", "PA")

    # This requirement text is long enough to run past `nominal_edge` while
    # still starting inside block 1's requirements column -- it bleeds a few
    # points into the block1/block2 gutter, but stays left of the midpoint
    # (the block boundary the header-anchored detector computes).
    overflow_name = "OVERFLOWDRUG 20 MG CAP"
    overflow_req = "PA, QL, ST REQ"
    add(overflow_name, "4", overflow_req)

    for i in range(6):
        add(f"NORMDRUG{i}B 10 MG TAB", "3", "QL")

    for i in range(8):
        add(f"RIGHTDRUG{i} 10 MG TAB", "1", "", block=1)

    builder.finalize_footers()
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    builder.doc.save(str(path))
    n_pages = len(builder.pages)
    builder.doc.close()
    return {"records": ground_truth, "legend": dict(LEGEND_CODES), "index_count": None,
           "n_pages": n_pages, "nominal_gutter_edge": nominal_edge}
