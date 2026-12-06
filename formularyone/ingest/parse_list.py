"""Parser for "list format" formularies -- abridged/commercial PDLs.

A large family of commercial and abridged drug lists is not a table at all
and has **no tier column**::

    Cholesterol Medications
    atorvastatin (QL)
    fenofibrate tablet (ST)
    REPATHA PUSHTRONEX, SURECLICK,
        SYRINGE (PA)

The rules of the format, and how each is recovered here:

* **Therapeutic-class headings** sit on their own line and are set in a
  heavier/larger face than the entries; a heading may wrap over two lines,
  and a class continued onto the next page/column repeats its name with a
  ``(Cont.)`` marker (sometimes on a line of its own). See
  :func:`_is_heading_line` and :func:`_CONT_ONLY_RE`.
* **One drug per entry**, wrapping onto indented continuation lines. The
  indent -- not punctuation, not the code suffix -- is the only reliable
  signal, because an entry's own text can legitimately end mid-phrase.
* **Requirement codes** appear in parentheses (``(PA)``, ``(PA, QL)``,
  ``(ST)``, ``(EUA)``). :data:`CODE_GROUP_RE` is deliberately strict --
  every token must be 1-5 uppercase alphanumerics -- so that a parenthetical
  that is *part of the drug name* (``(by MYLAN SPECIALTY, TEVA USA)``,
  ``(G6-LIBRE 2 PLUS)``, ``(GEN 5)``, ``(Cont.)``) is never mistaken for a
  code group.
* **Tier is conveyed by CASE convention** ("generic medications are listed
  in all lowercase letters and brand-name medications are listed in all
  CAPITAL letters"). That is a brand/generic distinction, *not* a tier
  number, so ``tier_raw`` stays ``None`` and the observed case is recorded
  in ``attrs["case_convention"]`` only when the document actually states the
  rule (:func:`declares_case_convention`).

Pages are usually 2-3 text columns. Column membership is resolved against a
document-wide x-grid (:func:`detect_list_columns`) rather than per page:
side boxes, callouts and running furniture do not sit on that grid, so
requiring a line to start on it is what keeps marketing prose out of the
drug records.
"""
from __future__ import annotations

import re
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Union

import pymupdf

from ..models import DrugRecord, LayoutTemplate

__all__ = [
    "CODE_GROUP_RE", "list_lines", "detect_list_columns", "list_page_stats",
    "declares_case_convention", "split_codes", "flush_pending", "parse_list_page",
    "parse_list_pdf",
]

SOURCE_SYSTEM = "payer_site"

#: A parenthesised requirement-code group. Every token must be 1-5 uppercase
#: alphanumerics (``PA``, ``QL``, ``ST``, ``EUA``, ``B``/``BD``...), so
#: name-bearing parentheticals never match -- see the module docstring.
CODE_GROUP_RE = re.compile(r"\(\s*([A-Z][A-Z0-9]{0,4}(?:\s*,\s*[A-Z][A-Z0-9]{0,4})*)\s*\)")

#: A line that is nothing but a "continued" marker belongs to the heading
#: above it, not to the entries below it.
_CONT_ONLY_RE = re.compile(r"^\(?\s*cont(?:inued|\.|d)?\.?\s*\)?$", re.I)
_CONT_SUFFIX_RE = re.compile(r"\s*\(\s*cont(?:inued|\.|d)?\.?\s*\)\s*$", re.I)
_BOLD_FONT_RE = re.compile(r"bold|black|heavy|semib|demi", re.I)
_BOLD_FLAG = 1 << 4

#: How far right of its column's left edge a line may start and still count
#: as a *new* entry rather than a wrapped continuation. Real indents in this
#: family are ~8pt; anything much larger is off-grid furniture.
INDENT_TOL = 4.0
MAX_INDENT = 20.0
#: Two column starts closer than this are the same column (an entry's left
#: edge vs. its continuation indent).
COLUMN_MERGE_TOL = 14.0

_LOWER_RE = re.compile(r"lower\s*-?\s*case")
_UPPER_RE = re.compile(r"capital\s+letters|upper\s*-?\s*case|uppercase")


