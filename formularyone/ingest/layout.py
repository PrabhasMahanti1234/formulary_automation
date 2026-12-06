"""Layout template inference: turn one PDF into a reusable parsing recipe.

:func:`infer_template` produces a :class:`~formularyone.models.LayoutTemplate`
purely by heuristic (header-anchored block/column detection, a legend regex
pass, index-page detection) and, only when an LLM is configured, spends
*one* call per layout family refining the heuristic's guesses -- never one
call per page or per document instance, since thousands of documents share a
handful of payer layout families. The heuristic path must work standalone;
the LLM path is validated/refined on top of it and any failure there is
swallowed, falling back to the heuristic result.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from pydantic import BaseModel, Field

from ..models import ColumnSpec, LayoutTemplate
from .parse_list import (
    declares_case_convention, detect_list_columns, list_page_stats, list_lines,
)
from .parse_pdf import (
    cluster_rows, columns_from_header, density_gutter_blocks, extract_words,
    find_header_row, header_anchored_blocks,
)

__all__ = ["infer_template", "parse_legend"]

_HEADER_RE = re.compile(r"drug\s*name", re.I)
_TIER_RE = re.compile(r"tier", re.I)
_INDEX_TITLE_RE = re.compile(r"\bindex\b", re.I)
#: A tier cell holds a small number, optionally with a letter suffix ("3B").
#: Sampling has to reject the *punctuated* fragments a long wrapped drug name
#: leaves in the tier column ("2,", "300mg,"): admitting them produces a tier
#: domain like ``['2,', '3,', '4,', '5']`` that both mis-describes the layout
#: and lets QA's tier-domain check pass on rows it should have rejected.
_TIER_TOKEN_RE = re.compile(r"\d{1,2}[A-Za-z]?")
_LEGEND_LINE_RE = re.compile(
    r"^\s*([A-Za-z]{1,4}(?:[/\-][A-Za-z]{1,4})?)\s*[-=:]\s+(.{3,120}?)\s*$")
_SAMPLE_PAGES = 40


def _open_pdf(path_or_bytes: Union[str, Path, bytes, bytearray]):
    import pymupdf
    if isinstance(path_or_bytes, (bytes, bytearray)):
        return pymupdf.open(stream=bytes(path_or_bytes), filetype="pdf")
    return pymupdf.open(str(path_or_bytes))


def parse_legend(text: str) -> Dict[str, str]:
    """Parse a requirement-code legend from front-matter text.

    Matches lines shaped like ``"PA - Prior Authorization required"`` or
    ``"B/D: Part B versus Part D"``. Returns ``{code: description}``; codes
    are 1-4 letters, optionally with a ``/`` or ``-`` separated second part
    (``B/D``). Lines that don't look like a legend entry are ignored, so this
    is safe to run over an entire page (or the whole front matter) of prose.
    """
    out: Dict[str, str] = {}
    for line in (text or "").splitlines():
        m = _LEGEND_LINE_RE.match(line.strip())
        if not m:
            continue
        code, desc = m.group(1).strip().upper(), m.group(2).strip()
        if desc and len(code) <= 6:
            out[code] = desc
    return out


def _is_index_page(page) -> bool:
    try:
        text = page.get_text("text") or ""
    except Exception:
        return False
    top = "\n".join(text.splitlines()[:4])
    if not _INDEX_TITLE_RE.search(top):
        return False
    # An index page names drugs but has no repeated tier column header.
    return not _TIER_RE.search(text[:400])


def _detect_index_range(doc, n_sample: int) -> Optional[List[int]]:
    pages = [i + 1 for i in range(min(n_sample, doc.page_count)) if _is_index_page(doc[i])]
    if not pages:
        return None
    return [min(pages), max(pages)]


def _is_data_page(doc, page_index: int) -> bool:
    """True when this page carries the repeated column header *as a row*.

    The obvious test -- "the page's text contains a drug-name token and a
    tier token" -- matches front-matter prose ("...you can ask us to waive a
    quantity limit on your drug..." on one line, "tier" three paragraphs
    later) and so routinely picks a page of *prose* as ``first_data_page``.
    Column geometry is then derived from a page with no table on it at all:
    :func:`header_anchored_blocks` finds nothing, the density-gutter fallback
    invents x-ranges from paragraph text, and the tier column ends up
    pointing into the middle of the drug-name column -- which is exactly how
    a document whose every data page is perfectly well-formed extracts zero
    rows. Requiring both tokens on the *same clustered row* is the same test
    the parser itself uses to anchor blocks, so a page this accepts is a page
    the parser can actually parse.
    """
    page = doc[page_index]
    if _is_index_page(page):
        return False
    rows = cluster_rows(extract_words(page), tol=3.0)
    return find_header_row(rows, r"drug\s*name") is not None


def _find_data_page_bounds(doc, n_sample: int):
    first = None
    last = None
    scan_to = doc.page_count if n_sample is None else min(n_sample, doc.page_count)
    for i in range(scan_to):
        if _is_data_page(doc, i):
            if first is None:
                first = i + 1
            last = i + 1
    if first is None:
        # widen the search over the whole document as a last resort
        for i in range(doc.page_count):
            if _is_data_page(doc, i):
                if first is None:
                    first = i + 1
                last = i + 1
    if last is not None:
        # extend last_data_page forward while pages keep looking like data
        # (avoids under-counting when the header-sample window was small)
        j = last
        while j < doc.page_count and _is_data_page(doc, j):
            j += 1
        last = j
    return first, last


#: A page counts as list-format evidence when it carries at least this many
#: lines ending in a requirement-code group AND that many lines are at least
#: this share of the page. Measured separation on real documents is wide:
#: an abridged commercial PDL scores 0.35-0.60 on most of its pages, while
#: table-format formularies (whose codes live in their own column, unbracketed)
#: score below 0.15 on every page.
_LIST_MIN_CODED_LINES = 5
_LIST_MIN_CODED_RATIO = 0.15
_LIST_MIN_PAGES = 2


def _detect_list_pages(doc, n_sample: int) -> List[int]:
    """1-based page numbers that look like list-format drug pages."""
    pages = []
    for i in range(min(n_sample, doc.page_count)):
        st = list_page_stats(doc[i])
        if (st["n_coded"] >= _LIST_MIN_CODED_LINES
                and st["ratio"] >= _LIST_MIN_CODED_RATIO):
            pages.append(i + 1)
    return pages


def _largest_run(pages: List[int]) -> List[int]:
    """Longest run of consecutive page numbers in ``pages``."""
    if not pages:
        return []
    best: List[int] = []
    cur = [pages[0]]
    for a, b in zip(pages, pages[1:]):
        if b == a + 1:
            cur.append(b)
        else:
            if len(cur) > len(best):
                best = cur
            cur = [b]
    return cur if len(cur) > len(best) else best


def _sample_tier_domain(doc, first: int, last: int, columns: List[Dict[str, Any]],
                        n_blocks: int, header_regex: str) -> List[str]:
    found = set()
    scan_last = min(last, first + 5) if first and last else 0
    for pno in range(first or 1, (scan_last or 0) + 1):
        page = doc[pno - 1]
        rows = cluster_rows(extract_words(page), tol=3.0)
        blocks = header_anchored_blocks(rows, page.rect.width, header_regex)
        if not blocks:
            continue
        for block in blocks:
            core_x0 = block.get("core_x0", block["x0"])
            core_x1 = block.get("core_x1", block["x1"])
            core_bw = max(core_x1 - core_x0, 1e-6)
            cols = [{"name": c["name"], "x0": core_x0 + c["x0_rel"] * core_bw,
                    "x1": core_x0 + c["x1_rel"] * core_bw} for c in columns]
            tier_cols = [c for c in cols if c["name"] == "drug_tier"]
            if not tier_cols:
                continue
            tcol = tier_cols[0]
            for row in rows:
                for w in row:
                    c = (w[0] + w[2]) / 2.0
                    if tcol["x0"] <= c < tcol["x1"]:
                        token = w[4].strip().strip(".,;:)(")
                        if _TIER_TOKEN_RE.fullmatch(token):
                            found.add(token)
    return sorted(found) if found else list("12345")


def _infer_list_template(doc, layout_fp: str, list_pages: List[int]) -> LayoutTemplate:
    """Build a ``layout_mode="list"`` template from the detected list pages.

    The data range is the largest *contiguous* run of list pages: this family
    puts a cover page, a "how to use this list" page and several pages of
    legal/back matter around a short drug list, and a stray coded line in the
    back matter must not stretch the range over all of it.
    """
    run = _largest_run(list_pages) or list_pages
    first, last = run[0], run[-1]

    probe = LayoutTemplate(layout_fp=layout_fp, layout_mode="list")
    pages_lines = []
    sizes: Dict[float, int] = {}
    for pno in run[:12]:
        page = doc[pno - 1]
        lines = [ln for ln in list_lines(page)
                 if ln["y0"] >= probe.header_band
                 and ln["y1"] <= page.rect.height - probe.footer_band]
        pages_lines.append(lines)
        for ln in lines:
            if not ln["bold"]:
                key = round(ln["size"], 1)
                sizes[key] = sizes.get(key, 0) + 1
    starts = detect_list_columns(pages_lines)
    font_size = max(sizes, key=lambda k: sizes[k]) if sizes else 10.0

    front = "\n".join((doc[i].get_text("text") or "")
                      for i in range(min(4, doc.page_count)))
    tail = doc[first - 1].get_text("text") or ""
    case_declared = declares_case_convention(front) or declares_case_convention(tail)

    legend: Dict[str, str] = {}
    for i in range(min(6, doc.page_count)):
        found = parse_legend(doc[i].get_text("text") or "")
        if len(found) >= 2:
            legend.update(found)

    return LayoutTemplate(
        layout_fp=layout_fp,
        layout_mode="list",
        n_blocks_per_page=max(1, len(starts)),
        block_detection="list",
        columns=[],
        list_column_starts=starts,
        case_convention_declared=case_declared,
        tier_domain=[],          # this family states no tier at all
        first_data_page=first,
        last_data_page=last,
        index_page_range=None,
        legend=legend,
        font_size_body=font_size,
        row_tol=round(0.4 * font_size, 2) or 3.0,
        inferred_by="heuristic",
        notes="list-format PDL: no tier column; requirement codes in trailing parentheses",
    )


def _build_columns(block_cols: List[Dict[str, Any]], block_x0: float,
                   block_x1: float) -> List[ColumnSpec]:
    bw = max(block_x1 - block_x0, 1e-6)
    specs = []
    for c in block_cols:
        name = c["name"]
        # An unrecognised header label is kept as an ``ignore`` column rather
        # than dropped: its x-range is still a real boundary, and removing it
        # silently widens its neighbour all the way to the block edge, which
        # pulls that neighbour's cell text into the wrong field.
        specs.append(ColumnSpec(
            name=name,
            x0_rel=max(0.0, (c["x0"] - block_x0) / bw),
            x1_rel=min(1.0, (c["x1"] - block_x0) / bw),
        ))
    return specs


class _LLMLayoutHints(BaseModel):
    """Small schema the (optional) LLM refinement call must conform to."""
    n_blocks_per_page: Optional[int] = None
    tier_domain: List[str] = Field(default_factory=list)
    legend: Dict[str, str] = Field(default_factory=dict)
    first_data_page: Optional[int] = None
    last_data_page: Optional[int] = None
    notes: Optional[str] = None


def infer_template(path_or_bytes: Union[str, Path, bytes, bytearray], layout_fp: str,
                   llm: Any = None, store: Any = None) -> LayoutTemplate:
    """Infer (or fetch cached) parsing recipe for a formulary PDF.

    1. ``store.get_template(layout_fp)`` cache hit short-circuits everything.
    2. Heuristic inference: header-anchored column detection on the first
       true data page, tier-domain sampling, a legend regex pass over the
       front matter, and index-page detection -- all without an LLM.
    3. If ``llm`` is available, one refinement call is made and merged in on
       top of the heuristic result; any failure (bad JSON, budget exceeded,
       provider error) is caught and the heuristic result is kept as-is.
    4. If ``store`` is given, the resulting template is cached.
    """
    if store is not None:
        cached = store.get_template(layout_fp)
        if cached is not None:
            return cached

    doc = _open_pdf(path_or_bytes)
    try:
        index_range = _detect_index_range(doc, _SAMPLE_PAGES)
        first_hdr, last_hdr = _find_data_page_bounds(doc, _SAMPLE_PAGES)
        first = first_hdr or 1
        last = last_hdr or doc.page_count

        header_regex = r"drug\s*name"

        if first_hdr is None:
            # No page in the document carries a repeated column header. Before
            # falling back to guessing column geometry off paragraph text,
            # check whether this is the *other* common family: an abridged /
            # commercial PDL with no tier column at all, whose drug entries
            # carry their requirement codes in a trailing parenthesis.
            list_pages = _detect_list_pages(doc, max(_SAMPLE_PAGES, doc.page_count))
            if len(list_pages) >= _LIST_MIN_PAGES:
                template = _infer_list_template(doc, layout_fp, list_pages)
                if store is not None:
                    store.put_template(template)
                return template

        rows = cluster_rows(extract_words(doc[first - 1]), tol=3.0)
        blocks = header_anchored_blocks(rows, doc[first - 1].rect.width, header_regex)
        if not blocks:
            blocks = density_gutter_blocks(extract_words(doc[first - 1]),
                                           doc[first - 1].rect.width, rows)
        n_blocks = len(blocks)
        block_detection = "header_anchor" if n_blocks >= 1 and blocks and "header_words" in blocks[0] \
            else "density_gutter"
        if n_blocks == 1 and block_detection == "header_anchor":
            block_detection = "single"

        rep_block = blocks[0]
        if "header_words" in rep_block:
            # Fractions are anchored to the block's *core* (raw header-cell)
            # span, not its gutter/margin-extended span -- see
            # header_anchored_blocks and _resolve_block_columns for why that
            # distinction is required for the fractions to transfer to a
            # different block's differently-extended geometry.
            core_x0 = rep_block.get("core_x0", rep_block["x0"])
            core_x1 = rep_block.get("core_x1", rep_block["x1"])
            raw_cols = columns_from_header(rep_block["header_words"], core_x1)
        else:
            core_x0, core_x1 = rep_block["x0"], rep_block["x1"]
            raw_cols = []
        columns = _build_columns(raw_cols, core_x0, core_x1)
        if not columns:
            columns = [
                ColumnSpec(name="drug_name", x0_rel=0.0, x1_rel=0.55),
                ColumnSpec(name="drug_tier", x0_rel=0.55, x1_rel=0.70),
                ColumnSpec(name="requirements", x0_rel=0.70, x1_rel=1.0),
            ]

        rel_cols_for_sampling = [{"name": c.name, "x0_rel": c.x0_rel, "x1_rel": c.x1_rel}
                                 for c in columns]
        tier_domain = _sample_tier_domain(doc, first, last, rel_cols_for_sampling,
                                          n_blocks, header_regex)

        legend: Dict[str, str] = {}
        for i in range(min(6, doc.page_count)):
            text = doc[i].get_text("text") or ""
            found = parse_legend(text)
            if len(found) >= 2:
                legend.update(found)

        font_size = 8.0
        try:
            d = doc[first - 1].get_text("dict")
            sizes = [round(sp.get("size", 0.0), 1)
                    for blk in d.get("blocks", []) for ln in blk.get("lines", [])
                    for sp in ln.get("spans", []) if sp.get("text", "").strip()]
            if sizes:
                font_size = max(set(sizes), key=sizes.count)
        except Exception:
            pass

        template = LayoutTemplate(
            layout_fp=layout_fp,
            n_blocks_per_page=max(1, n_blocks),
            block_detection=block_detection,
            header_regex=header_regex,
            columns=columns,
            tier_domain=tier_domain,
            first_data_page=first,
            last_data_page=last,
            index_page_range=index_range,
            legend=legend,
            font_size_body=font_size,
            row_tol=round(0.4 * font_size, 2) or 3.0,
            inferred_by="heuristic",
        )
    finally:
        doc.close()

    if llm is not None and getattr(llm, "available", False):
        try:
            template = _refine_with_llm(template, path_or_bytes, llm)
        except Exception:
            pass

    if store is not None:
        store.put_template(template)
    return template


def _refine_with_llm(template: LayoutTemplate, path_or_bytes: Union[str, Path, bytes, bytearray],
                     llm: Any) -> LayoutTemplate:
    doc = _open_pdf(path_or_bytes)
    try:
        page = doc[(template.first_data_page or 1) - 1]
        sample_text = (page.get_text("text") or "")[:3000]
    finally:
        doc.close()

    system = (
        "You are validating a heuristically inferred layout template for a "
        "Medicare/ACA formulary PDF. Given a sample page of text and the "
        "heuristic's current guesses, correct only fields you are confident "
        "are wrong. Leave a field out (null/empty) if you are not sure.")
    user = (
        f"Heuristic guess: n_blocks_per_page={template.n_blocks_per_page}, "
        f"tier_domain={template.tier_domain}, legend={template.legend}, "
        f"first_data_page={template.first_data_page}, "
        f"last_data_page={template.last_data_page}.\n\n"
        f"Sample page text:\n{sample_text}")
    hints = llm.structured(system, user, _LLMLayoutHints)
    if hints is None:
        return template

    data = template.model_dump()
    if hints.n_blocks_per_page:
        data["n_blocks_per_page"] = hints.n_blocks_per_page
    if hints.tier_domain:
        data["tier_domain"] = hints.tier_domain
    if hints.legend:
        merged = dict(data["legend"])
        merged.update(hints.legend)
        data["legend"] = merged
    if hints.first_data_page:
        data["first_data_page"] = hints.first_data_page
    if hints.last_data_page:
        data["last_data_page"] = hints.last_data_page
    data["inferred_by"] = "llm"
    if hints.notes:
        data["notes"] = hints.notes
    return LayoutTemplate.model_validate(data)
