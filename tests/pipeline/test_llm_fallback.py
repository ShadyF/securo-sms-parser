"""LLM fallback contract (#15): rule miss parses through the provider chain,
records the verdict, stores a pending suggestion, and never writes to Securo
before approval. Stub LLM providers only; synthetic SMS bodies only."""

import json

import pytest
import redis
from fastapi.testclient import TestClient
from rq import Queue

import app.config
import app.pipeline.jobs
import app.pipeline.llm
import app.securo.mcp
from app.config import queue_name
from app.main import app as fastapi_app
from app.models import LlmParse, Message, Suggestion, Write
from helpers import forward_sms, run_one_job_cycle, serve_stub
from stubs.stub_llm import StubLlmState, make_stub_llm_app
from stubs.stub_mcp import StubState, make_stub_app

TOKEN = "synthetic-test-token"

# Synthetic SMS shapes; the repo is public, never real bank text.
BODY = "Payment of AED 42.50 to CAFE on 2026-12-01 received"

# A regex that yields a transaction for BODY, and one that misses it.
GOOD_REGEX = (
    r"Payment of (?P<currency>[A-Z]{3}) (?P<amount>[\d.]+) to (?P<payee>.+?)"
    r" on (?P<year>\d{4})-(?P<month>\d{2})-(?P<day>\d{2}) received"
)
MISSING_REGEX = r"Payment of (?P<currency>[A-Z]{3}) (?P<amount>[\d.]+) to (?P<payee>.+?) at"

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
        "proposed_regex": GOOD_REGEX,
    }
)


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
    thread, server, port = serve_stub(make_stub_app(state))
    monkeypatch.setenv("SECURO_MCP_URL", f"http://127.0.0.1:{port}/mcp")
    monkeypatch.setenv("SECURO_MCP_TOKEN", state.token)
    monkeypatch.setattr(app.pipeline.jobs, "JOB_RETRY_BACKOFF", 0)
    monkeypatch.setattr(app.securo.mcp, "MCP_TIMEOUT", 0.5)
    yield state
    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture
def stub_llm(monkeypatch):
    """Stub OpenAI-compatible provider; the only LLM provider configured."""
    state = StubLlmState()
    thread, server, port = serve_stub(make_stub_llm_app(state))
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


def test_rule_miss_stores_pending_suggestion_and_verdict(
    pipeline, redis_url, db_session, stub_mcp, stub_llm
):
    client, _ = pipeline
    stub_llm.responses = [PARSED_JSON]

    forward_sms(client, TOKEN, BODY)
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

    forward_sms(client, TOKEN, BODY)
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

    forward_sms(client, TOKEN, BODY)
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

    forward_sms(client, TOKEN, BODY)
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

    forward_sms(client, TOKEN, BODY)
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
    thread_a, server_a, port_a = serve_stub(make_stub_llm_app(state_a))
    state_b = StubLlmState()
    thread_b, server_b, port_b = serve_stub(make_stub_llm_app(state_b))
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
        forward_sms(client, TOKEN, BODY)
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
    thread, server, port = serve_stub(make_stub_llm_app(state))
    try:
        monkeypatch.setenv("LLM_SECURO_BASE_URL", f"http://127.0.0.1:{port}/v1")
        monkeypatch.setenv("LLM_SECURO_API_KEY", "synthetic-key")
        monkeypatch.setenv("LLM_SECURO_MODEL", "stub-model")
        monkeypatch.setenv("LLM_OPENROUTER_API_KEY", "")
        monkeypatch.setenv("LLM_OPENROUTER_MODEL", "some-model")
        for name in ("LLM_OPENAI_BASE_URL", "LLM_OPENAI_API_KEY", "LLM_OPENAI_MODEL"):
            monkeypatch.delenv(name, raising=False)

        client, _ = pipeline
        forward_sms(client, TOKEN, BODY)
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

    forward_sms(client, TOKEN, BODY)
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

    forward_sms(client, TOKEN, BODY)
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
    forward_sms(client, TOKEN, BODY)
    run_one_job_cycle(redis_url)

    parse = db_session.query(LlmParse).one()
    assert parse.attempts == 1
    assert "no LLM provider" in parse.last_error
    assert parse.status == "dead"
    assert parse.error_kind == "no_provider"
    assert db_session.query(Message).one().status == "unparsed"
    assert db_session.query(Suggestion).all() == []


