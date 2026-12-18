"""LLM fallback contract (#15): rule miss parses through the provider chain,
records the verdict, stores a pending suggestion, and never writes to Securo
before approval. Stub LLM providers only; synthetic SMS bodies only."""

import json
import socket
import threading
import time

import pytest
import redis
import uvicorn
from fastapi.testclient import TestClient
from rq import Queue, Worker

import app.config
import app.jobs
import app.securo_mcp
from app.config import queue_name
from app.main import app as fastapi_app
from app.models import LlmParse, Message, Suggestion, Write
from stub_llm import StubLlmState, make_stub_llm_app
from stub_mcp import StubState, make_stub_app

TOKEN = "synthetic-test-token"

# Synthetic SMS shapes; the repo is public, never real bank text.
BODY = "Payment of AED 42.50 to CAFE on 2026-12-01 received"

PARSED_JSON = json.dumps(
    {
        "verdict": "new",
        "kind": "outflow",
        "amount": 42.5,
        "currency": "AED",
        "date": "2026-12-01",
        "payee": "CAFE",
        "category": "Groceries",
        "proposed_category": None,
        "account": "Main",
        "proposed_regex": r"Payment of .* on \d{4}-\d{2}-\d{2} received",
    }
)


def _serve(app) -> tuple[threading.Thread, uvicorn.Server, int]:
    """Run a stub app on a free loopback port; return thread, server, port."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    assert server.started, "stub server did not start"
    return thread, server, port


@pytest.fixture
def stub_mcp(monkeypatch):
    """Stub Securo MCP serving the category and account lists (#15 inputs)."""
    state = StubState()
    state.categories = [
        {"id": "cat-1", "name": "Groceries"},
        {"id": "cat-2", "name": "Transport"},
    ]
    state.accounts = [
        {"id": "acct-1", "name": "Main"},
        {"id": "acct-2", "name": "Savings"},
    ]
    thread, server, port = _serve(make_stub_app(state))
    monkeypatch.setenv("SECURO_MCP_URL", f"http://127.0.0.1:{port}/mcp")
    monkeypatch.setenv("SECURO_MCP_TOKEN", state.token)
    monkeypatch.setattr(app.jobs, "JOB_RETRY_BACKOFF", 0)
    monkeypatch.setattr(app.securo_mcp, "MCP_TIMEOUT", 0.5)
    yield state
    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture
def stub_llm(monkeypatch):
    """Stub OpenAI-compatible provider; the only LLM provider configured."""
    state = StubLlmState()
    thread, server, port = _serve(make_stub_llm_app(state))
    monkeypatch.setenv("LLM_OPENAI_BASE_URL", f"http://127.0.0.1:{port}/v1")
    monkeypatch.setenv("LLM_OPENAI_API_KEY", "synthetic-stub-key")
    monkeypatch.setenv("LLM_OPENAI_MODEL", "stub-model")
    # The other chain positions stay unconfigured in this fixture.
    for name in (
        "LLM_OPENROUTER_API_KEY",
        "LLM_OPENROUTER_MODEL",
        "LLM_SECURO_BASE_URL",
        "LLM_SECURO_API_KEY",
        "LLM_SECURO_MODEL",
    ):
        monkeypatch.delenv(name, raising=False)
    yield state
    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture
def pipeline(redis_url, monkeypatch, db_session, stub_mcp):
    """Ingest client and a drained queue; no rules, so every SMS misses."""
    monkeypatch.setenv("INGEST_API_TOKEN", TOKEN)
    monkeypatch.setenv("REDIS_URL", redis_url)
    q = Queue(queue_name(), connection=redis.Redis.from_url(redis_url))
    q.empty()
    yield TestClient(fastapi_app), q
    q.empty()


def run_one_job_cycle(redis_url: str) -> None:
    """One worker burst: processes every job currently queued, retries included."""
    connection = redis.Redis.from_url(redis_url)
    Worker([Queue(queue_name(), connection=connection)], connection=connection).work(
        burst=True
    )


def forward_sms(client: TestClient, body: str = BODY):
    return client.post(
        "/sms-transaction", json={"api_key": TOKEN, "sms_sender": "ALERTS-BANK", "sms": body}
    )


def test_rule_miss_stores_pending_suggestion_and_verdict(
    pipeline, redis_url, db_session, stub_mcp, stub_llm
):
    client, _ = pipeline
    stub_llm.responses = [PARSED_JSON]

    forward_sms(client)
    run_one_job_cycle(redis_url)

    # The message became a suggestion; nothing was written to Securo.
    message = db_session.query(Message).one()
    assert message.status == "suggestion"
    assert db_session.query(Write).all() == []
    creates = stub_mcp.calls_named("propose_create_transaction")
    assert creates == []

    # The parse row records the provider, the LLM output, and the verdict.
    parse = db_session.query(LlmParse).one()
    assert parse.provider == "openai"
    assert parse.verdict == "new"
    assert json.loads(json.dumps(parse.parsed))["amount"] == 42.5

    # The suggestion carries every field the inbox needs, pending approval.
    suggestion = db_session.query(Suggestion).one()
    assert suggestion.parse_id == parse.id
    assert suggestion.status == "pending"
    assert suggestion.decided_at is None
    assert suggestion.verdict == "new"
    assert "Payment of" in suggestion.proposed_regex
    assert suggestion.suggested_account_id == "acct-1"
    assert suggestion.suggested_type == "outflow"
    assert suggestion.suggested_category == "Groceries"

    # The fallback inputs came from the SMS, the sender's rules, and MCP.
    prompt = json.dumps(stub_llm.calls[0])
    assert BODY in prompt
    assert stub_mcp.calls_named("list_categories") == [{}]
    assert stub_mcp.calls_named("list_accounts") == [{}]


def test_declined_notice_is_skipped_without_write_or_suggestion(
    pipeline, redis_url, db_session, stub_mcp, stub_llm
):
    client, _ = pipeline
    stub_llm.responses = [
        json.dumps(
            {
                "verdict": "unparseable",
                "kind": "declined",
                "amount": None,
                "date": "2026-12-01",
                "category": None,
                "proposed_category": None,
                "account": None,
                "proposed_regex": None,
            }
        )
    ]

    forward_sms(client)
    run_one_job_cycle(redis_url)

    # Declined: labeled skipped, no suggestion, no rule, no Securo write.
    assert db_session.query(Message).one().status == "skipped_declined"
    assert db_session.query(Suggestion).all() == []
    assert db_session.query(Write).all() == []
    assert stub_mcp.calls_named("propose_create_transaction") == []


def test_refund_is_marked_as_a_negative_amount_write(
    pipeline, redis_url, db_session, stub_mcp, stub_llm
):
    client, _ = pipeline
    # The SMS shows the refund as a positive amount; the write must be negative.
    stub_llm.responses = [
        json.dumps(
            {
                "verdict": "new",
                "kind": "refund",
                "amount": 30.0,
                "currency": "AED",
                "date": "2026-12-02",
                "payee": "MERCHANT",
                "category": "Groceries",
                "proposed_category": None,
                "account": "Main",
                "proposed_regex": r"refunded .* on \d{4}-\d{2}-\d{2}",
            }
        )
    ]

    forward_sms(client)
    run_one_job_cycle(redis_url)

    parse = db_session.query(LlmParse).one()
    suggestion = db_session.query(Suggestion).one()
    assert suggestion.suggested_type == "refund"
    assert parse.parsed["amount"] == -30.0
    # Still nothing written before approval.
    assert db_session.query(Write).all() == []
    assert stub_mcp.calls_named("propose_create_transaction") == []


def test_no_category_fit_stores_empty_category_with_proposed_name(
    pipeline, redis_url, db_session, stub_mcp, stub_llm
):
    client, _ = pipeline
    stub_llm.responses = [
        json.dumps(
            {
                "verdict": "new",
                "kind": "outflow",
                "amount": 10.0,
                "currency": "AED",
                "date": "2026-12-03",
                "payee": "PETSHOP",
                "category": None,
                "proposed_category": "Pets",
                "account": None,
                "proposed_regex": r"paid .* to PETSHOP on \d{4}-\d{2}-\d{2}",
            }
        )
    ]

    forward_sms(client)
    run_one_job_cycle(redis_url)

    suggestion = db_session.query(Suggestion).one()
    # Nothing fits: the category stays empty, the proposed name rides in JSON.
    assert not suggestion.suggested_category
    assert suggestion.suggested_account_id is None
    parse = db_session.query(LlmParse).one()
    assert parse.parsed["proposed_category"] == "Pets"


def test_unparseable_sms_is_stored_and_never_suggested(
    pipeline, redis_url, db_session, stub_mcp, stub_llm
):
    client, _ = pipeline
    stub_llm.responses = [json.dumps({"verdict": "unparseable", "kind": "unparseable"})]

    forward_sms(client)
    run_one_job_cycle(redis_url)

    assert db_session.query(Message).one().status == "unparsed"
    assert db_session.query(Suggestion).all() == []
    assert db_session.query(Write).all() == []


def test_first_configured_provider_wins(
    pipeline, redis_url, db_session, stub_mcp, monkeypatch
):
    # Two stub providers configured: OpenRouter (first in the chain) and the
    # OpenAI-compatible one. The chain must pick the first configured.
    state_a = StubLlmState()
    state_a.responses = [PARSED_JSON]
    thread_a, server_a, port_a = _serve(make_stub_llm_app(state_a))
    state_b = StubLlmState()
    thread_b, server_b, port_b = _serve(make_stub_llm_app(state_b))
    try:
        # OpenRouter's base URL is fixed by spec; the test points it at the
        # stub via the module constant so no real provider is contacted.
        monkeypatch.setattr(
            app.config, "OPENROUTER_BASE_URL", f"http://127.0.0.1:{port_a}/v1"
        )
        monkeypatch.setenv("LLM_OPENROUTER_API_KEY", "synthetic-key-a")
        monkeypatch.setenv("LLM_OPENROUTER_MODEL", "stub-model-a")
        monkeypatch.setenv("LLM_OPENAI_BASE_URL", f"http://127.0.0.1:{port_b}/v1")
        monkeypatch.setenv("LLM_OPENAI_API_KEY", "synthetic-key-b")
        monkeypatch.setenv("LLM_OPENAI_MODEL", "stub-model-b")
        monkeypatch.delenv("LLM_SECURO_BASE_URL", raising=False)
        monkeypatch.delenv("LLM_SECURO_API_KEY", raising=False)
        monkeypatch.delenv("LLM_SECURO_MODEL", raising=False)

        client, _ = pipeline
        forward_sms(client)
        run_one_job_cycle(redis_url)

        assert db_session.query(LlmParse).one().provider == "openrouter"
        assert len(state_a.calls) == 1
        assert state_b.calls == []
    finally:
        server_a.should_exit = True
        thread_a.join(timeout=5)
        server_b.should_exit = True
        thread_b.join(timeout=5)


def test_unconfigured_providers_are_skipped(
    pipeline, redis_url, db_session, stub_mcp, monkeypatch
):
    # Only the Securo endpoint is configured; the chain must skip the two
    # positions before it. An empty env var counts as unconfigured.
    state = StubLlmState()
    state.responses = [PARSED_JSON]
    thread, server, port = _serve(make_stub_llm_app(state))
    try:
        monkeypatch.setenv("LLM_SECURO_BASE_URL", f"http://127.0.0.1:{port}/v1")
        monkeypatch.setenv("LLM_SECURO_API_KEY", "synthetic-key")
        monkeypatch.setenv("LLM_SECURO_MODEL", "stub-model")
        monkeypatch.setenv("LLM_OPENROUTER_API_KEY", "")
        monkeypatch.setenv("LLM_OPENROUTER_MODEL", "some-model")
        for name in ("LLM_OPENAI_BASE_URL", "LLM_OPENAI_API_KEY", "LLM_OPENAI_MODEL"):
            monkeypatch.delenv(name, raising=False)

        client, _ = pipeline
        forward_sms(client)
        run_one_job_cycle(redis_url)

        assert db_session.query(LlmParse).one().provider == "securo"
        assert len(state.calls) == 1
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def test_llm_failures_retry_three_times_then_dead_letter(
    pipeline, redis_url, db_session, stub_mcp, stub_llm
):
    client, _ = pipeline
    # Every attempt fails: one initial try plus three retries, then dead.
    stub_llm.fail_times = 99

    forward_sms(client)
    run_one_job_cycle(redis_url)

    parse = db_session.query(LlmParse).one()
    assert parse.attempts == 4
    assert parse.last_error
    assert db_session.query(Message).one().status == "unparsed"
    assert db_session.query(Suggestion).all() == []
    assert db_session.query(Write).all() == []


def test_llm_failure_succeeds_on_a_retry(
    pipeline, redis_url, db_session, stub_mcp, stub_llm
):
    client, _ = pipeline
    # The first three attempts fail; the fourth answers.
    stub_llm.fail_times = 3
    stub_llm.responses = [PARSED_JSON]

    forward_sms(client)
    run_one_job_cycle(redis_url)

    parse = db_session.query(LlmParse).one()
    assert parse.attempts == 4
    assert parse.verdict == "new"
    assert db_session.query(Suggestion).one().status == "pending"
    assert db_session.query(Message).one().status == "suggestion"


def test_no_provider_configured_dead_letters_without_retrying(
    pipeline, redis_url, db_session, stub_mcp, monkeypatch
):
    # Retries cannot fix a missing configuration: one attempt, then unparsed.
    for name in (
        "LLM_OPENROUTER_API_KEY",
        "LLM_OPENROUTER_MODEL",
        "LLM_OPENAI_BASE_URL",
        "LLM_OPENAI_API_KEY",
        "LLM_OPENAI_MODEL",
        "LLM_SECURO_BASE_URL",
        "LLM_SECURO_API_KEY",
        "LLM_SECURO_MODEL",
    ):
        monkeypatch.delenv(name, raising=False)

    client, _ = pipeline
    forward_sms(client)
    run_one_job_cycle(redis_url)

    parse = db_session.query(LlmParse).one()
    assert parse.attempts == 1
    assert "no LLM provider" in parse.last_error
    assert db_session.query(Message).one().status == "unparsed"
    assert db_session.query(Suggestion).all() == []
