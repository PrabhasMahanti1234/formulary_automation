"""Download and register a formulary document.

:func:`fetch_document` goes through :class:`formularyone.http.Fetcher` (so
politeness, caching, robots.txt and the offline fixture mode all apply
uniformly), then re-derives the document's identity from the bytes it
actually got: it starts from :meth:`FormularyDocument.id_for_url` (a URL
hash) and, once content exists, switches ``doc_id`` to the content's own
sha256 -- so the same PDF discovered under two different URLs (a plan-site
mirror and a CMS mirror, say) is fetched at most twice but *parsed* once,
because everything downstream keys off ``doc_id``.

This function does not persist anything; the caller is expected to call
``store.upsert_document(doc)``.
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Union

from ..http import Fetcher
from ..models import FormularyDocument

__all__ = ["fetch_document"]


def fetch_document(fetcher: Fetcher, url: str, dest_dir: Union[str, Path],
                   payer_id: Optional[str] = None,
                   plan_year: Optional[int] = None) -> FormularyDocument:
    """Download ``url`` and build a (not-yet-persisted) FormularyDocument."""
    doc_id = FormularyDocument.id_for_url(url)
    resp, path = fetcher.download(url, dest_dir)

    doc = FormularyDocument(
        doc_id=doc_id,
        url=url,
        final_url=resp.final_url or url,
        kind=resp.guess_kind() if resp.ok else "unknown",
        payer_id=payer_id,
        plan_year=plan_year,
        http_status=resp.status,
        error=resp.error if not resp.ok else None,
        fetched_at=datetime.now(timezone.utc),
    )

    if resp.ok and resp.content:
        doc.doc_id = resp.sha256
        doc.byte_size = len(resp.content)
        doc.sha256 = resp.sha256
        doc.local_path = str(path) if path else None

        if doc.kind == "pdf" and doc.local_path:
            try:
                import pymupdf
                pdf = pymupdf.open(doc.local_path)
                try:
                    doc.page_count = pdf.page_count
                finally:
                    pdf.close()
            except Exception:
                pass

    return doc
