"""Recorded navigation paths, so the LLM is needed once per payer -- not once per run.

Exploration is the expensive part: a dozen snapshots, a dozen model calls, and
a browser sitting open while a payer site decides whether to render. But a
payer's site shape changes on the order of months, and the *user's* input (ZIP,
plan year) changes every run. So the first successful exploration is written
down as a `NavRecipe` with the user-supplied values replaced by ``{zip}`` /
``{year}`` placeholders; every later run replays it with no model in the loop
and falls back to exploring only when the replay stops matching the site.

The success/failure counters are the drift signal: a recipe whose failures
start climbing is a payer whose site was redesigned.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from pydantic import BaseModel, Field

from ..config import CONFIG_DIR
from .browser_session import Action

DEFAULT_RECIPE_DIR = CONFIG_DIR / "recipes"

# Steps carry a human-readable target hint in `reason` ("button \"Find Drug
# Guide\" -- submit the drug guide form") so a replay can re-find the element
# when the recorded CSS selector no longer resolves.
_HINT_RE = re.compile(r'^\s*(\w+)\s+"(.*?)"')


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def describe_target(role: str, name: str, why: str = "") -> str:
    """Build the `reason` string that `step_hint` can read back."""
    name = re.sub(r"\s+", " ", (name or "")).strip()[:80]
    head = f'{role or "element"} "{name}"'
    return f"{head} -- {why}" if why else head


def step_hint(action: Action) -> Tuple[Optional[str], Optional[str]]:
    """Recover ``(role, name)`` from a recorded step's reason, if present."""
    match = _HINT_RE.match(action.reason or "")
    if not match:
        return None, None
    return match.group(1).lower(), match.group(2)


def parameterise(action: Action, context: Dict[str, str]) -> Action:
    """Replace literal user input with ``{key}`` placeholders.

    A recipe recorded for ZIP 10001 must replay for 33101, so the recorded step
    stores ``{zip}`` and `Action.render` puts the new value back at replay time.
    Longest values first, so a context of ``{"zip": "10001", "year": "2026"}``
    never mangles a value that contains another.
    """
    value = action.value
    if not value:
        return action.model_copy()
    for key, raw in sorted((context or {}).items(),
                           key=lambda kv: -len(str(kv[1] or ""))):
        literal = str(raw or "")
        if len(literal) < 2:
            continue
        # Substitute only outside placeholders already inserted, so a second
        # context value can never rewrite the inside of "{zip}".
        parts = re.split(r"(\{[a-z_][a-z0-9_]*\})", value)
        for i, part in enumerate(parts):
            if part.startswith("{") and part.endswith("}"):
                continue
            if literal in part:
                parts[i] = part.replace(literal, "{" + key + "}")
            elif literal.lower() in part.lower():
                start = part.lower().index(literal.lower())
                parts[i] = part[:start] + "{" + key + "}" + part[start + len(literal):]
        value = "".join(parts)
    return action.model_copy(update={"value": value})


class NavRecipe(BaseModel):
    payer_id: str
    goal: str
    start_url: str
    steps: List[Action] = Field(default_factory=list)
    created_at: str = Field(default_factory=utc_now)
    last_success: Optional[str] = None
    success_count: int = 0
    failure_count: int = 0
    notes: Optional[str] = None

    @property
    def reliability(self) -> float:
        total = self.success_count + self.failure_count
        return 1.0 if total == 0 else self.success_count / total

    def rendered_steps(self, context: Dict[str, str]) -> List[Action]:
        return [step.render(context or {}) for step in self.steps]

    def summary(self) -> str:
        return (f"{self.payer_id}/{self.goal}: {len(self.steps)} step(s) from "
                f"{self.start_url} (ok={self.success_count} fail={self.failure_count})")


class RecipeStore:
    """One JSON file per (payer, goal), under ``config/recipes/`` by default."""

    def __init__(self, directory: Optional[Path] = None):
        self.directory = Path(directory or DEFAULT_RECIPE_DIR)
        self.directory.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _slug(value: str) -> str:
        slug = re.sub(r"[^a-z0-9]+", "-", (value or "").strip().lower()).strip("-")
        return slug or "unknown"

    def path_for(self, payer_id: str, goal: str) -> Path:
        return self.directory / f"{self._slug(payer_id)}__{self._slug(goal)}.json"

    def load(self, payer_id: str, goal: str) -> Optional[NavRecipe]:
        path = self.path_for(payer_id, goal)
        if not path.exists():
            return None
        try:
            return NavRecipe.model_validate_json(path.read_text(encoding="utf-8"))
        except Exception:
            # A corrupt or outdated recipe must never break a run; exploring
            # again is always a valid answer.
            return None

    def save(self, recipe: NavRecipe) -> Path:
        path = self.path_for(recipe.payer_id, recipe.goal)
        payload = json.loads(recipe.model_dump_json())
        path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        return path

    def record_outcome(self, recipe: NavRecipe, success: bool) -> None:
        if success:
            recipe.success_count += 1
            recipe.last_success = utc_now()
        else:
            recipe.failure_count += 1
        self.save(recipe)

    def delete(self, payer_id: str, goal: str) -> bool:
        path = self.path_for(payer_id, goal)
        if path.exists():
            path.unlink()
            return True
        return False

    def list_recipes(self) -> List[NavRecipe]:
        out: List[NavRecipe] = []
        for path in sorted(self.directory.glob("*.json")):
            try:
                out.append(NavRecipe.model_validate_json(path.read_text(encoding="utf-8")))
            except Exception:
                continue
        return out
