"""Payer registry: everything payer-specific lives in YAML, never in code.

A `PayerRecipe` is a declarative hint sheet for one payer:
  * where its site lives (`domains`, `extra_hosts`)
  * where to start crawling (`seeds`)
  * which links matter (`link_include` / `link_exclude` regexes)
  * an optional direct URL template (`doc_url_template`) that skips crawling
    entirely for payers with a predictable document naming scheme
  * an optional `formulary_id_template` for payers that expose a stable
    formulary id derived from the plan.

The registry is intentionally dumb: no payer gets bespoke Python. If a payer
needs new behaviour, it needs a new *field* here, used by every payer.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence
from urllib.parse import urlparse

import yaml
from pydantic import BaseModel, Field

from ..config import CONFIG_DIR, get_settings
from ..models import Plan, slugify

DEFAULT_REGISTRY_FILE = "payers.yaml"

# Hosts that payers commonly park PDFs on. Only allowed when the host also
# carries a token belonging to the payer (see PayerRecipe.host_allowed).
COMMON_CDN_SUFFIXES: Sequence[str] = (
    "cloudfront.net", "akamaized.net", "akamaihd.net", "akamai.net",
    "azureedge.net", "azurefd.net", "blob.core.windows.net",
    "s3.amazonaws.com", "s3.us-east-1.amazonaws.com",
    "brightspotcdn.com", "widen.net", "sitecorecontenthub.cloud",
    "cloudinary.com", "imgix.net", "netdna-ssl.com", "fastly.net",
    "cdn-website.com", "hubspotusercontent.com", "documentcloud.org",
)

_STOP_TOKENS = {
    "health", "healthcare", "plan", "plans", "inc", "llc", "the", "of", "and",
    "insurance", "company", "co", "group", "care", "medical", "services",
    "system", "systems", "blue", "cross", "shield", "corp", "corporation",
}


def _as_list(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    return [str(v) for v in value if v is not None]


def _host_of(url: str) -> str:
    try:
        return (urlparse(url).netloc or "").lower().split(":")[0]
    except Exception:
        return ""


def _registrable(domain: str) -> str:
    """`www.bcbsil.com` -> `bcbsil`; good enough as a brand token."""
    parts = [p for p in (domain or "").lower().split(".") if p]
    parts = [p for p in parts if p not in {"www", "com", "org", "net", "us", "co"}]
    return parts[-1] if parts else ""


class PayerRecipe(BaseModel):
    payer_id: str
    name: str
    parent_org: Optional[str] = None
    aliases: List[str] = Field(default_factory=list)
    domains: List[str] = Field(default_factory=list)
    extra_hosts: List[str] = Field(default_factory=list)
    seeds: List[str] = Field(default_factory=list)
    lobs: List[str] = Field(default_factory=list)
    # Service area: the states this payer actually sells in. Empty means
    # "national / unknown", which is the safe default -- an unset list never
    # excludes anything.
    #
    # This exists to tell two very different outcomes apart. In the ZIP-10001
    # validation, 22 of the 36 "BROKEN" payers were regional plans that simply
    # do not sell in New York. Reporting those as discovery failures is wrong
    # twice over: it slanders working code, and it buries the payers that are
    # genuinely broken underneath them.
    states: List[str] = Field(default_factory=list)
    link_include: List[str] = Field(default_factory=list)
    link_exclude: List[str] = Field(default_factory=list)
    doc_url_template: Optional[str] = None
    doc_url_templates: List[str] = Field(default_factory=list)
    formulary_id_template: Optional[str] = None
    zip_required: bool = False
    # Real evidence from a live validation sweep: UnitedHealthcare, Elevance,
    # Centene, Kaiser, Clover, SCAN and Allwell all failed a 90s run with
    # BUDGET_SPENT, then succeeded at 600s via the browser agent -- their
    # formularies are essentially unreachable through the static tiers
    # (sitemap/site_crawl/web_search) at all, being heavily JS-gated SPAs
    # with no public adapter. Splitting the discovery budget 50/50 between
    # static and agent phases wastes half of a short run on tiers known in
    # advance to be hopeless for these payers. When true, the static phase
    # gets a much smaller share (see formulary_scraper.py's static_clock),
    # so nearly the whole discovery budget reaches the one channel that can
    # still win. This is a hint earned by evidence, not a permanent
    # classification -- a payer adapter for any of these would make it moot.
    browser_priority: bool = False
    # The payer no longer sells health plans anywhere.
    #
    # Bright HealthCare shut down all health-plan operations on 2024-12-31 and
    # sells nothing in 2026, but brighthealthplan.com still answers HTTP 200
    # with new-member onboarding copy -- so every liveness check passes and
    # every run reports NO_DOCUMENT forever, as if a document were merely
    # missing. Nothing is missing; the company is gone. This flag lets the run
    # say so (Status.DEFUNCT) instead of pointing an operator at a URL to fix.
    defunct: bool = False
    defunct_since: Optional[str] = None
    defunct_evidence: Optional[str] = None
    # Lines of business this payer has *left*, while still trading in others.
    #
    # `defunct` is all-or-nothing and Oscar Health is neither: it exited
    # Medicare Advantage but still sells ACA individual plans, so the company
    # is alive, its site answers normally, and there is simply no Oscar Part D
    # formulary in existence to find. Without this the run crawls hioscar.com
    # to its deadline and reports a timeout -- blaming the crawler for the
    # absence of a product. Values match the `lobs` vocabulary
    # ("medicare_advantage", "medicare_pdp", "aca_individual", ...); the bare
    # word "medicare" covers both Medicare entries.
    exited_lobs: List[str] = Field(default_factory=list)
    notes: Optional[str] = None
    attrs: Dict[str, Any] = Field(default_factory=dict)

    # -- matching ------------------------------------------------------------
    def all_names(self) -> List[str]:
        return [self.name] + list(self.aliases)

    def name_tokens(self) -> List[str]:
        toks: List[str] = []
        for name in self.all_names():
            for tok in re.split(r"[^a-z0-9]+", name.lower()):
                if tok and tok not in _STOP_TOKENS and len(tok) > 2 and tok not in toks:
                    toks.append(tok)
        return toks

    def brand_tokens(self) -> List[str]:
        toks = set(self.name_tokens())
        toks.add(self.payer_id.replace("_", "").replace("-", ""))
        for dom in self.domains:
            reg = _registrable(dom)
            if reg:
                toks.add(reg)
        return sorted(t for t in toks if len(t) > 2)

    def hosts(self) -> List[str]:
        hosts = [d.lower().lstrip(".") for d in self.domains]
        hosts += [h.lower().lstrip(".") for h in self.extra_hosts]
        for seed in self.seeds:
            h = _host_of(seed)
            if h and h not in hosts:
                hosts.append(h)
        return hosts

    def host_allowed(self, url: str) -> bool:
        """Payer domain, an explicitly configured extra host, or a CDN host
        that carries one of the payer's brand tokens."""
        host = _host_of(url)
        if not host:
            return False
        for allowed in self.hosts():
            if host == allowed or host.endswith("." + allowed):
                return True
        for suffix in COMMON_CDN_SUFFIXES:
            if host == suffix or host.endswith("." + suffix):
                flat = host.replace("-", "").replace(".", "")
                return any(tok in flat for tok in self.brand_tokens())
        return False

    # -- link filters --------------------------------------------------------
    def include_ok(self, url: str, anchor: str = "") -> bool:
        if not self.link_include:
            return True
        blob = f"{url} {anchor or ''}"
        return any(re.search(p, blob, re.I) for p in self.link_include)

    def exclude_hit(self, url: str, anchor: str = "") -> Optional[str]:
        blob = f"{url} {anchor or ''}"
        for pattern in self.link_exclude:
            if re.search(pattern, blob, re.I):
                return pattern
        return None

    # -- templating ----------------------------------------------------------
    def template_context(self, plan: Plan) -> Dict[str, str]:
        key = plan.key
        state = ""
        if key.state_code:
            state = key.state_code
        elif plan.geo:
            state = plan.geo[0].state_code or ""
        return {
            "contract_id": key.contract_id or "",
            "plan_id": str(key.plan_id or "").zfill(3) if key.plan_id else "",
            "segment_id": str(key.segment_id or "000").zfill(3),
            "contract_plan": key.medicare_contract_plan() or "",
            "plan_year": str(key.plan_year),
            "plan_year_short": str(key.plan_year)[-2:],
            "state": state,
            "state_lower": state.lower(),
            "hios_plan_id": key.hios_plan_id or "",
            "formulary_id": plan.formulary_id or "",
            "payer_id": self.payer_id,
            "plan_slug": slugify(plan.plan_name),
            "lob": key.lob,
        }

    def render(self, template: str, plan: Plan) -> Optional[str]:
        ctx = self.template_context(plan)
        try:
            out = template.format(**ctx)
        except (KeyError, IndexError, ValueError):
            return None
        # A template whose tokens resolved to empty strings is useless.
        for token in re.findall(r"\{(\w+)\}", template):
            if not ctx.get(token):
                return None
        return out

    def doc_urls(self, plan: Plan) -> List[str]:
        out: List[str] = []
        for tpl in ([self.doc_url_template] if self.doc_url_template else []) + list(self.doc_url_templates):
            url = self.render(tpl, plan)
            if url and url not in out:
                out.append(url)
        return out

    def formulary_id_for(self, plan: Plan) -> Optional[str]:
        if not self.formulary_id_template:
            return None
        return self.render(self.formulary_id_template, plan)

    def covers_lob(self, lob: str) -> bool:
        return not self.lobs or lob in self.lobs

    # -- service area --------------------------------------------------------
    def has_exited(self, lob: str) -> bool:
        """Has this payer withdrawn from `lob`?

        Matches on the same vocabulary as `lobs`, plus the family prefix, so a
        recipe can say `exited_lobs: [medicare]` once instead of listing
        `medicare_advantage` and `medicare_pdp` separately.
        """
        want = (lob or "").strip().lower()
        if not want:
            return False
        for gone in self.exited_lobs:
            g = (gone or "").strip().lower()
            if not g:
                continue
            if want == g or want.startswith(g + "_") or g.startswith(want + "_"):
                return True
        return False

    def service_area(self) -> List[str]:
        """Upper-cased state codes, or [] for national/unknown."""
        return sorted({(s or "").strip().upper() for s in self.states if s and s.strip()})

    def home_state(self) -> Optional[str]:
        """The payer's primary market, or None when it is national.

        ``service_area()`` sorts for display, which throws away the one piece
        of ordering information the config actually carries: every entry in
        payers.yaml lists its home market first (healthpartners: MN, WI --
        HealthPartners is a Minnesota company; highmark: PA, WV, DE, NY).
        Losing that turned "test this payer where it actually sells plans"
        into an alphabetical coin flip, which is how a Minnesota payer ended
        up being probed with a Wisconsin ZIP.
        """
        for state in self.states:
            code = (state or "").strip().upper()
            if code:
                return code
        return None

    def serves_state(self, state: str) -> bool:
        """Does this payer sell plans in `state`?

        True whenever the service area is empty or unset -- absence of data is
        never evidence of absence of coverage, so a payer we have not curated
        is always attempted.
        """
        area = self.service_area()
        if not area:
            return True
        code = (state or "").strip().upper()
        if not code:
            return True
        return code in area


