"""Layout fingerprinting: a stable key for caching :class:`LayoutTemplate`.

Thousands of plans republish the *same* payer-produced layout family year
over year and county over county. Re-deriving header positions, column
x-ranges, the legend and the tier domain for every single document would be
wasteful and, worse, non-deterministic at the margins (OCR-adjacent jitter,
a stray extra blank page). :func:`layout_fingerprint` instead hashes only
the handful of structural properties that are stable *within* a layout
family and that change *across* families: PDF producer, rounded page
geometry, the modal body font, the header token set of the first data-ish
page found, and how many column-blocks that page has.
"""
from __future__ import annotations

import hashlib
import re
from collections import Counter
from pathlib import Path
from typing import Optional, Union

import pymupdf

from .parse_pdf import cluster_rows, extract_words

__all__ = ["layout_fingerprint"]

_HEADER_RE = re.compile(r"drug\s*name", re.I)
_TIER_RE = re.compile(r"tier", re.I)
_SAMPLE_PAGES = 25
_BLOCK_GAP = 15.0


def _open_pdf(path_or_bytes: Union[str, Path, bytes, bytearray]):
    if isinstance(path_or_bytes, (bytes, bytearray)):
        return pymupdf.open(stream=bytes(path_or_bytes), filetype="pdf")
    return pymupdf.open(str(path_or_bytes))


def _modal_font(doc, n_sample: int):
    counts: Counter = Counter()
    for i in range(min(n_sample, doc.page_count)):
        try:
            d = doc[i].get_text("dict")
        except Exception:
            continue
        for block in d.get("blocks", []):
            for line in block.get("lines", []):
                for span in line.get("spans", []):
                    if span.get("text", "").strip():
                        counts[(round(span.get("size", 0.0), 1), span.get("font", ""))] += 1
    if not counts:
        return (0.0, "")
    return counts.most_common(1)[0][0]


def _find_header_row(doc, n_sample: int):
    """Return (header_words, block_count) for the first page whose clustered
    rows contain a line matching both a drug-name and a tier token."""
    for i in range(min(n_sample, doc.page_count)):
        page = doc[i]
        rows = cluster_rows(extract_words(page), tol=4.0)
        for row in rows:
            text = " ".join(w[4] for w in row)
            if _HEADER_RE.search(text) and _TIER_RE.search(text):
                block_count = 1
                for a, b in zip(row, row[1:]):
                    if b[0] - a[2] > _BLOCK_GAP:
                        block_count += 1
                return row, block_count
    return [], 1


def layout_fingerprint(path_or_bytes: Union[str, Path, bytes, bytearray],
                       template_hint: Optional[str] = None) -> str:
    """Compute a stable fingerprint identifying a document's layout family.

    Two renders of the same layout (same payer template, different plan
    year's content) hash identically; a genuinely different layout (a
    different block count, a different body font) hashes differently.
    ``template_hint`` is mixed in verbatim when the caller already knows the
    layout family (e.g. from a payer/source registry) and wants to force
    distinct documents that happen to share visual structure into distinct
    cache buckets, or vice versa.
    """
    doc = _open_pdf(path_or_bytes)
    try:
        producer = (doc.metadata or {}).get("producer") or ""
        page0 = doc[0] if doc.page_count else None
        geometry = (round(page0.rect.width), round(page0.rect.height)) if page0 else (0, 0)
        font_size, font_name = _modal_font(doc, _SAMPLE_PAGES)
        header_words, block_count = _find_header_row(doc, _SAMPLE_PAGES)
        header_tokens = frozenset(w[4].upper() for w in header_words)
    finally:
        doc.close()

    payload = "|".join([
        f"producer={producer}",
        f"geom={geometry}",
        f"font={round(font_size, 1)}:{font_name}",
        f"hdr={','.join(sorted(header_tokens))}",
        f"blocks={block_count}",
        f"hint={template_hint or ''}",
    ])
    return "lf-" + hashlib.sha256(payload.encode("utf-8", "ignore")).hexdigest()[:24]
