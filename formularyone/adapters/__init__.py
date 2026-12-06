"""Payer API adapters.

Importing this package registers the adapters that are not already wired into
`base._load_builtins()`, so `get_adapter("aetna", ...)` finds one however the
caller got here -- importing any submodule (`formularyone.adapters.base`
included) runs this file first. Each module registers itself via `@register`.
"""
from __future__ import annotations

from . import aetna  # noqa: F401  (registers itself)