class PayerRegistry:
    """Loads `config/payers.yaml` and resolves plans to recipes."""

    def __init__(self, recipes: Optional[Iterable[PayerRecipe]] = None,
                 defaults: Optional[Dict[str, Any]] = None):
        self.defaults: Dict[str, Any] = dict(defaults or {})
        self._by_id: Dict[str, PayerRecipe] = {}
        self._alias_index: Dict[str, str] = {}
        for recipe in recipes or []:
            self.add(recipe)

    # -- construction --------------------------------------------------------
    @classmethod
    def from_yaml(cls, path: Optional[Path] = None) -> "PayerRegistry":
        path = Path(path) if path else (CONFIG_DIR / DEFAULT_REGISTRY_FILE)
        if not path.exists():
            return cls()
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        return cls.from_obj(raw)

    @classmethod
    def from_obj(cls, raw: Any) -> "PayerRegistry":
        if isinstance(raw, dict):
            defaults = raw.get("defaults") or {}
            entries = raw.get("payers") or []
        else:
            defaults, entries = {}, raw or []
        recipes: List[PayerRecipe] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            merged: Dict[str, Any] = {}
            merged["link_include"] = _as_list(defaults.get("link_include")) + \
                _as_list(entry.get("link_include"))
            merged["link_exclude"] = _as_list(defaults.get("link_exclude")) + \
                _as_list(entry.get("link_exclude"))
            for field in ("aliases", "domains", "seeds", "lobs", "extra_hosts",
                          "doc_url_templates", "states", "exited_lobs"):
                merged[field] = _as_list(entry.get(field))
            for field in ("payer_id", "name", "parent_org", "doc_url_template",
                          "formulary_id_template", "notes",
                          "defunct_since", "defunct_evidence"):
                if entry.get(field) is not None:
                    merged[field] = entry[field]
            merged["zip_required"] = bool(entry.get("zip_required", False))
            merged["browser_priority"] = bool(entry.get("browser_priority", False))
            merged["defunct"] = bool(entry.get("defunct", False))
            merged["attrs"] = entry.get("attrs") or {}
            if not merged.get("payer_id"):
                merged["payer_id"] = slugify(str(entry.get("name") or ""))
            merged.setdefault("name", merged["payer_id"])
            recipes.append(PayerRecipe.model_validate(merged))
        return cls(recipes, defaults=defaults)

    def add(self, recipe: PayerRecipe) -> None:
        self._by_id[recipe.payer_id] = recipe
        for name in recipe.all_names() + [recipe.payer_id]:
            self._alias_index.setdefault(slugify(name), recipe.payer_id)

    # -- lookup --------------------------------------------------------------
    def get(self, payer_id: Optional[str]) -> Optional[PayerRecipe]:
        if not payer_id:
            return None
        return self._by_id.get(payer_id) or self._by_id.get(slugify(payer_id))

    def find(self, name: Optional[str], threshold: float = 88.0) -> Optional[PayerRecipe]:
        """Exact id/alias hit, then a conservative fuzzy alias match."""
        if not name:
            return None
        direct = self.get(name)
        if direct:
            return direct
        slug = slugify(name)
        if slug in self._alias_index:
            return self._by_id[self._alias_index[slug]]
        # Containment must respect token boundaries. Raw substring matching
        # resolved "Acme Medicare" -> "Medica" (because "medica" sits inside
        # "acme-medicare"), silently scraping a completely different payer.
        padded = f"-{slug}-"
        for alias_slug, payer_id in self._alias_index.items():
            if not alias_slug or len(alias_slug) <= 5:
                continue
            if f"-{alias_slug}-" in padded or padded in f"-{alias_slug}-":
                return self._by_id[payer_id]
        try:
            from rapidfuzz import fuzz
        except Exception:  # pragma: no cover - rapidfuzz is a hard dep
            return None
        # token_set_ratio alone scores a strict SUBSET as a perfect match:
        # "Capital Health Plan" (Florida) vs "Capital District Physicians
        # Health Plan" (CDPHP, New York) scored 100, and "Blue Cross and Blue
        # Shield of Minnesota" landed on Blue Shield of California. Both put a
        # different company's plans under a curated payer. So the fuzzy match
        # now needs the whole name to agree (token_sort), or a subset match
        # whose only leftover words are generic ("inc", "health plan", ...).
        name_tokens = set(slug.split("-"))
        best, best_score = None, 0.0
        for alias_slug, payer_id in self._alias_index.items():
            a, b = slug.replace("-", " "), alias_slug.replace("-", " ")
            score = fuzz.token_sort_ratio(a, b)
            if score < threshold and fuzz.token_set_ratio(a, b) >= 95:
                leftover = name_tokens ^ set(alias_slug.split("-"))
                if leftover and leftover <= _GENERIC_NAME_TOKENS:
                    score = threshold
            if score > best_score:
                best, best_score = payer_id, score
        return self._by_id[best] if best and best_score >= threshold else None

    def for_plan(self, plan: Plan) -> Optional[PayerRecipe]:
        return (self.get(plan.payer_id)
                or self.find(plan.payer_name)
                or self.find(plan.parent_org))

    def for_host(self, url: str) -> Optional[PayerRecipe]:
        for recipe in self._by_id.values():
            if recipe.host_allowed(url):
                return recipe
        return None

    def __len__(self) -> int:
        return len(self._by_id)

    def __iter__(self) -> Iterator[PayerRecipe]:
        return iter(self._by_id.values())

    def __contains__(self, payer_id: object) -> bool:
        return self.get(str(payer_id)) is not None

    @property
    def payer_ids(self) -> List[str]:
        return sorted(self._by_id)


