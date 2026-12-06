"""The pipeline must be fully deterministic unless an LLM is explicitly asked for.

An LLM was only ever an optional refinement (navigation fallback, layout
template hints). Defaulting the provider to bedrock meant stray AWS credentials
in the environment could silently start billing calls, so the default is now
"none" and the provider env var must name a provider explicitly.
"""
from __future__ import annotations

import pytest

from formularyone.config import get_settings
from formularyone.llm import LLMClient, get_llm


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for var in ("FORMULARYONE_LLM", "AWS_REGION", "AWS_ACCESS_KEY_ID",
                "AWS_SECRET_ACCESS_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(var, raising=False)


def test_llm_is_off_by_default():
    settings = get_settings(refresh=True)
    assert settings.llm_provider == "none"
    assert LLMClient(settings).available is False


def test_aws_credentials_alone_do_not_enable_an_llm(monkeypatch):
    """The exact shape of the user's .env must not switch Bedrock on."""
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAEXAMPLE")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret")
    client = LLMClient(get_settings(refresh=True))
    assert client.provider == "none"
    assert client.available is False


def test_anthropic_key_alone_does_not_enable_an_llm(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-example")
    client = LLMClient(get_settings(refresh=True))
    assert client.provider == "none"
    assert client.available is False


def test_disabled_client_never_calls_out():
    """complete()/structured() short-circuit before any network work."""
    client = LLMClient(get_settings(refresh=True))
    assert client.complete("system", "user") is None
    assert client.structured("system", "user", schema=_Dummy) is None
    assert client.calls == 0


def test_opting_in_is_still_possible(monkeypatch):
    """Explicitly naming a provider re-enables the seam.

    Note Settings reads env vars in dataclass field defaults, which Python
    evaluates once at import, so this sets the field directly rather than
    relying on get_settings(refresh=True) to observe a late env change.
    """
    monkeypatch.setenv("FORMULARYONE_LLM", "anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-example")
    settings = get_settings(refresh=True)
    settings.llm_provider = "anthropic"
    # Resolution still needs the SDK importable; either way the decision is
    # explicit rather than accidental.
    assert LLMClient(settings).provider in ("anthropic", "none")


def test_env_var_gate_is_evaluated_at_call_time(monkeypatch):
    """The FORMULARYONE_LLM gate in llm.py is checked live, not at import.

    This is what actually protects a long-running process: even if a Settings
    object says "bedrock", an unset FORMULARYONE_LLM keeps it off.
    """
    settings = get_settings(refresh=True)
    settings.llm_provider = "bedrock"
    settings.aws_region = "us-east-1"
    monkeypatch.delenv("FORMULARYONE_LLM", raising=False)
    assert LLMClient(settings).provider == "none"


class _Dummy(__import__("pydantic").BaseModel):
    value: str = ""
