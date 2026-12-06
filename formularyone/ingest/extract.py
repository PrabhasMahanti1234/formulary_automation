"""Document-ingestion orchestrator.

:class:`DocumentExtractor` wires the rest of this package into one call:
classify -> fingerprint -> template (cached by fingerprint) -> parse -> QA ->
persist. A HARD QA failure short-circuits persistence -- the caller gets the
failing :class:`~formularyone.models.QAResult` back and the store is
untouched for that ``formulary_key``. Re-running ``extract`` for the same
document is idempotent: records are deleted (scoped to
``formulary_key`` + ``source``) before the fresh batch is inserted.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional

from ..config import Settings, get_settings
from ..http import Fetcher
from ..models import ExtractionResult, FormularyDocument, LayoutTemplate
from .classify import classify_pdf
from .fetch import fetch_document
from .fingerprint import layout_fingerprint
from .layout import infer_template
from .parse_pdf import parse_pdf
from .parse_web import parse_html_formulary, parse_tabular_formulary
from .qa import drop_empty_name_records, run_qa

__all__ = ["DocumentExtractor"]


class DocumentExtractor:
    """Orchestrates fetch -> classify -> parse -> QA -> persist for one document."""

    def __init__(self, store: Any, fetcher: Fetcher, settings: Optional[Settings] = None,
                llm: Any = None) -> None:
        self.store = store
        self.fetcher = fetcher
        self.settings = settings or get_settings()
        self.llm = llm

    # -- ingestion -------------------------------------------------------
    def ingest_url(self, url: str, payer_id: Optional[str] = None,
                   plan_year: Optional[int] = None) -> FormularyDocument:
        """Download ``url`` and persist the resulting document row."""
        dest_dir = Path(self.settings.docs_dir)
        doc = fetch_document(self.fetcher, url, dest_dir, payer_id=payer_id, plan_year=plan_year)
        self.store.upsert_document(doc)
        return doc

    # -- extraction --------------------------------------------------------
    def extract(self, doc: FormularyDocument, formulary_key: Optional[str] = None,
               persist: bool = True, max_pages: Optional[int] = None) -> ExtractionResult:
        formulary_key = formulary_key or doc.doc_id

        if doc.error or not doc.local_path:
            return ExtractionResult(doc_id=doc.doc_id, error=doc.error or "document has no local_path")

        try:
            if doc.kind == "pdf":
                result = self._extract_pdf(doc, formulary_key, max_pages)
            elif doc.kind == "html":
                result = self._extract_html(doc, formulary_key)
            elif doc.kind in ("xlsx", "csv"):
                result = self._extract_tabular(doc, formulary_key)
            else:
                return ExtractionResult(doc_id=doc.doc_id, error=f"unsupported document kind: {doc.kind}")
        except Exception as exc:  # never let a single bad document take down a batch
            return ExtractionResult(doc_id=doc.doc_id, error=f"{type(exc).__name__}: {exc}")

        if result.error is not None:
            return result

        qa = run_qa(result.records, result.template, doc_meta={"doc_id": doc.doc_id})
        self._record_qa_findings(doc.doc_id, qa)
        result.qa = qa

        if not qa.passed:
            result.records = []
            result.error = "hard QA failure: " + ", ".join(qa.hard_failures)
            return result

        # Nameless rows are useless downstream and a small number of them is
        # normal (see qa._check_empty_names); they are dropped *after* QA so
        # the check still measures the real rate.
        result.records = drop_empty_name_records(result.records)

        if persist:
            self._persist(formulary_key, result.records)
        return result

    # -- per-kind extraction -----------------------------------------------
    def _extract_pdf(self, doc: FormularyDocument, formulary_key: str,
                     max_pages: Optional[int]) -> ExtractionResult:
        cls = classify_pdf(doc.local_path)
        if cls["doc_class"] == "SCANNED":
            return ExtractionResult(doc_id=doc.doc_id, error="scanned: OCR required")

        layout_fp = layout_fingerprint(doc.local_path)
        template = infer_template(doc.local_path, layout_fp, llm=self.llm, store=self.store)
        records = parse_pdf(doc.local_path, template, doc_id=doc.doc_id,
                            formulary_key=formulary_key, max_pages=max_pages)
        return ExtractionResult(doc_id=doc.doc_id, template=template, records=records)

    def _extract_html(self, doc: FormularyDocument, formulary_key: str) -> ExtractionResult:
        html = Path(doc.local_path).read_text(encoding="utf-8", errors="replace")
        records = parse_html_formulary(html, doc.doc_id, formulary_key,
                                       base_url=doc.final_url or doc.url)
        template = LayoutTemplate(layout_fp=f"html:{doc.doc_id}", n_blocks_per_page=1,
                                  block_detection="single")
        return ExtractionResult(doc_id=doc.doc_id, template=template, records=records)

    def _extract_tabular(self, doc: FormularyDocument, formulary_key: str) -> ExtractionResult:
        records = parse_tabular_formulary(doc.local_path, doc.doc_id, formulary_key, kind=doc.kind)
        template = LayoutTemplate(layout_fp=f"{doc.kind}:{doc.doc_id}", n_blocks_per_page=1,
                                  block_detection="single")
        return ExtractionResult(doc_id=doc.doc_id, template=template, records=records)

    # -- persistence / QA logging --------------------------------------------
    def _record_qa_findings(self, doc_id: str, qa) -> None:
        for name, check in qa.checks.items():
            if check.get("passed") is False:
                severity = "hard" if name in qa.hard_failures else "soft"
                self.store.add_qa_finding(doc_id, name, severity, json.dumps(check, default=str)[:2000])

    def _persist(self, formulary_key: str, records) -> None:
        sources = sorted({r.source for r in records}) or ["payer_site"]
        for source in sources:
            self.store.delete_drug_records(formulary_key, source=source)
        if records:
            self.store.insert_drug_records(records)
