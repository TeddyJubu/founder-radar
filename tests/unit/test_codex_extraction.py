"""The `codex` LLM_PROVIDER: extraction through the Codex CLI.

`CodexLLM` sits on the same seam as `AnthropicLLM` / `OpenAILLM` /
`HermesLLM`: a provider that cannot answer is `ProviderDown` (the pipeline
falls back to the heuristic), an answer that is not the agreed JSON is
`InvalidModelJSON`. The CodexRunner underneath is stubbed, so nothing here
spawns a real codex.
"""

from __future__ import annotations

import json

import pytest

from radar.agents.codex import CodexUnavailable
from radar.extract.llm import (
    CodexLLM,
    FallbackLLM,
    InvalidModelJSON,
    OpenAILLM,
    ProviderDown,
    build_llm,
)
from radar.extract.schema import llm_json_schema


class _StubRunner:
    """Stand-in for CodexRunner: records the call, serves a canned answer."""

    def __init__(self, result="{}"):
        self.result = result
        self.calls = []

    def run(self, prompt, *, schema=None, allow_tools=True):
        self.calls.append(
            {"prompt": prompt, "schema": schema, "allow_tools": allow_tools}
        )
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def _codex(result):
    return CodexLLM(runner=_StubRunner(result))


def test_codex_extraction_sends_schema_and_parses_json():
    llm = _codex('{"company_name": "Kelvin Bio"}')
    response = llm.complete(key="k", system="SYS", user="ARTICLE")

    assert response.payload == {"company_name": "Kelvin Bio"}
    assert response.model_id == "codex"
    call = llm._codex.calls[0]
    assert call["schema"] == llm_json_schema()
    assert call["allow_tools"] is False
    assert call["prompt"].startswith("SYS")
    assert call["prompt"].endswith("ARTICLE")


def test_codex_extraction_strips_fences_and_prose_around_json():
    llm = _codex('Here you go.\n```json\n{"ok": 1}\n```\nDone.')
    assert llm.complete(key="k", system="s", user="u").payload == {"ok": 1}


def test_codex_extraction_payload_survives_cache_roundtrip():
    llm = _codex(json.dumps({"ok": True}))
    payload = llm.complete(key="k", system="s", user="u").payload
    assert json.loads(json.dumps(payload)) == {"ok": True}


def test_codex_unavailable_is_provider_down():
    llm = _codex(CodexUnavailable("codex not on PATH"))
    with pytest.raises(ProviderDown):
        llm.complete(key="k", system="s", user="u")


def test_codex_prose_without_json_is_invalid_model_json():
    llm = _codex("I could not extract a record from this article.")
    with pytest.raises(InvalidModelJSON):
        llm.complete(key="k", system="s", user="u")


def test_codex_malformed_json_is_invalid_model_json():
    llm = _codex("{not json")
    with pytest.raises(InvalidModelJSON):
        llm.complete(key="k", system="s", user="u")


def _clear_llm_env(monkeypatch):
    for name in ("LLM_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY",
                 "LLM_MODEL", "LLM_BASE_URL"):
        monkeypatch.delenv(name, raising=False)


def test_build_llm_codex_provider(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "codex")
    _clear_llm_env(monkeypatch)
    llm = build_llm()
    assert isinstance(llm, CodexLLM)


def test_build_llm_codex_falls_back_to_configured_gateway(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "codex")
    monkeypatch.setenv("LLM_API_KEY", "k")
    monkeypatch.setenv("LLM_MODEL", "kilo-auto/free")
    monkeypatch.setenv("LLM_BASE_URL", "https://gw/v1")
    llm = build_llm()
    assert isinstance(llm, FallbackLLM)
    assert isinstance(llm.primary, CodexLLM)
    assert isinstance(llm.secondary, OpenAILLM)
    assert llm.secondary.model_id == "kilo-auto/free"


def test_build_llm_other_providers_untouched(monkeypatch):
    """Adding the codex provider must not disturb existing behaviour."""
    monkeypatch.setenv("LLM_PROVIDER", "hermes")
    _clear_llm_env(monkeypatch)
    from radar.extract.llm import HermesLLM
    assert isinstance(build_llm(), HermesLLM)

    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    monkeypatch.setenv("LLM_API_KEY", "sk-ant-x")
    from radar.extract.llm import AnthropicLLM
    assert isinstance(build_llm(), AnthropicLLM)


def test_codex_provider_name_is_case_insensitive(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "Codex")
    _clear_llm_env(monkeypatch)
    assert isinstance(build_llm(), CodexLLM)
