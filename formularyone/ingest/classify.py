"""Classify a PDF as TEXT / SCANNED / HYBRID / EMPTY_OR_VECTOR before parsing.

This decides routing before anything expensive happens: TEXT and HYBRID go
through :mod:`formularyone.ingest.parse_pdf`, SCANNED must go to an OCR
worker (see :func:`formularyone.ingest.parse_pdf.ocr_pdf`), and
EMPTY_OR_VECTOR (a form, a blank template, a vector-drawn page with no real
text or image content) is not worth spending a parser on at all.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, List, Union

import pymupdf

__all__ = ["classify_pdf"]

SCAN_BYTES_PER_PAGE_PRIOR = 300 * 1024  # 300 KB/page is typical of a raster scan


def _open_pdf(path_or_bytes: Union[str, Path, bytes, bytearray]):
    if isinstance(path_or_bytes, (bytes, bytearray)):
        return pymupdf.open(stream=bytes(path_or_bytes), filetype="pdf")
    return pymupdf.open(str(path_or_bytes))


def _total_bytes(path_or_bytes: Union[str, Path, bytes, bytearray]) -> int:
    if isinstance(path_or_bytes, (bytes, bytearray)):
        return len(path_or_bytes)
    try:
        return os.path.getsize(path_or_bytes)
    except OSError:
        return 0


def _image_coverage(page) -> float:
    area = page.rect.width * page.rect.height
    if area <= 0:
        return 0.0
    covered = 0.0
    try:
        for info in page.get_image_info():
            bbox = info.get("bbox")
            if not bbox:
                continue
            x0, y0, x1, y1 = bbox
            covered += max(0.0, x1 - x0) * max(0.0, y1 - y0)
    except Exception:
        return 0.0
    return min(1.0, covered / area)


def classify_pdf(path_or_bytes: Union[str, Path, bytes, bytearray],
                 sample_pages: int = 8) -> Dict[str, Any]:
    """Classify a PDF's content type from a page sample.

    Returns a dict with ``doc_class`` (one of ``TEXT``/``SCANNED``/``HYBRID``/
    ``EMPTY_OR_VECTOR``), ``chars_per_page``, ``image_coverage``,
    ``page_count``, ``bytes_per_page`` and a ``reasons`` list explaining the
    call.

    Decision rule (applied to the sampled pages' averages):
        chars < 100 and coverage > 0.5   -> SCANNED
        chars < 100                      -> EMPTY_OR_VECTOR
        coverage > 0.5 and chars < 600   -> HYBRID
        else                             -> TEXT
    A high bytes/page (> 300KB) is only ever noted as a scan *prior* in
    ``reasons`` -- it never overrides the text/image evidence above.
    """
    doc = _open_pdf(path_or_bytes)
    try:
        page_count = doc.page_count
        n = max(1, min(sample_pages, page_count)) if page_count else 0
        total_chars = 0
        total_coverage = 0.0
        for i in range(n):
            page = doc[i]
            total_chars += len(page.get_text("text") or "")
            total_coverage += _image_coverage(page)
        chars_per_page = (total_chars / n) if n else 0.0
        image_coverage = (total_coverage / n) if n else 0.0
    finally:
        doc.close()

    total_bytes = _total_bytes(path_or_bytes)
    bytes_per_page = (total_bytes / page_count) if page_count else float(total_bytes)

    reasons: List[str] = []
    if chars_per_page < 100 and image_coverage > 0.5:
        doc_class = "SCANNED"
        reasons.append(f"chars_per_page={chars_per_page:.1f} < 100 and "
                       f"image_coverage={image_coverage:.2f} > 0.5")
    elif chars_per_page < 100:
        doc_class = "EMPTY_OR_VECTOR"
        reasons.append(f"chars_per_page={chars_per_page:.1f} < 100 with low image coverage")
    elif image_coverage > 0.5 and chars_per_page < 600:
        doc_class = "HYBRID"
        reasons.append(f"image_coverage={image_coverage:.2f} > 0.5 and "
                       f"chars_per_page={chars_per_page:.1f} < 600")
    else:
        doc_class = "TEXT"
        reasons.append(f"chars_per_page={chars_per_page:.1f}, "
                       f"image_coverage={image_coverage:.2f}")

    if bytes_per_page > SCAN_BYTES_PER_PAGE_PRIOR:
        reasons.append(f"bytes_per_page={bytes_per_page:.0f} > 300KB (scan prior)")

    return {
        "doc_class": doc_class,
        "chars_per_page": chars_per_page,
        "image_coverage": image_coverage,
        "page_count": page_count,
        "bytes_per_page": bytes_per_page,
        "reasons": reasons,
    }
