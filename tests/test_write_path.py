"""Write-path contract: Securo creation through the stub MCP, retries,
dead-lettering, auth short-circuit, and adopt-after-timeout."""

import json

import pytest
import redis
from fastapi.testclient import TestClient
from rq import Queue

import app.jobs
import app.securo_mcp
from app.config import queue_name
from app.main import app as fastapi_app
from app.models import Message, Rule, Write
from helpers import forward_sms, run_one_job_cycle, serve_stub
from stub_mcp import StubState, make_stub_app

TOKEN = "synthetic-test-token"

# Synthetic SMS shape; the repo is public, never real bank text.
REGEX = r"charged for (?P<currency>\w{3}) (?P<amount>[\d.]+) at (?P<payee>.+) on (?P<day>\d{2})-(?P<month>\d{2})-(?P<year>\d{2,4})"
BODY = "Your card ending 1234 was charged for USD 500.00 at CAFE on 15-06-26"


@pytest.fixture
def stub_mcp(monkeypatch):
    """Stub MCP server on a loopback port; the app env points at it."""
    state = StubState()
    thread, server, port = serve_stub(make_stub_app(state))

    monkeypatch.setenv("SECURO_MCP_URL", f"http://127.0.0.1:{port}/mcp")
    monkeypatch.setenv("SECURO_MCP_TOKEN", state.token)
    # Keep retries immediate and client timeouts short inside tests.
    monkeypatch.setattr(app.jobs, "JOB_RETRY_BACKOFF", 0)
    monkeypatch.setattr(app.securo_mcp, "MCP_TIMEOUT", 0.5)
    yield state
    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture
def pipeline(redis_url, monkeypatch, db_session, stub_mcp):
    """Ingest client, a drained queue, and one rule for ALERTS-BANK."""
    monkeypatch.setenv("INGEST_API_TOKEN", TOKEN)
    monkeypatch.setenv("REDIS_URL", redis_url)
    q = Queue(queue_name(), connection=redis.Redis.from_url(redis_url))
    q.empty()
    db_session.add(
        Rule(
            sender="ALERTS-BANK",
            position=1,
            regex=REGEX,
            type="outflow",
            account_id="acct-1",
        )
    )
    db_session.commit()
    yield TestClient(fastapi_app), q
    q.empty()


def test_accepted_sms_is_written_through_mcp(pipeline, redis_url, db_session, stub_mcp):
    client, _ = pipeline

    response = forward_sms(client, TOKEN, BODY)
    assert response.status_code == 202

    run_one_job_cycle(redis_url)

    # The transaction was created through the Securo MCP with the mapped
    # fields: amount as captured, debit/credit type, payee as fallback label.
    creates = stub_mcp.calls_named("propose_create_transaction")
    assert len(creates) == 1
    payload = creates[0]
    assert payload["description"] == "CAFE"
    assert payload["amount"] == 500.0
    assert payload["type"] == "debit"
    assert payload["account_id"] == "acct-1"
    assert payload["date"] == "2026-06-15"
    assert payload["apply"] is True
    assert payload["currency"] == "USD"
    # The rule carries no category: the create sends none (#18).
    assert "category_id" not in payload

    # Missing payee: created, then linked to the transaction.
    assert stub_mcp.calls_named("propose_create_payee") == [
        {"name": "CAFE", "apply": True}
    ]
    assert stub_mcp.calls_named("propose_update_transaction") == [
        {"transaction_id": "txn-1", "payee_id": "payee-1", "apply": True}
    ]

    # The write row records the Securo id; the message is written.
    write = db_session.query(Write).one()
    assert write.status == "succeeded"
    assert write.securo_transaction_id == "txn-1"
    assert db_session.query(Message).one().status == "written"


def test_no_matching_rule_writes_nothing(pipeline, redis_url, db_session, stub_mcp):
    client, _ = pipeline

    forward_sms(client, TOKEN, "synthetic unrelated alert")
    run_one_job_cycle(redis_url)

    # Rule miss falls through to the LLM fallback (#15); with no provider
    # configured the message dead-letters unparsed — never written.
    assert stub_mcp.calls == []
    assert db_session.query(Message).one().status == "unparsed"


def test_write_failures_retry_three_times_then_succeed(pipeline, redis_url, db_session, stub_mcp):
    client, _ = pipeline
    # The first three attempts hit server errors; the fourth succeeds.
    stub_mcp.fail_create_times = 3

    forward_sms(client, TOKEN, BODY)
    run_one_job_cycle(redis_url)

    write = db_session.query(Write).one()
    assert write.status == "succeeded"
    assert write.attempts == 4
    assert len(stub_mcp.calls_named("propose_create_transaction")) == 4


