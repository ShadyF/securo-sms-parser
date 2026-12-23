"""Thinking (reasoning effort) per LLM provider: config parsing and the
wire shape each provider expects. Stub LLM only; no real provider contact."""

import pytest

import app.config
import app.pipeline.llm
from helpers import serve_stub
from stubs.stub_llm import StubLlmState, make_stub_llm_app

MESSAGES = [{"role": "user", "content": "hi"}]


@pytest.fixture(autouse=True)
def _clear_llm_env(monkeypatch):
    for name in (
        "LLM_OPENROUTER_API_KEY",
        "LLM_OPENROUTER_MODEL",
        "LLM_OPENROUTER_THINKING",
        "LLM_OPENAI_BASE_URL",
        "LLM_OPENAI_API_KEY",
        "LLM_OPENAI_MODEL",
        "LLM_OPENAI_THINKING",
    ):
        monkeypatch.delenv(name, raising=False)


def _stub_provider(monkeypatch):
    """One stub server; returns (state, thread, server) with a provider dict."""
    state = StubLlmState()
    state.responses = ['{"ok": true}']
    thread, server, port = serve_stub(make_stub_llm_app(state))
    return state, thread, server, port


def test_unset_thinking_sends_no_field(monkeypatch):
    state, thread, server, port = _stub_provider(monkeypatch)
    try:
        monkeypatch.setenv("LLM_OPENAI_BASE_URL", f"http://127.0.0.1:{port}/v1")
        monkeypatch.setenv("LLM_OPENAI_API_KEY", "synthetic-key")
        monkeypatch.setenv("LLM_OPENAI_MODEL", "stub-model")
        provider = app.config.llm_providers()[0]
        assert provider["thinking"] is None
        app.pipeline.llm.chat(provider, MESSAGES)
        assert "reasoning_effort" not in state.calls[0]
        assert "reasoning" not in state.calls[0]
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def test_openai_thinking_sends_reasoning_effort(monkeypatch):
    state, thread, server, port = _stub_provider(monkeypatch)
    try:
        monkeypatch.setenv("LLM_OPENAI_BASE_URL", f"http://127.0.0.1:{port}/v1")
        monkeypatch.setenv("LLM_OPENAI_API_KEY", "synthetic-key")
        monkeypatch.setenv("LLM_OPENAI_MODEL", "stub-model")
        monkeypatch.setenv("LLM_OPENAI_THINKING", "High")
        provider = app.config.llm_providers()[0]
        assert provider["thinking"] == "high"
        app.pipeline.llm.chat(provider, MESSAGES)
        assert state.calls[0]["reasoning_effort"] == "high"
        assert "reasoning" not in state.calls[0]
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def test_openrouter_thinking_sends_nested_reasoning(monkeypatch):
    state, thread, server, port = _stub_provider(monkeypatch)
    try:
        monkeypatch.setattr(
            app.config, "OPENROUTER_BASE_URL", f"http://127.0.0.1:{port}/v1"
        )
        monkeypatch.setenv("LLM_OPENROUTER_API_KEY", "synthetic-key")
        monkeypatch.setenv("LLM_OPENROUTER_MODEL", "stub-model")
        monkeypatch.setenv("LLM_OPENROUTER_THINKING", "none")
        provider = app.config.llm_providers()[0]
        assert provider["thinking"] == "none"
        app.pipeline.llm.chat(provider, MESSAGES)
        assert state.calls[0]["reasoning"] == {"effort": "none"}
        assert "reasoning_effort" not in state.calls[0]
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def test_invalid_thinking_value_raises(monkeypatch):
    monkeypatch.setenv("LLM_OPENAI_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("LLM_OPENAI_API_KEY", "synthetic-key")
    monkeypatch.setenv("LLM_OPENAI_MODEL", "stub-model")
    monkeypatch.setenv("LLM_OPENAI_THINKING", "deep")
    with pytest.raises(ValueError, match="LLM_OPENAI_THINKING"):
        app.config.llm_providers()


def test_invalid_thinking_for_unconfigured_provider_is_ignored(monkeypatch):
    # A stray value for a provider with no key/model must not break the chain.
    monkeypatch.setenv("LLM_OPENROUTER_THINKING", "deep")
    monkeypatch.setenv("LLM_OPENAI_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("LLM_OPENAI_API_KEY", "synthetic-key")
    monkeypatch.setenv("LLM_OPENAI_MODEL", "stub-model")
    assert [p["name"] for p in app.config.llm_providers()] == ["openai"]
