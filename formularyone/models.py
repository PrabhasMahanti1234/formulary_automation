"""Canonical data contracts for the FormularyOne pipeline.

Every module in the platform speaks these types. Nothing else is shared state.
Design rules:
  * A *plan* is an insurance product offered in a geography for a plan year.
  * A *document* is a payer-published artifact (PDF/HTML/XLSX/JSON) that may
    contain drug records. Documents are content-addressed (sha256) so that the
    same PDF referenced by 400 plans is fetched and parsed exactly once.
  * A *drug record* is one covered drug for one formulary, from any source.
"""
from __future__ import annotations

import hashlib
import re
from datetime import date, datetime
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field, field_validator

LineOfBusiness = Literal[
    "medicare_advantage",   # MA-PD (contract H/R + PBP)
    "medicare_pdp",         # stand-alone Part D (contract S + PBP)
    "aca_individual",       # QHP on/off exchange
    "medicaid",             # state FFS or managed care
    "commercial_group",     # employer / group (largely non-public)
    "other",
]

DocKind = Literal["pdf", "html", "xlsx", "csv", "json", "unknown"]
DocClass = Literal["TEXT", "SCANNED", "HYBRID", "EMPTY_OR_VECTOR", "UNKNOWN"]
SourceSystem = Literal[
    "cms_part_d_puf", "cms_landscape", "cms_marketplace_puf", "aca_mrf",
    "medicaid_registry", "payer_api", "payer_site", "manual",
]
DiscoveryMethod = Literal[
    "structured_source", "payer_api", "payer_adapter", "sitemap", "site_crawl",
    "web_search", "browser_agent", "sibling_document", "manual",
]


def slugify(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (value or "").lower()).strip("-")


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", "ignore")).hexdigest()


# --------------------------------------------------------------------------
# Plan identity
# --------------------------------------------------------------------------
class PlanKey(BaseModel):
    """Line-of-business aware plan identity.

    Medicare      -> contract_id + plan_id + segment_id
    ACA           -> hios_plan_id (14-char standard component id)
    Medicaid      -> state_code + medicaid_program (+ mco_id when carved in)
    Commercial    -> payer_id + external_plan_id
    """
    lob: LineOfBusiness
    plan_year: int
    contract_id: Optional[str] = None
    plan_id: Optional[str] = None
    segment_id: Optional[str] = None
    hios_plan_id: Optional[str] = None
    state_code: Optional[str] = None
    medicaid_program: Optional[str] = None
    mco_id: Optional[str] = None
    external_plan_id: Optional[str] = None
    payer_id: Optional[str] = None

    @field_validator("contract_id", "plan_id", "segment_id", "state_code", mode="before")
    @classmethod
    def _clean(cls, v):
        if v is None:
            return None
        return str(v).strip().upper() or None

    def canonical_id(self) -> str:
        if self.lob.startswith("medicare"):
            if self.contract_id:
                base = (f"{self.contract_id}-{(self.plan_id or '').zfill(3)}"
                        f"-{(self.segment_id or '000').zfill(3)}")
            else:
                # No CMS roster means no contract id, and identity built only
                # from contract/plan/segment collapses EVERY payer onto one uid
                # ("None-000-000"). That made all payers share a single row in
                # `plans`/`plan_documents`, so the first payer to verify a
                # document had it served to every later payer as a cache hit --
                # 47 payers reported one plan's formulary as their own.
                base = "|".join(part for part in (
                    "noconstract", self.payer_id, self.external_plan_id,
                    self.state_code) if part)
        elif self.lob == "aca_individual":
            base = f"HIOS:{self.hios_plan_id}"
        elif self.lob == "medicaid":
            base = f"MCD:{self.state_code}:{self.medicaid_program or 'FFS'}:{self.mco_id or 'ALL'}"
        else:
            base = f"{self.payer_id}:{self.external_plan_id}"
        return f"{self.lob}|{self.plan_year}|{base}"

    def uid(self) -> str:
        return sha256_text(self.canonical_id())[:24]

    def medicare_contract_plan(self) -> Optional[str]:
        """`H4882-009` style token used to match documents to plans."""
        if self.contract_id and self.plan_id:
            return f"{self.contract_id}-{str(self.plan_id).zfill(3)}"
        return None


class GeoScope(BaseModel):
    """Where a plan is offered. One row per county (the CMS grain)."""
    state_code: str
    county_fips: Optional[str] = None
    ssa_county_code: Optional[str] = None
    county_name: Optional[str] = None
    region_code: Optional[str] = None
    nationwide: bool = False


class Plan(BaseModel):
    key: PlanKey
    payer_id: str                       # slug, e.g. "healthpartners"
    payer_name: str
    parent_org: Optional[str] = None
    plan_name: str
    plan_type: Optional[str] = None     # HMO / PPO / PDP / HMO-POS / ...
    snp_type: Optional[str] = None
    formulary_id: Optional[str] = None  # CMS FORMULARY_ID or issuer formulary id
    formulary_version: Optional[str] = None
    monthly_premium: Optional[str] = None
    deductible: Optional[str] = None
    geo: List[GeoScope] = Field(default_factory=list)
    source: SourceSystem = "manual"
    source_detail: Optional[str] = None
    attrs: Dict[str, Any] = Field(default_factory=dict)

    def uid(self) -> str:
        return self.key.uid()


# --------------------------------------------------------------------------
# Documents & discovery
# --------------------------------------------------------------------------
class Candidate(BaseModel):
    """A URL that might be the formulary for a plan, before verification."""
    url: str
    method: DiscoveryMethod
    anchor_text: Optional[str] = None
    prior: float = 0.0                  # heuristic score from the discovery tier
    notes: Optional[str] = None
    referrer: Optional[str] = None


