"""Runtime settings. Env vars win, then config/settings.yaml, then defaults."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

PKG_ROOT = Path(__file__).resolve().parent
REPO_ROOT = PKG_ROOT.parent
CONFIG_DIR = REPO_ROOT / "config"
DATA_DIR = Path(os.getenv("FORMULARYONE_DATA", REPO_ROOT / "data"))


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Settings:
    # storage
    dsn: str = os.getenv("FORMULARYONE_DSN", f"sqlite:///{DATA_DIR}/formularyone.db")
    data_dir: Path = DATA_DIR
    cache_dir: Path = DATA_DIR / "cache"
    docs_dir: Path = DATA_DIR / "documents"
    export_dir: Path = DATA_DIR / "exports"
    fixtures_dir: Path = REPO_ROOT / "tests" / "fixtures"

    # plan universe
    plan_year: int = int(os.getenv("FORMULARYONE_PLAN_YEAR", "2026"))

    # http
    # Payer sites sit behind CDNs (Akamai/Cloudflare) that reject unknown
    # user agents with a 403 before the request ever reaches the document --
    # which reads downstream as "no formulary found" rather than as a block.
    # These are public documents CMS requires payers to publish without a
    # login, and robots.txt is still honoured (respect_robots below), but the
    # UA has to look like a browser to get through. Override with FORMULARYONE_UA.
    user_agent: str = os.getenv(
        "FORMULARYONE_UA",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
    per_host_concurrency: int = int(os.getenv("FORMULARYONE_PER_HOST", "3"))
    global_concurrency: int = int(os.getenv("FORMULARYONE_CONCURRENCY", "32"))
    request_timeout: float = float(os.getenv("FORMULARYONE_TIMEOUT", "45"))
    max_retries: int = int(os.getenv("FORMULARYONE_RETRIES", "3"))
    respect_robots: bool = _env_bool("FORMULARYONE_ROBOTS", True)
    offline: bool = _env_bool("FORMULARYONE_OFFLINE", False)
    # CMS Part D PUF releases run ~2-3 GB and ACA marketplace MRF files are
    # documented as "frequently multi-GB" -- 300MB silently truncated a real
    # 2.3GB CMS file into a corrupt zip (see http.py Response.truncated). 8GB
    # comfortably covers today's known large sources; still overridable.
    max_download_mb: int = int(os.getenv("FORMULARYONE_MAX_MB", "8192"))

    # discovery
    # Where self-healing seeds are remembered. A tiny JSON file next to
    # payers.yaml, deliberately in config/ rather than data/: it is curation
    # the system produced for itself, it is worth reading, and it is worth
    # committing. Deleting it only costs a relearn.
    seed_store_path: Path = Path(os.getenv(
        "FORMULARYONE_SEED_STORE", str(CONFIG_DIR / "learned_seeds.json")))

    crawl_max_pages: int = int(os.getenv("FORMULARYONE_CRAWL_PAGES", "120"))
    crawl_max_depth: int = int(os.getenv("FORMULARYONE_CRAWL_DEPTH", "3"))
    verify_threshold: float = float(os.getenv("FORMULARYONE_VERIFY_MIN", "0.55"))
    # none|duckduckgo|brave|serper|bing|google_cse, or "auto".
    # "auto" (the default) resolves to `duckduckgo` -- which needs no API key,
    # so the search tier actually runs out of the box -- unless search_enabled
    # is off, in which case it resolves to `none`. Live evidence: one query
    # ("UnitedHealthcare 2026 Medicare Part D formulary drug list PDF
    # site:uhc.com") returned 8 genuine formulary URLs for a payer whose own
    # site answers our crawler with 403s. Leaving this defaulted to "none"
    # meant tier 3 never ran at all.
    #
    # Operators who must not issue outbound search requests set
    # FORMULARYONE_SEARCH=none (or search_enabled: false in settings.yaml).
    search_provider: str = os.getenv("FORMULARYONE_SEARCH", "auto")
    search_enabled: bool = _env_bool("FORMULARYONE_SEARCH_ENABLED", True)
    search_api_key: Optional[str] = os.getenv("FORMULARYONE_SEARCH_KEY")
    enable_browser: bool = _env_bool("FORMULARYONE_BROWSER", False)

    # -- time budget ------------------------------------------------------
    # One wall clock for the whole run. Without it a run has dozens of small
    # timeouts and no big one: 45s per fetch x 3 retries x 5 start URLs x two
    # goals is measured in tens of minutes, and the run gets killed rather
    # than landing, so already-found URLs are never written. 600s comfortably
    # covers the slowest healthy payer observed (Capital Blue Cross, 145s)
    # with room for the extraction that follows. FORMULARYONE_DEADLINE=0
    # restores unbounded behaviour.
    run_budget_s: float = float(os.getenv("FORMULARYONE_DEADLINE", "600"))
    # Held back from discovery so that parsing and writing the outputs always
    # happen. Finding the formulary and then dying before the CSV is written
    # is the one result worse than finding nothing.
    run_reserve_s: float = float(os.getenv("FORMULARYONE_RESERVE", "75"))

    # -- browser timing ---------------------------------------------------
    # 30s per navigation x 3 attempts meant one dead URL could cost 90s. Real
    # payer pages that are going to render at all render well inside 20s.
    browser_timeout_ms: int = int(os.getenv("FORMULARYONE_BROWSER_TIMEOUT_MS", "20000"))
    # `networkidle` is the single most expensive wait in the system and the
    # least informative: payer sites run analytics, chat widgets and ad
    # beacons that never go quiet, so this timeout was reached in full on
    # essentially every page load -- 6s x ~30 loads is three minutes of a
    # 150s budget spent waiting for silence that never comes.
    settle_idle_ms: int = int(os.getenv("FORMULARYONE_SETTLE_IDLE_MS", "1500"))
    settle_extra_ms: int = int(os.getenv("FORMULARYONE_SETTLE_EXTRA_MS", "250"))

    # -- candidate probing ------------------------------------------------
    probe_timeout: float = float(os.getenv("FORMULARYONE_PROBE_TIMEOUT", "8"))
    probe_workers: int = int(os.getenv("FORMULARYONE_PROBE_WORKERS", "8"))
    # Stop knocking once a CDN has clearly refused us and spend the remaining
    # budget on a channel that can still win (adapter, search, siblings).
    abort_on_botwall: bool = _env_bool("FORMULARYONE_ABORT_ON_BLOCK", True)

    # llm
    # OFF by default and opt-in only. The whole pipeline is deterministic:
    # navigation uses scored rules, layout inference uses measured geometry.
    # An LLM was only ever an optional refinement, and defaulting it to a
    # provider meant stray AWS credentials in the environment could silently
    # start billing calls. Set FORMULARYONE_LLM=bedrock|anthropic to opt in.
    llm_provider: str = os.getenv("FORMULARYONE_LLM", "none")  # none|bedrock|anthropic
    llm_model: str = os.getenv("FORMULARYONE_LLM_MODEL",
                               "us.anthropic.claude-sonnet-4-5-20250929-v1:0")
    llm_cheap_model: str = os.getenv("FORMULARYONE_LLM_CHEAP_MODEL",
                                     "us.anthropic.claude-haiku-4-5-20251001-v1:0")
    aws_region: Optional[str] = os.getenv("AWS_REGION")
    llm_max_calls: int = int(os.getenv("FORMULARYONE_LLM_MAX_CALLS", "500"))

    # normalization
    rxnorm_dir: Path = DATA_DIR / "rxnorm"
    rxnorm_api_base: str = "https://rxnav.nlm.nih.gov/REST"
    rxnorm_api_rps: float = float(os.getenv("FORMULARYONE_RXNAV_RPS", "15"))

    extra: Dict[str, Any] = field(default_factory=dict)

    def ensure_dirs(self) -> None:
        for path in (self.data_dir, self.cache_dir, self.docs_dir,
                     self.export_dir, self.rxnorm_dir):
            Path(path).mkdir(parents=True, exist_ok=True)


_SETTINGS: Optional[Settings] = None


def load_yaml(name: str) -> Dict[str, Any]:
    """Load a YAML file from config/ (returns {} when absent)."""
    path = CONFIG_DIR / name
    if not path.exists():
        return {}
    with open(path, "r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def get_settings(refresh: bool = False) -> Settings:
    global _SETTINGS
    if _SETTINGS is None or refresh:
        settings = Settings()
        overrides = load_yaml("settings.yaml")
        for key, value in (overrides or {}).items():
            if hasattr(settings, key) and os.getenv(f"FORMULARYONE_{key.upper()}") is None:
                current = getattr(settings, key)
                setattr(settings, key, Path(value) if isinstance(current, Path) else value)
        settings.ensure_dirs()
        _SETTINGS = settings
    return _SETTINGS
