"""Payer API adapters: the fastest, most accurate path to a formulary.

Most payer "drug guide" pages are a thin front-end over a JSON API the site
calls when you submit the form. When that API is known, hitting it directly
beats both crawling (which sees nothing, because the table is rendered client
side) and the browser agent (which works, but costs a browser). An adapter
returns the same table the form would have rendered -- including the per-plan
contract/PBP ids that make the output plan-level.

Adapters are optional and per-payer: `get_adapter()` returns None for payers
without one, and the pipeline falls through to the browser agent and crawler.
"""
from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional

from pydantic import BaseModel, Field


class AdapterDoc(BaseModel):
    """A formulary document an adapter found."""
    url: str
    label: Optional[str] = None
    group: Optional[str] = None
    kind: str = "comprehensive"
    plan_name: Optional[str] = None
    contract_id: Optional[str] = None
    plan_id: Optional[str] = None
    segment_id: Optional[str] = None
    plan_type: Optional[str] = None
    plan_year: Optional[int] = None
    language: str = "english"


class AdapterPlan(BaseModel):
    """A plan an adapter found, with its formulary link when known."""
    plan_name: str
    formulary_url: Optional[str] = None
    contract_id: Optional[str] = None
    plan_id: Optional[str] = None
    segment_id: Optional[str] = None
    plan_type: Optional[str] = None
    plan_year: Optional[int] = None
    monthly_premium: Optional[str] = None
    formulary_id: Optional[str] = None
    state: Optional[str] = None

    def contract_plan(self) -> Optional[str]:
        if self.contract_id and self.plan_id:
            return f"{self.contract_id}-{str(self.plan_id).zfill(3)}"
        return None


class AdapterResult(BaseModel):
    payer_id: str
    plans: List[AdapterPlan] = Field(default_factory=list)
    docs: List[AdapterDoc] = Field(default_factory=list)
    errors: List[str] = Field(default_factory=list)
    notes: List[str] = Field(default_factory=list)

    @property
    def ok(self) -> bool:
        return bool(self.plans or self.docs)

    def documents(self) -> List[AdapterDoc]:
        """Unique documents, English comprehensive drug lists first."""
        seen, out = set(), []
        ranked = sorted(self.docs, key=lambda d: (
            0 if d.kind == "comprehensive" else 1,
            0 if d.language == "english" else 1,
            d.url))
        for doc in ranked:
            if doc.url and doc.url not in seen:
                seen.add(doc.url)
                out.append(doc)
        return out


class PayerAdapter:
    """Base class. Subclasses implement `fetch`."""

    payer_id: str = ""
    name: str = ""

    def __init__(self, fetcher: Any, settings: Any = None,
                 progress: Optional[Callable[[str, int], None]] = None):
        self.fetcher = fetcher
        self.settings = settings
        self._progress = progress

    def report(self, message: str, indent: int = 1) -> None:
        if self._progress:
            try:
                self._progress(message, indent)
            except Exception:
                pass

    def fetch(self, year: int, zip5: Optional[str] = None,
              state: Optional[str] = None) -> AdapterResult:
        raise NotImplementedError


_REGISTRY: Dict[str, type] = {}


def register(adapter_cls: type) -> type:
    _REGISTRY[adapter_cls.payer_id] = adapter_cls
    return adapter_cls


def get_adapter(payer_id: Optional[str], fetcher: Any, settings: Any = None,
                progress: Optional[Callable[[str, int], None]] = None
                ) -> Optional[PayerAdapter]:
    """Instantiate the adapter for this payer, or None when there isn't one."""
    if not payer_id:
        return None
    _load_builtins()
    cls = _REGISTRY.get(payer_id)
    if cls is None:
        return None
    return cls(fetcher, settings=settings, progress=progress)


def available_adapters() -> List[str]:
    _load_builtins()
    return sorted(_REGISTRY)


_LOADED = False


def _load_builtins() -> None:
    global _LOADED
    if _LOADED:
        return
    _LOADED = True
    from . import humana  # noqa: F401  (registers itself)