class Verification(BaseModel):
    """Evidence that a candidate document really is this plan's formulary."""
    verified: bool = False
    confidence: float = 0.0             # 0..1
    signals: Dict[str, float] = Field(default_factory=dict)
    reasons: List[str] = Field(default_factory=list)
    matched_tokens: List[str] = Field(default_factory=list)


class FormularyDocument(BaseModel):
    doc_id: str                         # sha256 of bytes once fetched, else url hash
    url: str
    final_url: Optional[str] = None
    kind: DocKind = "unknown"
    doc_class: DocClass = "UNKNOWN"
    payer_id: Optional[str] = None
    plan_year: Optional[int] = None
    title: Optional[str] = None
    byte_size: Optional[int] = None
    page_count: Optional[int] = None
    sha256: Optional[str] = None
    local_path: Optional[str] = None
    layout_fp: Optional[str] = None
    effective_date: Optional[date] = None
    fetched_at: Optional[datetime] = None
    http_status: Optional[int] = None
    error: Optional[str] = None

    @staticmethod
    def id_for_url(url: str) -> str:
        return "u" + sha256_text(url)[:31]


class PlanDocumentLink(BaseModel):
    plan_uid: str
    doc_id: str
    method: DiscoveryMethod
    confidence: float = 0.0
    verification: Verification = Field(default_factory=Verification)
    is_primary: bool = True
    discovered_at: Optional[datetime] = None


# --------------------------------------------------------------------------
# Drug records
# --------------------------------------------------------------------------
class DrugRecord(BaseModel):
    """One covered drug on one formulary, normalized across all sources."""
    formulary_key: str                  # CMS FORMULARY_ID, issuer formulary id, or doc_id
    source: SourceSystem
    drug_name_raw: str = ""
    drug_name_norm: Optional[str] = None
    rxcui: Optional[str] = None
    rxnorm_tty: Optional[str] = None
    rxnorm_name: Optional[str] = None
    match_method: Optional[str] = None
    match_score: Optional[float] = None
    ndc: Optional[str] = None
    tier_raw: Optional[str] = None
    tier: Optional[int] = None
    tier_label: Optional[str] = None
    prior_auth: Optional[bool] = None
    step_therapy: Optional[bool] = None
    quantity_limit: Optional[bool] = None
    quantity_limit_amount: Optional[str] = None
    quantity_limit_days: Optional[str] = None
    part_b_vs_d: Optional[bool] = None
    limited_access: Optional[bool] = None
    specialty: Optional[bool] = None
    requirements_raw: Optional[str] = None
    therapeutic_class: Optional[str] = None
    indication: Optional[str] = None
    page_no: Optional[int] = None
    doc_id: Optional[str] = None
    attrs: Dict[str, Any] = Field(default_factory=dict)


# --------------------------------------------------------------------------
# Layout templates (per-document parsing recipe, cached by fingerprint)
# --------------------------------------------------------------------------
class ColumnSpec(BaseModel):
    name: Literal[
        "drug_name", "drug_tier", "requirements", "therapeutic_class",
        "notes", "ignore",
    ]
    x0_rel: float = 0.0
    x1_rel: float = 1.0
    wraps: bool = False
    domain: List[str] = Field(default_factory=list)


class LayoutTemplate(BaseModel):
    """Per-document parsing recipe.

    ``layout_mode`` selects the parser family:

    * ``"table"`` (default) -- a ruled-or-unruled table with a repeated
      ``DRUG NAME | DRUG TIER | REQUIREMENTS`` column header. Tier is read
      from its own column.
    * ``"list"`` -- an abridged/commercial PDL with *no tier column at all*:
      therapeutic-class headings on their own line, one drug per entry
      (possibly wrapped), and requirement codes in a trailing parenthesis
      (``(PA, QL)``). Tier is conveyed only by a case convention the
      document states in prose, so ``tier_raw`` is left ``None`` rather than
      invented. ``list_column_starts`` holds the detected x-grid of text
      columns and ``case_convention_declared`` records whether the document
      states the lowercase-generic / CAPITAL-brand rule.
    """
    layout_fp: str
    layout_mode: Literal["table", "list"] = "table"
    n_blocks_per_page: int = 1
    block_detection: Literal["header_anchor", "density_gutter", "single", "list"] = "header_anchor"
    header_regex: str = r"drug\s*name"
    columns: List[ColumnSpec] = Field(default_factory=list)
    list_column_starts: List[float] = Field(default_factory=list)
    case_convention_declared: bool = False
    row_key_column: str = "drug_tier"
    tier_domain: List[str] = Field(default_factory=lambda: list("12345678"))
    grouping: Optional[str] = None
    first_data_page: Optional[int] = None
    last_data_page: Optional[int] = None
    index_page_range: Optional[List[int]] = None
    legend: Dict[str, str] = Field(default_factory=dict)
    font_size_body: Optional[float] = None
    row_tol: float = 3.0
    header_band: float = 40.0
    footer_band: float = 45.0
    inferred_by: Literal["heuristic", "llm", "manual"] = "heuristic"
    notes: Optional[str] = None


class QAResult(BaseModel):
    passed: bool = False
    checks: Dict[str, Any] = Field(default_factory=dict)
    hard_failures: List[str] = Field(default_factory=list)
    soft_warnings: List[str] = Field(default_factory=list)
    row_count: int = 0


class ExtractionResult(BaseModel):
    doc_id: str
    template: Optional[LayoutTemplate] = None
    records: List[DrugRecord] = Field(default_factory=list)
    qa: QAResult = Field(default_factory=QAResult)
    error: Optional[str] = None