def _open_pdf(path_or_bytes: Union[str, Path, bytes, bytearray]):
    if isinstance(path_or_bytes, (bytes, bytearray)):
        return pymupdf.open(stream=bytes(path_or_bytes), filetype="pdf")
    return pymupdf.open(str(path_or_bytes))


# ---------------------------------------------------------------------------
# Line extraction
# ---------------------------------------------------------------------------
def list_lines(page) -> List[Dict[str, Any]]:
    """Return one dict per rendered text line, in reading order per block.

    Unlike the table parser -- which rebuilds rows from loose words because
    two side-by-side blocks share y-coordinates -- the list format has no
    cross-column row structure to reconstruct, so PyMuPDF's own line
    grouping is exactly the right granularity and additionally carries the
    span font/size/flags needed to tell a class heading from an entry.
    """
    out: List[Dict[str, Any]] = []
    try:
        data = page.get_text("dict")
    except Exception:
        return out
    for blk in data.get("blocks", []):
        if blk.get("type", 0) != 0:
            continue
        for ln in blk.get("lines", []):
            spans = [s for s in ln.get("spans", []) if (s.get("text") or "").strip()]
            if not spans:
                continue
            text = "".join(s.get("text", "") for s in spans)
            text = text.replace("\t", " ").strip()
            if not text:
                continue
            out.append({
                "text": text,
                "x0": min(s["bbox"][0] for s in spans),
                "x1": max(s["bbox"][2] for s in spans),
                "y0": min(s["bbox"][1] for s in spans),
                "y1": max(s["bbox"][3] for s in spans),
                "bold": any((s.get("flags", 0) & _BOLD_FLAG)
                            or _BOLD_FONT_RE.search(s.get("font", "") or "")
                            for s in spans),
                "size": max(float(s.get("size", 0.0)) for s in spans),
            })
    return out


def _body_lines(page, template: LayoutTemplate) -> List[Dict[str, Any]]:
    """Drop running headers/footers.

    A line is furniture when *any part of it* lies inside the header or
    footer band -- not when its centre does. A running title typeset in a
    larger face than the body straddles a band boundary by a few points, and
    testing only its centre lets it through as a spurious class heading.
    """
    page_h = page.rect.height
    top = template.header_band or 0.0
    bottom = page_h - (template.footer_band or 0.0)
    return [ln for ln in list_lines(page) if ln["y0"] >= top and ln["y1"] <= bottom]


# ---------------------------------------------------------------------------
# Column grid
# ---------------------------------------------------------------------------
def detect_list_columns(pages_lines: Sequence[Sequence[Dict[str, Any]]],
                        min_share: float = 0.05) -> List[float]:
    """Derive the document-wide x-grid of text columns from line left edges.

    Left edges cluster hard in this format: every entry in a column starts
    at the same x and its wraps at that x plus a small indent. Rounded x0
    values are therefore clustered with :data:`COLUMN_MERGE_TOL` (which
    absorbs the indent) and each cluster is represented by its *modal* edge,
    so the base edge -- not a rare 1pt-left outlier -- defines the column.
    Clusters holding less than ``min_share`` of all lines are dropped: those
    are side boxes and callouts, and excluding them is what keeps their
    prose out of the drug records.
    """
    counts: Counter = Counter()
    total = 0
    for lines in pages_lines:
        for ln in lines:
            counts[round(ln["x0"], 1)] += 1
            total += 1
    if not counts:
        return []
    clusters: List[List[float]] = []
    for x in sorted(counts):
        if clusters and x - clusters[-1][-1] <= COLUMN_MERGE_TOL:
            clusters[-1].append(x)
        else:
            clusters.append([x])
    starts: List[float] = []
    for cl in clusters:
        share = sum(counts[x] for x in cl) / total
        if share < min_share:
            continue
        starts.append(max(cl, key=lambda x: (counts[x], -x)))
    return sorted(starts)