# --- #19: notifications on the fallback path ---


@pytest.fixture
def pushes(monkeypatch, tmp_path):
    """Record every push to a file: the RQ worker forks a child per job, so
    an in-memory record never reaches the test. Returns a reader."""
    path = tmp_path / "pushes.jsonl"

    def record(title, body, priority, click):
        with open(path, "a") as fh:
            fh.write(json.dumps([title, body, priority, click]) + "\n")

    def read():
        if not path.exists():
            return []
        return [tuple(json.loads(line)) for line in path.read_text().splitlines()]

    monkeypatch.setattr(app.pipeline.notify, "push", record)
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://sms.example.lan")
    return read


def test_new_suggestion_fires_suggestion_waiting(
    pipeline, redis_url, db_session, stub_mcp, stub_llm, pushes
):
    client, _ = pipeline
    stub_llm.responses = [PARSED_JSON]

    forward_sms(client, TOKEN, BODY)
    run_one_job_cycle(redis_url)

    suggestion = db_session.query(Suggestion).one()
    assert pushes() == [
        (
            "Suggestion waiting · ALERTS-BANK",
            "New SMS format. Review the proposed rule.",
            "high",
            f"https://sms.example.lan/?item=s{suggestion.id}",
        )
    ]


def test_format_variation_fires_only_format_variation(
    pipeline, redis_url, db_session, stub_mcp, stub_llm, pushes
):
    client, _ = pipeline
    stub_llm.responses = [
        PARSED_JSON.replace('"verdict": "new"', '"verdict": "format_variation"')
    ]

    forward_sms(client, TOKEN, BODY)
    run_one_job_cycle(redis_url)

    suggestion = db_session.query(Suggestion).one()
    # One notification per item (#19): the variation sends only itself,
    # never the generic "suggestion waiting" alongside it.
    assert pushes() == [
        (
            "Format variation · ALERTS-BANK",
            "Known format, new wording. Review the proposed rule.",
            "default",
            f"https://sms.example.lan/?item=s{suggestion.id}",
        )
    ]


def test_unparseable_fires_unparsed_event(
    pipeline, redis_url, db_session, stub_mcp, stub_llm, pushes
):
    client, _ = pipeline
    stub_llm.responses = [
        PARSED_JSON.replace('"verdict": "new"', '"verdict": "unparseable"')
    ]

    forward_sms(client, TOKEN, BODY)
    run_one_job_cycle(redis_url)

    message = db_session.query(Message).one()
    assert message.status == "unparsed"
    assert pushes() == [
        (
            "Unparsed SMS · ALERTS-BANK",
            "No rule matched and the LLM could not parse it.",
            "default",
            f"https://sms.example.lan/?item=u{message.id}",
        )
    ]


def test_llm_exhaustion_fires_dead_letter_with_fixed_reason(
    pipeline, redis_url, db_session, stub_mcp, stub_llm, pushes
):
    client, _ = pipeline
    stub_llm.fail_times = 99

    forward_sms(client, TOKEN, BODY)
    run_one_job_cycle(redis_url)

    parse = db_session.query(LlmParse).one()
    letters = [p for p in pushes() if p[0].startswith("Dead letter")]
    assert len(letters) == 1
    title, body, priority, click = letters[0]
    assert priority == "high"
    # The reason is the fixed class of the stub's HTTP 500, never raw text.
    assert body == "LLM parse failed 4 of 4 times: HTTP 5xx."
    assert click == f"https://sms.example.lan/?item=p{parse.id}"
    assert parse.status == "dead"
    assert parse.error_kind == "other"


