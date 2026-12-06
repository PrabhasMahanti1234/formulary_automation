"""Self-healing seeds: remember what worked, forget what died.

A hand-curated seed URL is a snapshot of a payer's site on the day someone
wrote it down. Payer sites restructure every plan year, so a static seed list
degrades monotonically -- in the ZIP-10001 validation *every* seed of 36 payers
returned 404/403/406/timeout.

This store closes the loop instead of asking a human to re-curate:

  * whenever a candidate verifies, the page it was found on is recorded as a
    working entry point and is tried FIRST next time;
  * a seed that 404s three times is marked dead and is never tried again.

It is deliberately a tiny JSON file, not a table: it must be readable,
hand-editable and diffable, and it must survive being deleted (the system then
simply relearns).
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..config import CONFIG_DIR, Settings, get_settings

DEFAULT_STORE_FILE = "learned_seeds.json"

# How many learned seeds we keep per payer. Beyond a dozen the tail is stale
# variants of the same page and just costs fetches.
MAX_SEEDS_PER_PAYER = 12
# Misses before a seed is considered dead. Three tolerates a transient outage
# or a deploy window without keeping a genuinely removed page forever.
STRIKES_TO_DEATH = 3


def _norm(url: str) -> str:
    """Dedupe key. Deliberately local (not crawler.normalize_url) so the store
    has no import-time dependency on the crawler."""
    value = (url or "").strip()
    if not value:
        return ""
    value = value.split("#", 1)[0]
    return value.rstrip("/").lower() or value.lower()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class SeedStore:
    """A JSON-backed record of which entry points work for which payer.

    Thread-safe, and safe against a corrupt or absent file: any read failure
    degrades to an empty store rather than taking discovery down with it.
    Writes are atomic (temp file + replace) so a crash mid-write cannot leave
    a half-written file behind.
    """

    def __init__(self, path: Optional[Path] = None,
                 max_seeds: int = MAX_SEEDS_PER_PAYER,
                 strikes: int = STRIKES_TO_DEATH,
                 autosave: bool = True) -> None:
        self.path = Path(path) if path else (Path(CONFIG_DIR) / DEFAULT_STORE_FILE)
        self.max_seeds = max(1, int(max_seeds))
        self.strikes = max(1, int(strikes))
        self.autosave = autosave
        self._lock = threading.RLock()
        self._data: Dict[str, Any] = {"version": 1, "payers": {}}
        self.load()

    # -- persistence ---------------------------------------------------------
    def load(self) -> "SeedStore":
        """(Re)read the file. A missing or corrupt file is an empty store."""
        raw: Any = None
        try:
            if self.path.exists():
                raw = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            raw = None
        payers: Dict[str, Any] = {}
        if isinstance(raw, dict):
            candidate = raw.get("payers")
            # Tolerate a hand-written flat mapping: {"humana": ["url", ...]}
            if not isinstance(candidate, dict):
                candidate = {k: v for k, v in raw.items() if k != "version"}
            for payer_id, entry in (candidate or {}).items():
                payers[str(payer_id)] = self._coerce_entry(entry)
        with self._lock:
            self._data = {"version": 1, "payers": payers}
        return self

    @staticmethod
    def _coerce_entry(entry: Any) -> Dict[str, Any]:
        seeds: List[str] = []
        failures: Dict[str, int] = {}
        updated: Optional[str] = None
        if isinstance(entry, list):
            seeds = [str(u) for u in entry if isinstance(u, str)]
        elif isinstance(entry, dict):
            seeds = [str(u) for u in (entry.get("seeds") or []) if isinstance(u, str)]
            raw_failures = entry.get("failures") or {}
            if isinstance(raw_failures, dict):
                for url, count in raw_failures.items():
                    try:
                        failures[_norm(str(url))] = int(count)
                    except Exception:
                        continue
            updated = entry.get("updated_at") if isinstance(
                entry.get("updated_at"), str) else None
        deduped: List[str] = []
        seen = set()
        for url in seeds:
            key = _norm(url)
            if key and key not in seen:
                seen.add(key)
                deduped.append(url)
        return {"seeds": deduped, "failures": failures, "updated_at": updated}

    def save(self) -> None:
        """Atomically write the store. Never raises (a read-only config dir
        must degrade to 'we do not learn', not to a failed discovery run)."""
        with self._lock:
            payload = json.dumps(self._data, indent=2, sort_keys=True) + "\n"
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=str(self.path.parent),
                                       prefix=".learned_seeds.", suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(payload)
                os.replace(tmp, self.path)
            except Exception:
                try:
                    os.unlink(tmp)
                except Exception:
                    pass
                raise
        except Exception:
            pass

    # -- internals -----------------------------------------------------------
    def _entry(self, payer_id: str) -> Dict[str, Any]:
        payers = self._data.setdefault("payers", {})
        entry = payers.get(payer_id)
        if not isinstance(entry, dict):
            entry = {"seeds": [], "failures": {}, "updated_at": None}
            payers[payer_id] = entry
        entry.setdefault("seeds", [])
        entry.setdefault("failures", {})
        return entry

    def _flush(self) -> None:
        if self.autosave:
            self.save()

    # -- API -----------------------------------------------------------------
    def get(self, payer_id: str) -> List[str]:
        """Learned seeds for a payer, most recently successful first.

        Dead URLs are filtered out here so no caller has to remember to ask.
        """
        if not payer_id:
            return []
        with self._lock:
            entry = self._data.get("payers", {}).get(payer_id)
            if not isinstance(entry, dict):
                return []
            failures = entry.get("failures") or {}
            return [url for url in (entry.get("seeds") or [])
                    if int(failures.get(_norm(url), 0)) < self.strikes]

    def record_success(self, payer_id: str, url: str) -> None:
        """Remember a page that led to a verified document.

        Most-recent-first: a re-confirmed URL moves back to the front, so the
        list self-orders by "what is working right now" without timestamps.
        """
        key = _norm(url)
        if not payer_id or not key:
            return
        with self._lock:
            entry = self._entry(payer_id)
            entry["seeds"] = [u for u in entry["seeds"] if _norm(u) != key]
            entry["seeds"].insert(0, url)
            del entry["seeds"][self.max_seeds:]
            # A success clears the strike record: the page is alive again.
            entry["failures"].pop(key, None)
            entry["updated_at"] = _now()
        self._flush()

    def record_failure(self, payer_id: str, url: str) -> None:
        """Count a 404/410 against a seed; three strikes and it is dead."""
        key = _norm(url)
        if not payer_id or not key:
            return
        with self._lock:
            entry = self._entry(payer_id)
            count = int(entry["failures"].get(key, 0)) + 1
            entry["failures"][key] = count
            if count >= self.strikes:
                # Drop it from the learned list too, so `get` stays clean even
                # for a store loaded by an older version of this code.
                entry["seeds"] = [u for u in entry["seeds"] if _norm(u) != key]
            entry["updated_at"] = _now()
        self._flush()

    def is_dead(self, payer_id: str, url: str) -> bool:
        """True once a seed has missed `strikes` times."""
        key = _norm(url)
        if not payer_id or not key:
            return False
        with self._lock:
            entry = self._data.get("payers", {}).get(payer_id)
            if not isinstance(entry, dict):
                return False
            return int((entry.get("failures") or {}).get(key, 0)) >= self.strikes

    def failure_count(self, payer_id: str, url: str) -> int:
        with self._lock:
            entry = self._data.get("payers", {}).get(payer_id)
            if not isinstance(entry, dict):
                return 0
            return int((entry.get("failures") or {}).get(_norm(url), 0))

    def payers(self) -> List[str]:
        with self._lock:
            return sorted(self._data.get("payers", {}))


_STORE: Optional[SeedStore] = None
_STORE_LOCK = threading.Lock()


def store_path_for(settings: Optional[Settings] = None) -> Path:
    settings = settings or get_settings()
    configured = getattr(settings, "seed_store_path", None)
    return Path(configured) if configured else (Path(CONFIG_DIR) / DEFAULT_STORE_FILE)


def get_seed_store(path: Optional[Path] = None,
                   settings: Optional[Settings] = None,
                   refresh: bool = False) -> SeedStore:
    """Process-wide store, so every resolver in a run learns from the others.

    A settings object whose `seed_store_path` differs from the default gets its
    own instance rather than the shared one -- that is what keeps a test (or a
    second tenant) from writing into the repo's committed store.
    """
    global _STORE
    if path is not None:
        return SeedStore(path)
    resolved = store_path_for(settings)
    if settings is not None and resolved != store_path_for(None):
        return SeedStore(resolved)
    with _STORE_LOCK:
        if _STORE is None or refresh:
            _STORE = SeedStore(resolved)
        return _STORE