def _assign_column(x0: float, starts: Sequence[float]) -> Optional[int]:
    """Index of the grid column ``x0`` starts in, or ``None`` when off-grid."""
    idx = None
    for i, s in enumerate(starts):
        if x0 >= s - INDENT_TOL:
            idx = i
        else:
            break
    if idx is None:
        return None
    if x0 - starts[idx] > MAX_INDENT:
        return None
    return idx


# ---------------------------------------------------------------------------
# Detection helpers (used by layout.infer_template)
# ---------------------------------------------------------------------------
def list_page_stats(page) -> Dict[str, Any]:
    """Per-page evidence for the list-format detector."""
    lines = list_lines(page)
    coded = sum(1 for ln in lines if CODE_GROUP_RE.search(ln["text"]))
    return {"n_lines": len(lines), "n_coded": coded,
            "ratio": (coded / len(lines)) if lines else 0.0}


def declares_case_convention(text: str) -> bool:
    """True when the document states the lowercase-generic / CAPS-brand rule."""
    low = (text or "").lower()
    if "generic" not in low:
        return False
    return bool(_LOWER_RE.search(low) and _UPPER_RE.search(low))


# ---------------------------------------------------------------------------
# Entry text -> record fields
# ---------------------------------------------------------------------------
def split_codes(text: str) -> tuple:
    """Split an entry's text into ``(name, requirements_raw_or_None)``.

    Code groups are removed wherever they appear, not just at the end: an
    entry can carry a code group in the middle when the *name* itself ends
    with a parenthetical (``epinephrine auto-injector (QL) (by MYLAN
    SPECIALTY, TEVA USA)``), and the strictness of :data:`CODE_GROUP_RE` is
    what makes removing them anywhere safe.
    """
    codes: List[str] = []

    def _take(m):
        for tok in m.group(1).split(","):
            tok = tok.strip()
            if tok and tok not in codes:
                codes.append(tok)
        return " "

    name = CODE_GROUP_RE.sub(_take, text)
    name = re.sub(r"\s{2,}", " ", name).strip(" ,;")
    return name, (", ".join(codes) if codes else None)


def _case_convention(name: str) -> Optional[str]:
    letters = [c for c in name if c.isalpha()]
    if not letters:
        return None
    if any(c.islower() for c in letters):
        return "generic"
    return "brand"


def _is_heading_line(ln: Dict[str, Any], body_size: float) -> bool:
    if ln["bold"]:
        return True
    return body_size > 0 and ln["size"] >= body_size + 1.0


def _join_wrap(existing: str, addition: str) -> str:
    """Join a wrapped entry line onto the one it continues.

    A hyphen at the break is part of the token
    (``brompheniramine-`` + ``pseudoephedrine-dm``), a slash likewise
    (``Blood Pressure/`` + ``Heart Medications``); anything else took a
    space at the line break.
    """
    if not existing:
        return addition
    if not addition:
        return existing
    if existing.endswith(("-", "/")):
        return existing + addition
    return existing + " " + addition


# ---------------------------------------------------------------------------
# Page parsing
# ---------------------------------------------------------------------------
def flush_pending(state: Dict[str, Any], template: LayoutTemplate,
                  default_page_no: int) -> Optional[DrugRecord]:
    """Turn the open entry in ``state`` into a :class:`DrugRecord`.

    Returns ``None`` when there is nothing pending, or when the entry has no
    name left once its code group is removed (a stray ``(PA, QL)`` fragment
    with nothing to attach to).
    """
    pending = state.get("pending")
    state["pending"] = None
    if not pending:
        return None
    name, codes = split_codes(pending["text"])
    if not name:
        return None
    rec = DrugRecord(
        formulary_key=state["formulary_key"],
        source=SOURCE_SYSTEM,
        doc_id=state["doc_id"],
        drug_name_raw=name,
        tier_raw=None,      # this layout states no tier -- never invent one
        tier=None,
        requirements_raw=codes,
        therapeutic_class=pending.get("cls"),
        page_no=pending.get("page_no", default_page_no),
        attrs={"wrap_count": pending.get("wraps", 0)},
    )
    if template.case_convention_declared:
        conv = _case_convention(name)
        if conv:
            rec.attrs["case_convention"] = conv
    from .parse_pdf import _resolve_flags   # local import: avoids an import cycle
    for k, v in _resolve_flags(codes, template.legend).items():
        setattr(rec, k, v)
    return rec


