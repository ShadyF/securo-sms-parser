"""Write-path contract: Securo creation through the stub MCP, retries,
dead-lettering, auth short-circuit, adopt-after-timeout, and the retry-all
reset loop the token episode delegates here."""

import json
from datetime import datetime, timezone
from decimal import Decimal

import pytest
import redis
from fastapi.testclient import TestClient
from rq import Queue

import app.pipeline.categorize
import app.pipeline.jobs
import app.securo.mcp
from app.config import queue_name
from app.main import app as fastapi_app
from app.models import LlmParse, Message, ParsedTransaction, Rule, Write
from helpers import forward_sms, run_one_job_cycle, serve_stub
from stubs.stub_mcp import StubState, make_stub_app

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
    monkeypatch.setattr(app.pipeline.jobs, "JOB_RETRY_BACKOFF", 0)
    monkeypatch.setattr(app.securo.mcp, "MCP_TIMEOUT", 0.5)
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

    # The category step is covered in test_categorize.py; here it always
    # settles on one synthetic category so every write goes out.
    def settle(session, message, txn, ledger_name="securo"):
        if not txn.to_account_id:
            txn.category_id = "cat-1"

    monkeypatch.setattr(app.pipeline.categorize, "assign_category", settle)
    db_session.add(
        Rule(
            sender="ALERTS-BANK",
            position=1,
            regex=REGEX,
            type="outflow",
            securo_account_id="acct-1",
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
    # The category step's pick rides on the create (#21).
    assert payload["category_id"] == "cat-1"

    # Missing payee: created, then linked to the transaction.
    assert stub_mcp.calls_named("propose_create_payee") == [
        {"name": "CAFE", "apply": True}
    ]
    assert stub_mcp.calls_named("propose_update_transaction") == [
        {"transaction_id": "txn-1", "payee_id": "payee-1", "apply": True}
    ]

    # The write row records the Securo id; written is per ledger, so the
    # message keeps its pipeline stage.
    write = db_session.query(Write).one()
    assert write.ledger == "securo"
    assert write.status == "succeeded"
    assert write.ledger_transaction_id == "txn-1"
    assert db_session.query(Message).one().status == "parsed"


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
    assert write.error_kind == "other"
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
    assert write.error_kind == "auth"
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
    assert write.ledger_transaction_id == "txn-1"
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
    assert write.ledger_transaction_id == "txn-1"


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
    assert [write.ledger_transaction_id for write in writes] == ["txn-1", "txn-2"]


def test_transfer_rule_writes_both_legs_and_links_them(
    pipeline, redis_url, db_session, stub_mcp
):
    client, _ = pipeline
    # A transfer rule (#21) names the destination account.
    rule = db_session.query(Rule).one()
    rule.securo_to_account_id = "acct-2"
    rule.is_transfer = True
    db_session.commit()

    forward_sms(client, TOKEN, BODY)
    run_one_job_cycle(redis_url)

    # The debit on the rule's account, then the mirrored credit on the
    # destination, each with its own notes tag.
    creates = stub_mcp.calls_named("propose_create_transaction")
    assert [(c["account_id"], c["type"]) for c in creates] == [
        ("acct-1", "debit"),
        ("acct-2", "credit"),
    ]
    message_id = db_session.query(Message).one().id
    assert creates[1]["notes"] == f"securo-sms-parser:{message_id}:to"
    assert creates[1]["amount"] == creates[0]["amount"]

    # Both legs are linked once, and the write row records both ids.
    assert stub_mcp.calls_named("propose_link_transfer") == [
        {"transaction_ids": ["txn-1", "txn-2"], "apply": True}
    ]
    write = db_session.query(Write).one()
    assert write.status == "succeeded"
    assert (write.ledger_transaction_id, write.ledger_transfer_leg_id) == ("txn-1", "txn-2")


def test_transfer_retry_adopts_both_legs_and_links_once(
    pipeline, redis_url, db_session, stub_mcp
):
    client, _ = pipeline
    rule = db_session.query(Rule).one()
    rule.securo_to_account_id = "acct-2"
    rule.is_transfer = True
    db_session.commit()
    # Both legs and the link land, then the payee update fails: the retry
    # must adopt both legs and skip the link instead of duplicating.
    stub_mcp.fail_update_times = 1

    forward_sms(client, TOKEN, BODY)
    run_one_job_cycle(redis_url)

    write = db_session.query(Write).one()
    assert write.status == "succeeded"
    assert len(stub_mcp.transactions) == 2
    assert len(stub_mcp.transfer_pairs) == 1
    assert write.ledger_transfer_leg_id is not None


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

    monkeypatch.setattr(app.pipeline.notify, "push", record)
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
    assert app.pipeline.jobs.reset_write_for_retry(db_session, write.message_id) is True
    # The route commits the reset through its session context before the
    # worker sees it; mirror that here.
    db_session.commit()
    app.pipeline.jobs.enqueue_write(write.message_id)
    run_one_job_cycle(redis_url)

    # The fixture session is long-lived: expire it so the query reads the
    # worker's committed row, not the identity map's stale copy.
    db_session.expire_all()
    write = db_session.query(Write).one()
    assert write.status == "succeeded"
    assert write.ledger_transaction_id == "txn-1"
    assert len(stub_mcp.calls_named("propose_create_transaction")) == creates_before, (
        "the retry adopted the existing transaction instead of creating a duplicate"
    )


# --- stored transaction, no-transaction guard, adopt tagging, error kinds ---


def test_rule_edit_between_parse_and_write_resends_the_stored_transaction(
    pipeline, redis_url, db_session, stub_mcp
):
    client, _ = pipeline
    # Every attempt fails: the write dead-letters with the transaction stored.
    stub_mcp.fail_create_times = 99

    forward_sms(client, TOKEN, BODY)
    run_one_job_cycle(redis_url)

    write = db_session.query(Write).one()
    assert write.status == "dead"
    # The parse stored the transaction (#8): the write job never re-parses,
    # so a later rule edit cannot change what is sent.
    rule = db_session.query(Rule).one()
    parsed = write.parsed
    assert parsed.rule_id == rule.id
    assert write.account_id == "acct-1"
    assert parsed.type == "outflow"
    assert parsed.date == "2026-06-15"
    assert parsed.amount == Decimal("500.00")
    assert parsed.currency == "USD"
    assert parsed.description == "CAFE"
    assert parsed.payee == "CAFE"

    # The rule changes while the write waits: account and type move.
    rule.securo_account_id = "acct-2"
    rule.type = "inflow"
    db_session.commit()

    # A plain retry resends the stored transaction, not the edited rule.
    stub_mcp.fail_create_times = 0
    assert app.pipeline.jobs.reset_write_for_retry(db_session, write.message_id) is True
    db_session.commit()
    app.pipeline.jobs.enqueue_write(write.message_id)
    run_one_job_cycle(redis_url)

    creates = stub_mcp.calls_named("propose_create_transaction")
    assert len(creates) == 5  # four failed attempts plus the successful retry
    assert creates[-1]["account_id"] == "acct-1"
    assert creates[-1]["type"] == "debit"
    assert creates[-1]["amount"] == 500.0
    assert creates[-1]["date"] == "2026-06-15"


def test_write_without_a_transaction_dead_letters_and_notifies(
    pipeline, redis_url, db_session, stub_mcp, pushes
):
    client, _ = pipeline
    # A row with no stored transaction and a body no rule matches (legacy or
    # corrupt): the fallback re-evaluation finds nothing, and the guard
    # dead-letters it with a clear reason instead of returning quietly (#1).
    message = Message(
        sender="ALERTS-BANK", body="nothing here matches", status="parsed"
    )
    db_session.add(message)
    db_session.flush()
    db_session.add(Write(message_id=message.id, ledger="securo", status="pending"))
    db_session.commit()

    # The pipeline's own write, the kind that notifies (#27).
    app.pipeline.jobs.enqueue_write(message.id, automatic=True)
    run_one_job_cycle(redis_url)

    write = db_session.query(Write).one()
    assert write.status == "dead"
    assert write.error_kind == "no_transaction"
    assert stub_mcp.calls == []
    letters = [p for p in pushes() if p[0].startswith("Dead letter")]
    assert len(letters) == 1
    assert "no transaction" in letters[0][1]


def test_retry_does_not_claim_a_manual_transaction(
    pipeline, redis_url, db_session, stub_mcp
):
    client, _ = pipeline
    # A hand-entered transaction with the same account, date, amount, type
    # and currency as the SMS: an untagged adopt check would claim it (#9).
    stub_mcp.transactions.append(
        {
            "id": "txn-manual",
            "date": "2026-06-15",
            "description": "CAFE",
            "amount": 500.0,
            "currency": "USD",
            "type": "debit",
            "account_id": "acct-1",
            "payee_id": None,
            "notes": None,
            "category_id": None,
        }
    )
    # The first create times out client-side; the retry must create a new
    # row, because the adopt search only sees rows tagged with the message.
    stub_mcp.timeout_create_times = 1

    forward_sms(client, TOKEN, BODY)
    run_one_job_cycle(redis_url)

    assert len(stub_mcp.calls_named("propose_create_transaction")) == 1
    assert [t["id"] for t in stub_mcp.transactions] == ["txn-manual", "txn-1"]
    write = db_session.query(Write).one()
    assert write.status == "succeeded"
    assert write.ledger_transaction_id == "txn-1"


def test_legacy_write_row_recomputes_its_transaction(
    pipeline, redis_url, db_session, stub_mcp
):
    # A write row created before migration 0008 carries no stored
    # transaction: the job evaluates the current rules once, stores the
    # result, and sends it instead of dead-lettering forever (#3).
    client, _ = pipeline

    forward_sms(client, TOKEN, BODY)
    run_one_job_cycle(redis_url)

    write = db_session.query(Write).one()
    # Undo the storage: the row looks exactly like a pre-0008 write, with no
    # parsed transaction and no ledger fields.
    db_session.query(ParsedTransaction).filter(
        ParsedTransaction.message_id == write.message_id
    ).delete()
    write.account_id = None
    write.to_account_id = None
    write.category_id = None
    write.status = "pending"
    write.attempts = 0
    db_session.commit()

    app.pipeline.jobs.enqueue_write(write.message_id)
    run_one_job_cycle(redis_url)

    db_session.expire_all()
    write = db_session.query(Write).one()
    assert write.status == "succeeded"
    assert write.parsed.amount == Decimal("500.00")
    assert write.parsed.payee == "CAFE"


def test_adopt_matches_the_tag_token_inside_notes(
    pipeline, redis_url, db_session, stub_mcp
):
    # The timed-out attempt reached Securo and the owner appended FX details
    # to the notes: the tag still matches as a whole token (#5).
    client, _ = pipeline
    stub_mcp.timeout_create_times = 1
    stub_mcp.timeout_sleep = 1.0
    stub_mcp.fail_create_times = 3

    forward_sms(client, TOKEN, BODY)
    run_one_job_cycle(redis_url)

    write = db_session.query(Write).one()
    assert write.status == "dead"
    stored = stub_mcp.transactions[0]
    stored["notes"] = f'{stored["notes"]} USD 10 @ 50'

    creates_before = len(stub_mcp.calls_named("propose_create_transaction"))
    assert app.pipeline.jobs.reset_write_for_retry(db_session, write.message_id) is True
    db_session.commit()
    app.pipeline.jobs.enqueue_write(write.message_id)
    run_one_job_cycle(redis_url)

    db_session.expire_all()
    write = db_session.query(Write).one()
    assert write.status == "succeeded"
    assert write.ledger_transaction_id == stored["id"]
    assert len(stub_mcp.calls_named("propose_create_transaction")) == creates_before


def test_tag_matching_is_whole_token():
    # :1 never matches :12, and notes carrying other content still match.
    assert app.pipeline.jobs._tag_in_notes("securo-sms-parser:1", "securo-sms-parser:1") is True
    assert app.pipeline.jobs._tag_in_notes("securo-sms-parser:12", "securo-sms-parser:1") is False
    assert (
        app.pipeline.jobs._tag_in_notes("USD 10 @ 50 securo-sms-parser:7 rate 0.5",
                               "securo-sms-parser:7")
        is True
    )
    assert app.pipeline.jobs._tag_in_notes(None, "securo-sms-parser:1") is False


def test_retry_all_resets_every_stopped_job_and_reports_the_pairs(db_session):
    # The retry-all policy lives in jobs: the token episode only names the
    # waiters, and the resets plus the reported pairs are jobs' own.
    def message(i):
        m = Message(
            sender="ALERTS-BANK",
            body=f"body {i}",
            status="unparsed",
            received_at=datetime.now(timezone.utc),
        )
        db_session.add(m)
        db_session.flush()
        return m

    m1, m2, m3, m4 = (message(i) for i in range(1, 5))
    write_auth = Write(message_id=m1.id, ledger="securo", status="dead", error_kind="auth", attempts=1)
    write_other = Write(message_id=m3.id, ledger="securo", status="dead", error_kind="other", attempts=4)
    parse_auth = LlmParse(message_id=m2.id, error_kind="auth", status="dead", attempts=4)
    # Retrying (no status): a waiter, but not a dead letter to reset.
    parse_retrying = LlmParse(
        message_id=m4.id, error_kind="auth", status=None, attempts=1
    )
    db_session.add_all([write_auth, write_other, parse_auth, parse_retrying])
    db_session.commit()

    enqueued = app.pipeline.jobs.retry_all(db_session)

    assert ("write", m1.id) in enqueued
    assert ("parse", m2.id) in enqueued
    # The timeout dead letter is not stopped by the token: it stays.
    assert ("write", m3.id) not in enqueued
    # The retrying parse is a waiter but not a dead letter: no reset, no pair.
    assert ("parse", m4.id) not in enqueued

    db_session.expire_all()
    assert db_session.get(Write, write_auth.id).status == "pending"
    assert db_session.get(Write, write_auth.id).attempts == 0
    assert db_session.get(Write, write_other.id).error_kind == "other"
    assert db_session.get(LlmParse, parse_retrying.id).attempts == 1