#: Words whose presence or absence never distinguishes two payers.
_GENERIC_NAME_TOKENS = {
    "inc", "llc", "co", "corp", "corporation", "company", "the", "of", "and",
    "health", "healthcare", "plan", "plans", "insurance", "medicare", "group",
    "holdings", "holding", "services", "mutual", "hmo", "ppo", "usa",
}

_REGISTRY: Optional[PayerRegistry] = None


def get_registry(refresh: bool = False, path: Optional[Path] = None) -> PayerRegistry:
    global _REGISTRY
    if _REGISTRY is None or refresh or path is not None:
        get_settings()  # ensure config dir resolution has happened
        registry = PayerRegistry.from_yaml(path)
        if path is None:
            _REGISTRY = registry
        return registry
    return _REGISTRY


def synthetic_recipe(plan: Plan, domain: Optional[str] = None) -> PayerRecipe:
    """Fallback recipe for a payer that is not in the YAML yet.

    Discovery still works (crawl + search), it just has no seeds to start from
    beyond the payer's domain, which callers may supply from plan.attrs.
    """
    domain = (domain or plan.attrs.get("domain") or plan.attrs.get("website") or "")
    domain = _host_of(domain) or domain.strip().lower().lstrip(".")
    seeds = [f"https://{domain}/"] if domain else []
    return PayerRecipe(
        payer_id=plan.payer_id or slugify(plan.payer_name),
        name=plan.payer_name,
        parent_org=plan.parent_org,
        domains=[domain] if domain else [],
        seeds=seeds,
        lobs=[plan.key.lob],
        notes="synthetic recipe (payer absent from config/payers.yaml)",
    )