def test_no_provider_fires_dead_letter_did_not_run(
    pipeline, redis_url, db_session, stub_mcp, pushes
):
    client, _ = pipeline
    # No stub_llm fixture: no provider configured, one attempt, terminal.
    forward_sms(client, TOKEN, BODY)
    run_one_job_cycle(redis_url)

    parse = db_session.query(LlmParse).one()
    assert pushes() == [
        (
            "Dead letter · ALERTS-BANK",
            "LLM parse did not run: not configured.",
            "high",
            f"https://sms.example.lan/?item=p{parse.id}",
        )
    ]


def test_llm_auth_failure_dead_letters_immediately_and_fires_token(
    pipeline, redis_url, db_session, stub_mcp, stub_llm, pushes
):
    client, _ = pipeline
    stub_llm.responses = [PARSED_JSON]
    stub_mcp.auth_fail = True

    forward_sms(client, TOKEN, BODY)
    run_one_job_cycle(redis_url)

    # One attempt, terminal: the parse row dead-letters unparsed at once.
    message = db_session.query(Message).one()
    parse = db_session.query(LlmParse).one()
    assert message.status == "unparsed"
    assert parse.attempts == 1
    assert "MCP auth failed (401)" in parse.last_error
    assert parse.status == "dead"
    assert parse.error_kind == "auth"
    # A 401 sends only "Token expired", never a dead letter.
    fired = pushes()
    assert len([p for p in fired if p[0] == "Securo token expired"]) == 1
    assert not [p for p in fired if p[0].startswith("Dead letter")]


def test_normalize_failure_is_recorded_not_unhandled(
    pipeline, redis_url, db_session, stub_mcp, stub_llm, monkeypatch
):
    # A normalizer failure must land as a recorded parse failure (#Oracle 1),
    # never an unhandled raise that leaves the row without a kind.
    client, _ = pipeline
    stub_llm.responses = [PARSED_JSON]

    def boom(*args, **kwargs):
        raise ValueError("synthetic normalize failure")

    monkeypatch.setattr(app.pipeline.llm, "normalize_answer", boom)

    forward_sms(client, TOKEN, BODY)
    run_one_job_cycle(redis_url)

    parse = db_session.query(LlmParse).one()
    assert "synthetic normalize failure" in parse.last_error
    assert parse.error_kind == "other"
    # The raise exhausts the attempt budget: the row dead-letters with the
    # recorded kind instead of vanishing unhandled.
    assert parse.attempts == 4
    assert parse.status == "dead"


def test_a_regex_that_misses_its_sms_is_asked_again_once(
    pipeline, redis_url, db_session, stub_mcp, stub_llm
):
    # The first answer's regex misses the SMS; the retry hears why and fixes it.
    first = json.loads(PARSED_JSON)
    first["proposed_regex"] = MISSING_REGEX
    stub_llm.responses = [json.dumps(first), PARSED_JSON]

    client, _ = pipeline
    forward_sms(client, TOKEN, BODY)
    run_one_job_cycle(redis_url)

    assert len(stub_llm.calls) == 2
    prompt = stub_llm.calls[1]["messages"][1]["content"]
    assert MISSING_REGEX in prompt
    assert "does not match this SMS" in prompt
    assert db_session.query(Suggestion).one().proposed_regex == GOOD_REGEX


def test_a_retry_that_still_misses_keeps_the_first_regex(
    pipeline, redis_url, db_session, stub_mcp, stub_llm
):
    # Both answers miss: the suggestion keeps the first proposal, no third call.
    first = json.loads(PARSED_JSON)
    first["proposed_regex"] = MISSING_REGEX
    second = dict(first, proposed_regex=MISSING_REGEX + " again")
    stub_llm.responses = [json.dumps(first), json.dumps(second)]

    client, _ = pipeline
    forward_sms(client, TOKEN, BODY)
    run_one_job_cycle(redis_url)

    assert len(stub_llm.calls) == 2
    message = db_session.query(Message).one()
    assert message.status == "suggestion"
    assert db_session.query(Suggestion).one().proposed_regex == MISSING_REGEX
