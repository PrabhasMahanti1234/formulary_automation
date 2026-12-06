"""Optional LLM access with a hard call budget, disk cache and graceful no-op.

The pipeline is deterministic first: every stage that can use an LLM must also
work without one. When no provider is configured, `LLMClient.available` is
False and callers fall back to heuristics.

Providers: bedrock (boto3 Converse), anthropic (SDK), none.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from pathlib import Path
from typing import Any, Dict, Optional, Type, TypeVar

from pydantic import BaseModel

from .config import Settings, get_settings

T = TypeVar("T", bound=BaseModel)


class LLMBudgetExceeded(RuntimeError):
    pass


def _extract_json(text: str) -> Optional[Any]:
    text = (text or "").strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fence:
        text = fence.group(1).strip()
    start = min([i for i in (text.find("{"), text.find("[")) if i >= 0], default=-1)
    if start < 0:
        return None
    for end in range(len(text), start, -1):
        chunk = text[start:end]
        try:
            return json.loads(chunk)
        except Exception:
            continue
    return None


class LLMClient:
    def __init__(self, settings: Optional[Settings] = None):
        self.s = settings or get_settings()
        self.calls = 0
        self._lock = threading.Lock()
        self.cache_dir = Path(self.s.data_dir) / "llm_cache"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.provider = self._resolve_provider()

    def _resolve_provider(self) -> str:
        want = (self.s.llm_provider or "none").lower()
        if want == "none":
            return "none"
        # Belt and braces: an LLM is only ever used when the operator names a
        # provider explicitly. Credentials sitting in the environment (an .env
        # with AWS_REGION, say) must never be enough to turn it on by itself.
        if not os.getenv("FORMULARYONE_LLM"):
            return "none"
        if want == "bedrock":
            if not self.s.aws_region:
                return "none"
            try:
                import boto3  # noqa: F401
                return "bedrock"
            except Exception:
                return "none"
        if want == "anthropic":
            if not os.getenv("ANTHROPIC_API_KEY"):
                return "none"
            try:
                import anthropic  # noqa: F401
                return "anthropic"
            except Exception:
                return "none"
        return "none"

    @property
    def available(self) -> bool:
        return self.provider != "none"

    # -- raw completion ------------------------------------------------------
    def complete(self, system: str, user: str, model: Optional[str] = None,
                 max_tokens: int = 4096, temperature: float = 0.0,
                 use_cache: bool = True) -> Optional[str]:
        if not self.available:
            return None
        model = model or self.s.llm_model
        key = hashlib.sha256(f"{model}|{system}|{user}|{max_tokens}".encode()).hexdigest()
        cache_file = self.cache_dir / f"{key}.txt"
        if use_cache and cache_file.exists():
            return cache_file.read_text(encoding="utf-8")
        with self._lock:
            if self.calls >= self.s.llm_max_calls:
                raise LLMBudgetExceeded(
                    f"LLM call budget of {self.s.llm_max_calls} exhausted")
            self.calls += 1
        try:
            text = (self._bedrock(system, user, model, max_tokens, temperature)
                    if self.provider == "bedrock"
                    else self._anthropic(system, user, model, max_tokens, temperature))
        except LLMBudgetExceeded:
            raise
        except Exception:
            return None
        if text and use_cache:
            cache_file.write_text(text, encoding="utf-8")
        return text

    def _bedrock(self, system: str, user: str, model: str, max_tokens: int,
                 temperature: float) -> str:
        import boto3
        client = getattr(self, "_bedrock_client", None)
        if client is None:
            client = boto3.client("bedrock-runtime", region_name=self.s.aws_region)
            self._bedrock_client = client
        resp = client.converse(
            modelId=model,
            messages=[{"role": "user", "content": [{"text": user}]}],
            system=[{"text": system}],
            inferenceConfig={"maxTokens": max_tokens, "temperature": temperature},
        )
        return "".join(part.get("text", "")
                       for part in resp["output"]["message"]["content"])

    def _anthropic(self, system: str, user: str, model: str, max_tokens: int,
                   temperature: float) -> str:
        import anthropic
        client = getattr(self, "_anthropic_client", None)
        if client is None:
            client = anthropic.Anthropic()
            self._anthropic_client = client
        msg = client.messages.create(
            model=model, max_tokens=max_tokens, temperature=temperature,
            system=system, messages=[{"role": "user", "content": user}])
        return "".join(block.text for block in msg.content if block.type == "text")

    # -- structured ----------------------------------------------------------
    def structured(self, system: str, user: str, schema: Type[T],
                   model: Optional[str] = None, max_tokens: int = 4096) -> Optional[T]:
        if not self.available:
            return None
        schema_json = json.dumps(schema.model_json_schema(), indent=2)[:6000]
        sys_prompt = (
            f"{system}\n\nReturn ONLY a single JSON object conforming to this JSON "
            f"Schema. No prose, no markdown fence.\n\nSCHEMA:\n{schema_json}")
        for attempt in range(2):
            text = self.complete(sys_prompt, user, model=model, max_tokens=max_tokens,
                                 use_cache=(attempt == 0))
            if not text:
                return None
            payload = _extract_json(text)
            if payload is None:
                continue
            try:
                return schema.model_validate(payload)
            except Exception:
                continue
        return None


_CLIENT: Optional[LLMClient] = None


def get_llm(refresh: bool = False) -> LLMClient:
    global _CLIENT
    if _CLIENT is None or refresh:
        _CLIENT = LLMClient()
    return _CLIENT