def test_write_failure_exhausts_retries_and_marks_dead(
    pipeline, redis_url, db_session, stub_mcp
):
    client, _ = pipeline
    # Every attempt fails: one initial try plus three retries, then dead.
    stub_mcp.fail_create_times = 99

    forward_sms(client, TOKEN, BODY)
    run_one_job_cycle(redis_url)

    write = db_session.query(Write).one()
    assert write.status == "dead"
    assert write.attempts == 4
    assert write.last_error
    assert len(stub_mcp.calls_named("propose_create_transaction")) == 4


def test_auth_failure_dead_letters_immediately(pipeline, redis_url, db_session, stub_mcp):
    client, _ = pipeline
    # An expired JWT cannot be fixed by retrying: one attempt, then dead.
    stub_mcp.auth_fail = True

    forward_sms(client, TOKEN, BODY)
    run_one_job_cycle(redis_url)

    write = db_session.query(Write).one()
    assert write.status == "dead"
    assert write.attempts == 1
    assert len(stub_mcp.calls) == 1


def test_timed_out_write_adopts_existing_transaction(
    pipeline, redis_url, db_session, stub_mcp
):
    client, _ = pipeline
    # The first create times out client-side but the stub created the row.
    stub_mcp.timeout_create_times = 1

    forward_sms(client, TOKEN, BODY)
    run_one_job_cycle(redis_url)

    # The retry adopted the existing row instead of creating a duplicate.
    assert len(stub_mcp.calls_named("propose_create_transaction")) == 1
    assert stub_mcp.calls_named("list_transactions") == [
        {
            "account_ids": ["acct-1"],
            "from_date": "2026-06-15",
            "to_date": "2026-06-15",
            "tx_type": "debit",
            "limit": 50,
            "currency": "USD",
        }
    ]
    write = db_session.query(Write).one()
    assert write.status == "succeeded"
    assert write.securo_transaction_id == "txn-1"
    assert write.attempts == 2
    # The adopted row still gets its payee link.
    assert stub_mcp.calls_named("propose_update_transaction") == [
        {"transaction_id": "txn-1", "payee_id": "payee-1", "apply": True}
    ]


def test_unexpected_mcp_shape_retries_then_dead_letters(
    pipeline, redis_url, db_session, stub_mcp
):
    client, _ = pipeline
    # Create answers without an id: the client cannot record the outcome.
    stub_mcp.malformed_create = True

    forward_sms(client, TOKEN, BODY)
    run_one_job_cycle(redis_url)

    write = db_session.query(Write).one()
    assert write.status == "dead"
    assert write.attempts == 4


def test_failure_after_create_adopts_instead_of_duplicating(
    pipeline, redis_url, db_session, stub_mcp
):
    client, _ = pipeline
    # The payee link fails after the transaction was created.
    stub_mcp.fail_update_times = 1

    forward_sms(client, TOKEN, BODY)
    run_one_job_cycle(redis_url)

    # The retry adopted the existing row instead of creating a duplicate.
    assert len(stub_mcp.calls_named("propose_create_transaction")) == 1
    assert len(stub_mcp.transactions) == 1
    write = db_session.query(Write).one()
    assert write.status == "succeeded"
    assert write.securo_transaction_id == "txn-1"


def test_retry_never_adopts_another_messages_transaction(
    pipeline, redis_url, db_session, stub_mcp
):
    client, _ = pipeline
    # Same amount, date and account as the first message: a naive adopt
    # would claim the first message's transaction for the second.
    body_one = "Card 1111 charged for USD 25.00 at CAFE on 15-06-26"
    body_two = "Card 2222 charged for USD 25.00 at CAFE on 15-06-26"

    forward_sms(client, TOKEN, body_one)
    run_one_job_cycle(redis_url)

    # The second message's first create fails; the retry must create a new
    # transaction, not adopt the first message's.
    stub_mcp.fail_create_times = 1
    forward_sms(client, TOKEN, body_two)
    run_one_job_cycle(redis_url)

    assert len(stub_mcp.transactions) == 2
    writes = db_session.query(Write).order_by(Write.id).all()
    assert [write.securo_transaction_id for write in writes] == ["txn-1", "txn-2"]


def test_rule_category_rides_on_the_write(pipeline, redis_url, db_session, stub_mcp):
    client, _ = pipeline
    # The pipeline rule has no category; give it one (#18 decision).
    rule = db_session.query(Rule).one()
    rule.category_id = "cat-1"
    db_session.commit()

    forward_sms(client, TOKEN, BODY)
    run_one_job_cycle(redis_url)

    creates = stub_mcp.calls_named("propose_create_transaction")
    assert creates[0]["category_id"] == "cat-1"
    assert stub_mcp.transactions[0]["category_id"] == "cat-1"