def parse_list_page(page, template: LayoutTemplate, state: Dict[str, Any]) -> List[DrugRecord]:
    """Parse one list-format page, mutating ``state`` for cross-page wraps.

    ``state`` carries ``last_class`` (so a class continued onto the next
    column or page keeps its heading), ``pending`` (the entry whose wrap may
    continue), ``doc_id`` and ``formulary_key``.
    """
    starts = list(template.list_column_starts or [])
    lines = _body_lines(page, template)
    if not starts:
        starts = detect_list_columns([lines])
    if not starts:
        return []

    body_size = template.font_size_body or 0.0
    out: List[DrugRecord] = []
    page_no = page.number + 1

    def _flush() -> None:
        rec = flush_pending(state, template, default_page_no=page_no)
        if rec is not None:
            out.append(rec)

    # Columns read top-to-bottom, one after another -- not interleaved by y.
    by_col: Dict[int, List[Dict[str, Any]]] = {}
    for ln in lines:
        ci = _assign_column(ln["x0"], starts)
        if ci is None:
            continue        # off-grid: a side box, callout or running furniture
        by_col.setdefault(ci, []).append(ln)

    for ci in sorted(by_col):
        col_x = starts[ci]
        for ln in sorted(by_col[ci], key=lambda l: l["y0"]):
            text = ln["text"]
            heading = _is_heading_line(ln, body_size)
            indented = (ln["x0"] - col_x) > INDENT_TOL

            if heading:
                cls = _CONT_SUFFIX_RE.sub("", text).strip()
                if state.get("heading_open") and state.get("last_class"):
                    # a class heading wrapped onto a second line; the
                    # "(Cont.)" marker rides on whichever line ends it
                    state["last_class"] = _join_wrap(state["last_class"], cls)
                    continue
                _flush()
                state["last_class"] = cls or state.get("last_class")
                state["heading_open"] = True
                continue

            if _CONT_ONLY_RE.match(text):
                # a bare "(Cont.)" belongs to the heading above it
                if state.get("heading_open"):
                    continue
            state["heading_open"] = False

            if indented and state.get("pending"):
                state["pending"]["text"] = _join_wrap(state["pending"]["text"], text)
                state["pending"]["wraps"] = state["pending"].get("wraps", 0) + 1
                continue

            _flush()
            state["pending"] = {"text": text, "cls": state.get("last_class"),
                                "page_no": page_no, "wraps": 0}
    return out


def parse_list_pdf(path_or_bytes: Union[str, Path, bytes, bytearray],
                   template: LayoutTemplate, doc_id: str, formulary_key: str,
                   max_pages: Optional[int] = None) -> List[DrugRecord]:
    """Parse a whole list-format PDF over ``[first_data_page, last_data_page]``."""
    doc = _open_pdf(path_or_bytes)
    try:
        state: Dict[str, Any] = {
            "last_class": None, "pending": None, "heading_open": False,
            "doc_id": doc_id, "formulary_key": formulary_key,
        }
        first = max(1, template.first_data_page or 1)
        last = min(doc.page_count, template.last_data_page or doc.page_count)
        idx_set = set()
        if template.index_page_range and len(template.index_page_range) >= 2:
            idx_set = set(range(template.index_page_range[0], template.index_page_range[1] + 1))
        records: List[DrugRecord] = []
        processed = 0
        for pno in range(first, last + 1):
            if pno in idx_set:
                continue
            if max_pages is not None and processed >= max_pages:
                break
            records.extend(parse_list_page(doc[pno - 1], template, state))
            processed += 1
        # The last entry of the document has no following line to trigger its
        # emission, so it is flushed explicitly here.
        tail = flush_pending(state, template, default_page_no=last)
        if tail is not None:
            records.append(tail)
        return records
    finally:
        doc.close()