# --- #19: notifications and token episodes on the write path ---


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

    monkeypatch.setattr(app.notify, "push", record)
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://sms.example.lan")
    return read


def test_auth_failure_fires_token_expired_once_per_episode(
    pipeline, redis_url, db_session, stub_mcp, pushes
):
    client, _ = pipeline
    stub_mcp.auth_fail = True

    # Two messages, both dead-lettered at once: the event fires once per
    # episode, and a 401 sends only "Token expired", never a dead letter.
    forward_sms(client, TOKEN, BODY)
    forward_sms(client, TOKEN, BODY.replace("500.00", "400.00"))
    run_one_job_cycle(redis_url)

    assert db_session.query(Write).filter(Write.status == "dead").count() == 2
    fired = pushes()
    assert len([p for p in fired if p[0] == "Securo token expired"]) == 1
    assert not [p for p in fired if p[0].startswith("Dead letter")]


def test_token_expired_fires_again_after_the_token_works(
    pipeline, redis_url, db_session, stub_mcp, pushes
):
    client, _ = pipeline
    stub_mcp.auth_fail = True
    forward_sms(client, TOKEN, BODY)
    run_one_job_cycle(redis_url)
    assert len([p for p in pushes() if p[0] == "Securo token expired"]) == 1

    # The token works again: a successful MCP call clears the episode.
    stub_mcp.auth_fail = False
    forward_sms(client, TOKEN, BODY.replace("500.00", "300.00"))
    run_one_job_cycle(redis_url)
    assert db_session.query(Write).filter(Write.status == "succeeded").count() == 1

    # A later 401 is a fresh episode: it fires again.
    stub_mcp.auth_fail = True
    forward_sms(client, TOKEN, BODY.replace("500.00", "200.00"))
    run_one_job_cycle(redis_url)
    assert len([p for p in pushes() if p[0] == "Securo token expired"]) == 2


def test_exhausted_write_fires_dead_letter_with_fixed_reason(
    pipeline, redis_url, db_session, stub_mcp, pushes
):
    client, _ = pipeline
    stub_mcp.fail_create_times = 99

    forward_sms(client, TOKEN, BODY)
    run_one_job_cycle(redis_url)

    write = db_session.query(Write).one()
    assert write.status == "dead"
    letters = [p for p in pushes() if p[0].startswith("Dead letter")]
    assert len(letters) == 1
    title, body, priority, click = letters[0]
    assert priority == "high"
    # The reason is the fixed class of the stub's HTTP 500, never raw text.
    assert body == "Securo write failed 4 of 4 times: HTTP 5xx."
    assert click == f"https://sms.example.lan/?item=w{write.id}"


def test_manual_retry_keeps_the_adopt_check_and_gets_fresh_attempts(
    pipeline, redis_url, db_session, stub_mcp
):
    client, _ = pipeline
    # The first attempt times out server-side after the row was created; the
    # next three attempts hit server errors, so the write dead-letters with
    # the timed-out attempt already reached Securo.
    stub_mcp.timeout_create_times = 1
    stub_mcp.timeout_sleep = 1.0
    stub_mcp.fail_create_times = 3

    forward_sms(client, TOKEN, BODY)
    run_one_job_cycle(redis_url)

    write = db_session.query(Write).one()
    assert write.status == "dead"
    assert stub_mcp.calls_named("propose_create_transaction") != [], "the timed-out attempt reached Securo"

    # Retry gives a fresh 3 attempts; the prior error keeps the adopt check
    # on, so the retry finds the existing transaction: no duplicate create.
    creates_before = len(stub_mcp.calls_named("propose_create_transaction"))
    assert app.jobs.reset_write_for_retry(db_session, write.message_id) is True
    # The route commits the reset through its session context before the
    # worker sees it; mirror that here.
    db_session.commit()
    app.jobs.enqueue_write(write.message_id)
    run_one_job_cycle(redis_url)

    # The fixture session is long-lived: expire it so the query reads the
    # worker's committed row, not the identity map's stale copy.
    db_session.expire_all()
    write = db_session.query(Write).one()
    assert write.status == "succeeded"
    assert write.securo_transaction_id == "txn-1"
    assert len(stub_mcp.calls_named("propose_create_transaction")) == creates_before, (
        "the retry adopted the existing transaction instead of creating a duplicate"
    )
