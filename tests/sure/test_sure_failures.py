"""Sure failures (#39): each Sure error class, Sure's auth episode, retries,
and the ledger named in every Inbox item and notification.

The stub Sure server (tests/stubs/stub_sure.py) answers scripted statuses
over real HTTP. Every account, category, payee and SMS here is synthetic;
the repo is public.
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
import redis
from fastapi.testclient import TestClient
from rq import Queue
from rq.registry import ScheduledJobRegistry

import app.main as main_module
import app.pipeline.jobs as jobs
import app.pipeline.notify
import app.sure.client
from app.config import queue_name
from app.ledger import SECURO, SURE
from app.models import LlmParse, Message, ParsedTransaction, PayeeCategory, Rule, Write
from app.pipeline import auth_episode, notify, token_episode
from app.sure.client import (
    SureAuthError,
    SureClient,
    SureError,
    SureRateLimitError,
    SureRejectedError,
    retry_after_seconds,
)
from app.web.inbox import queue as inbox_queue
from helpers import run_one_job_cycle, serve_stub
from stubs.stub_sure import SureStubState, make_sure_app

KEY = "sure-key-synthetic"
SURE_ACCOUNT = "00000000-0000-4000-8000-000000000001"
SURE_ACCOUNT_NEW = "00000000-0000-4000-8000-000000000002"
SECURO_ACCOUNT = "securo-acct-1"
DINING = "10000000-0000-4000-8000-000000000001"
GROCERIES = "10000000-0000-4000-8000-000000000002"
CATEGORIES = [{"id": DINING, "name": "Dining"}, {"id": GROCERIES, "name": "Groceries"}]

# Synthetic SMS shape; never real bank text.
REGEX = r"charged for (?P<currency>\w{3}) (?P<amount>[\d.]+) at (?P<payee>.+) on (?P<day>\d{2})-(?P<month>\d{2})-(?P<year>\d{2,4})"
BODY = "Your card ending 1234 was charged for USD 500.00 at CAFE NILE on 15-06-26"
SENDER = "ALERTS-BANK"


@pytest.fixture(scope="module")
def stub_server():
    # One stub server per module; each test resets its state.
    state = SureStubState(key=KEY)
    thread, server, port = serve_stub(make_sure_app(state))
    yield state, f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture
def sure(stub_server, monkeypatch, redis_url):
    """Both ledgers keyed, Sure on the stub; the Securo URL is never called.
    Redis holds the auth episode flags."""
    state, url = stub_server
    state.__init__(key=KEY)
    state.categories = list(CATEGORIES)
    monkeypatch.setenv("REDIS_URL", redis_url)
    monkeypatch.setenv("SURE_API_URL", url)
    monkeypatch.setenv("SURE_API_KEY", KEY)
    monkeypatch.setenv("SECURO_MCP_URL", "http://127.0.0.1:9/mcp")
    monkeypatch.setenv("SECURO_MCP_TOKEN", "synthetic-token")
    monkeypatch.setattr(app.sure.client, "SURE_TIMEOUT", 1.0)
    monkeypatch.setattr(jobs, "JOB_RETRY_BACKOFF", 0)
    return state


@pytest.fixture
def pushed(monkeypatch):
    """Every notification as (title, body, priority, click)."""
    calls = []
    monkeypatch.setattr(
        app.pipeline.notify,
        "push",
        lambda title, body, priority, click: calls.append((title, body, priority, click)),
    )
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://sms.example.test")
    return calls


@pytest.fixture
def client(db_session):
    return TestClient(main_module.app)


def _client(sure_state, stub_server) -> SureClient:
    return SureClient(stub_server[1], KEY)


def _sure_write(session, **write_fields) -> int:
    """One parsed SMS with a pending Sure write row; returns the message id."""
    # Every SMS here comes from the one rule of the sender.
    rule = session.query(Rule).filter(Rule.sender == SENDER).one_or_none()
    if rule is None:
        rule = Rule(
            sender=SENDER, position=1, regex=REGEX, type="outflow",
            securo_account_id=SECURO_ACCOUNT, sure_account_id=SURE_ACCOUNT,
        )
        session.add(rule)
    message = Message(
        sender=SENDER, body=BODY, status="parsed", received_at=datetime.now(timezone.utc)
    )
    session.add(message)
    session.flush()
    session.add(
        ParsedTransaction(
            message_id=message.id, rule_id=rule.id, type="outflow", date="2026-06-15",
            amount=Decimal("500.00"), currency="USD", description="CAFE NILE", payee="CAFE NILE",
        )
    )
    fields = dict(status="pending", attempts=0, account_id=SURE_ACCOUNT, category_id=DINING)
    fields.update(write_fields)
    session.add(Write(message_id=message.id, ledger=SURE, **fields))
    session.commit()
    return message.id


def _write(session, message_id, ledger_name=SURE) -> Write:
    session.expire_all()
    return (
        session.query(Write)
        .filter(Write.message_id == message_id, Write.ledger == ledger_name)
        .one()
    )


def _no_private_data(calls) -> None:
    """Notifications never carry SMS text, amounts, payees or account names."""
    for title, body, _, click in calls:
        text = f"{title} {body} {click}"
        for private in (BODY, "500", "CAFE NILE", SURE_ACCOUNT, SECURO_ACCOUNT, "USD"):
            assert private not in text


# --- the client's error classes ---


@pytest.mark.parametrize("status", [404, 422])
def test_404_and_422_are_rejected(sure, stub_server, status):
    sure.fail_posts_status = status
    with pytest.raises(SureRejectedError) as raised:
        _client(sure, stub_server).create_transaction({"account_id": SURE_ACCOUNT})
    assert raised.value.status == status


def test_429_carries_retry_after(sure, stub_server):
    sure.fail_posts_status = 429
    sure.fail_posts_headers = {"Retry-After": "120"}
    with pytest.raises(SureRateLimitError) as raised:
        _client(sure, stub_server).create_transaction({"account_id": SURE_ACCOUNT})
    assert raised.value.retry_after == 120


def test_5xx_is_a_plain_retryable_error(sure, stub_server):
    sure.fail_posts_status = 503
    with pytest.raises(SureError) as raised:
        _client(sure, stub_server).create_transaction({"account_id": SURE_ACCOUNT})
    assert type(raised.value) is SureError
    assert raised.value.status == 503


def test_retry_after_reads_seconds_and_http_dates():
    assert retry_after_seconds("30") == 30
    assert retry_after_seconds(None) is None
    assert retry_after_seconds("soon") is None
    # A huge ask is capped, so a broken header never parks a write for days.
    assert retry_after_seconds("999999") == app.sure.client.MAX_RETRY_AFTER
    later = datetime.now(timezone.utc) + timedelta(seconds=90)
    assert 85 <= retry_after_seconds(later.strftime("%a, %d %b %Y %H:%M:%S GMT")) <= 90
    assert retry_after_seconds("Mon, 01 Jan 2001 00:00:00 GMT") == 0


@pytest.mark.parametrize("status", [401, 403])
def test_401_and_403_start_one_sure_episode_and_success_ends_it(sure, stub_server, status):
    sure.refuse_status = status
    client = _client(sure, stub_server)

    # The first refusal starts the episode; a later one joins it.
    with pytest.raises(SureAuthError) as first:
        client.create_transaction({"account_id": SURE_ACCOUNT})
    with pytest.raises(SureAuthError) as later:
        client.accounts()
    assert (first.value.episode, later.value.episode) == (True, False)
    assert auth_episode.started(SURE) is not None

    # The episode is Sure's alone: Securo's token flag stays down.
    assert token_episode.is_expired() is None

    # Any successful Sure call ends a 401 episode. A read-only key still
    # reads, so only a successful write ends a 403 episode.
    sure.refuse_status = None
    client.accounts()
    if status == 403:
        assert auth_episode.started(SURE) is not None
        client.create_transaction({"account_id": SURE_ACCOUNT, "external_id": "sms-1", "amount": 1})
    assert auth_episode.started(SURE) is None


def test_a_securo_401_never_starts_the_sure_episode(sure):
    assert token_episode.mark_expired() is True
    assert auth_episode.started(SURE) is None
    assert auth_episode.mark(SURE) is True
    token_episode.clear()
    assert auth_episode.started(SURE) is not None


# --- the write job per error class ---


@pytest.mark.parametrize("status, reason", [(503, "HTTP 5xx"), (None, "timed out")])
def test_5xx_and_timeouts_retry_three_times_then_dead_letter(sure, db_session, pushed, status, reason):
    message_id = _sure_write(db_session)
    if status:
        sure.fail_posts_status = status
    else:
        sure.post_delay = 1.5

    # Three retries after the first attempt: every attempt but the last
    # raises for RQ to retry and leaves the row pending.
    for attempt in range(1, jobs.MAX_ATTEMPTS):
        with pytest.raises(SureError):
            jobs.write_message(message_id, SURE, automatic=True)
        assert (_write(db_session, message_id).status, _write(db_session, message_id).attempts) == (
            "pending", attempt
        )
    assert pushed == []

    # The fourth failure dead-letters with one notification naming Sure.
    with pytest.raises(SureError):
        jobs.write_message(message_id, SURE, automatic=True)
    write = _write(db_session, message_id)
    assert (write.status, write.attempts) == ("dead", jobs.MAX_ATTEMPTS)
    assert len(pushed) == 1
    assert pushed[0][1] == f"Sure write failed 4 of 4 times: {reason}."
    _no_private_data(pushed)

    # The Inbox row names the ledger and the attempts.
    summaries = [item["summary"] for item in inbox_queue.items(db_session)]
    assert summaries == [f"Sure write · 4 of 4 attempts · {reason}"]


@pytest.mark.parametrize("status", [404, 422])
def test_404_and_422_dead_letter_at_once_as_rejected(sure, db_session, pushed, status):
    message_id = _sure_write(db_session)
    sure.fail_posts_status = status

    # No raise: RQ must not retry a rejected write.
    jobs.write_message(message_id, SURE, automatic=True)

    write = _write(db_session, message_id)
    assert (write.status, write.error_kind, write.attempts) == ("dead", "rejected", 1)
    assert len(sure.posts) == 1
    assert [body for _, body, _, _ in pushed] == ["Sure write stopped at once: rejected."]
    _no_private_data(pushed)
    summaries = [item["summary"] for item in inbox_queue.items(db_session)]
    assert summaries == ["Sure write · rejected · stopped at once"]


def test_429_waits_for_retry_after_before_the_next_attempt(sure, db_session, redis_url):
    message_id = _sure_write(db_session)
    sure.fail_posts_status = 429
    sure.fail_posts_headers = {"Retry-After": "120"}
    connection = redis.Redis.from_url(redis_url)
    rq_queue = Queue(queue_name(), connection=connection)
    rq_queue.empty()
    registry = ScheduledJobRegistry(queue=rq_queue)
    for job_id in registry.get_job_ids():
        registry.remove(job_id, delete_job=True)

    # One real worker run: the attempt fails with 429 and RQ schedules the
    # retry for when Sure said, not after the normal backoff.
    jobs.enqueue_write(message_id, SURE)
    before = datetime.now(timezone.utc)
    run_one_job_cycle(redis_url)

    job_ids = registry.get_job_ids()
    assert len(job_ids) == 1
    scheduled = registry.get_scheduled_time(job_ids[0])
    assert timedelta(seconds=110) <= scheduled - before <= timedelta(seconds=130)

    # The row stays a retrying write with the attempt counted.
    write = _write(db_session, message_id)
    assert (write.status, write.attempts, write.error_kind) == ("pending", 1, "other")
    registry.remove(job_ids[0], delete_job=True)


@pytest.mark.parametrize("status, reason, title", [
    (401, "401 key refused", "Sure key refused"),
    (403, "403 read-only key", "Sure key is read-only"),
])
def test_401_and_403_dead_letter_and_notify_once_per_episode(
    sure, db_session, pushed, status, reason, title
):
    first = _sure_write(db_session)
    sure.refuse_status = status
    jobs.write_message(first, SURE, automatic=True)

    # A later write during the episode still tries once, then joins it.
    second = _sure_write(db_session)
    jobs.write_message(second, SURE, automatic=True)

    for message_id in (first, second):
        write = _write(db_session, message_id)
        assert (write.status, write.error_kind, write.attempts) == ("dead", "auth", 1)
    assert len(sure.posts) == 2

    # One high-priority notification for the episode, linked to its row.
    assert [(t, p, c) for t, _, p, c in pushed] == [
        (title, notify.HIGH, "https://sms.example.test/?item=auth-sure")
    ]
    _no_private_data(pushed)

    # The Inbox names the ledger and the refusal on every waiting write,
    # and pins one Sure row with both waiters.
    summaries = [item["summary"] for item in inbox_queue.items(db_session)]
    assert summaries == [f"Sure write · {reason} · stopped at once"] * 2
    episodes = inbox_queue.auth_conditions(db_session)
    assert [(e["key"], e["waiters"]) for e in episodes] == [("auth-sure", 2)]


def test_a_sure_success_ends_the_episode_and_securo_keeps_writing(sure, db_session, pushed):
    message_id = _sure_write(db_session)
    sure.refuse_status = 401
    jobs.write_message(message_id, SURE, automatic=True)
    assert auth_episode.started(SURE) is not None

    # The key is fixed: the next Sure write succeeds and ends the episode.
    sure.refuse_status = None
    other = _sure_write(db_session)
    jobs.write_message(other, SURE, automatic=True)
    assert _write(db_session, other).status == "succeeded"
    assert auth_episode.started(SURE) is None


# --- Inbox: Sure's pinned row and Retry all ---


def test_sure_episode_pins_its_own_row_with_retry_all(sure, client, db_session, monkeypatch):
    sure.refuse_status = 401
    sure_mid = _sure_write(db_session)
    jobs.write_message(sure_mid, SURE, automatic=True)

    # A Securo auth write waits on Securo's episode, not on Sure's.
    securo_mid = _sure_write(db_session)
    db_session.query(Write).filter(Write.message_id == securo_mid).update(
        {Write.ledger: SECURO, Write.status: "dead", Write.error_kind: "auth"}
    )
    db_session.commit()

    # The queue pins the Sure row only; the pane offers Retry all.
    home = client.get("/").text
    assert "Sure API key" in home and "KEY REFUSED" in home
    assert "Securo token" not in home
    pane = client.get("/?item=auth-sure").text
    assert "Sure API key refused" in pane
    assert "/auth/sure/retry-all" in pane
    assert "Retry all 1" in pane

    # Retry all resets the Sure waiters only and requeues them to Sure.
    calls = []
    monkeypatch.setattr(jobs, "enqueue_write", lambda mid, name=SECURO, **_: calls.append((mid, name)))
    resp = client.post("/auth/sure/retry-all", headers={"hx-request": "true"})
    assert resp.status_code == 200
    assert calls == [(sure_mid, SURE)]
    assert _write(db_session, sure_mid).status == "pending"
    assert _write(db_session, securo_mid, SECURO).status == "dead"


def test_sure_auth_dead_letter_pane_names_the_ledger(sure, client, db_session):
    sure.refuse_status = 403
    message_id = _sure_write(db_session)
    jobs.write_message(message_id, SURE, automatic=True)
    write_id = _write(db_session, message_id).id

    pane = client.get(f"/?item=w{write_id}").text
    assert "Sure write job" in pane
    assert "403 read-only key" in pane
    assert "Sure refused the API key. Not retried." in pane
    assert "/?item=auth-sure" in pane


def test_parse_stopped_by_sure_waits_on_sures_episode(sure, db_session):
    message = Message(
        sender=SENDER, body=BODY, status="unparsed", received_at=datetime.now(timezone.utc)
    )
    db_session.add(message)
    db_session.flush()
    db_session.add(
        LlmParse(
            message_id=message.id, attempts=1, status="dead", error_kind="auth", ledger=SURE,
            last_error="GET /api/v1/categories: Sure refused the API key (401)",
        )
    )
    db_session.commit()

    # The parse waits on Sure's episode and says so on its row.
    assert auth_episode.waiters(db_session, SURE)[1] != []
    assert auth_episode.waiters(db_session, SECURO)[1] == []
    summaries = [item["summary"] for item in inbox_queue.items(db_session)]
    assert summaries == ["LLM parse · Sure 401 key refused · stopped at once"]


# --- what a retry sends ---


def test_retry_of_a_rejected_write_takes_the_ledger_fields_again(sure, db_session):
    message_id = _sure_write(db_session)
    sure.fail_posts_status = 422
    jobs.write_message(message_id, SURE, automatic=True)

    # The owner fixes the rule's Sure account; payee memory now says Groceries.
    db_session.query(Rule).update({Rule.sure_account_id: SURE_ACCOUNT_NEW})
    db_session.add(PayeeCategory(ledger=SURE, payee_key="cafe nile", category_id=GROCERIES))
    db_session.commit()

    assert jobs.reset_write_for_retry(db_session, message_id, SURE)
    db_session.commit()
    sure.fail_posts_status = None
    jobs.write_message(message_id, SURE, automatic=True)

    # The retry sent the rule's current account and the remembered category.
    sent = sure.posts[-1]["transaction"]
    assert (sent["account_id"], sent["category_id"]) == (SURE_ACCOUNT_NEW, GROCERIES)
    assert _write(db_session, message_id).status == "succeeded"


def test_retry_drops_a_remembered_category_that_left_sure(sure, db_session):
    message_id = _sure_write(db_session, status="dead", error_kind="rejected", last_error="x")
    db_session.add(PayeeCategory(ledger=SURE, payee_key="cafe nile", category_id="gone-category"))
    db_session.commit()

    assert jobs.reset_write_for_retry(db_session, message_id, SURE)
    db_session.commit()
    write = _write(db_session, message_id)
    assert (write.category_id, write.category_source) == (None, "none")


def test_retry_stores_the_remembered_category_as_payee_memory(sure, db_session):
    # The write was the LLM's pick; the retry takes the category again (#39)
    # from the payee memory, and its source follows (#44).
    message_id = _sure_write(
        db_session, status="dead", error_kind="rejected", last_error="x", category_source="llm"
    )
    db_session.add(PayeeCategory(ledger=SURE, payee_key="cafe nile", category_id=GROCERIES))
    db_session.commit()

    assert jobs.reset_write_for_retry(db_session, message_id, SURE)
    db_session.commit()
    write = _write(db_session, message_id)
    assert (write.category_id, write.category_source) == (GROCERIES, "memory")


def test_retry_of_a_sure_transfer_stores_transfer_with_no_category(sure, db_session):
    # Sure has no transfer category: the retake leaves none, sourced as a transfer.
    message_id = _sure_write(db_session, status="dead", error_kind="rejected", last_error="x")
    db_session.query(Rule).update(
        {Rule.is_transfer: True, Rule.sure_to_account_id: SURE_ACCOUNT_NEW}
    )
    db_session.commit()

    assert jobs.reset_write_for_retry(db_session, message_id, SURE)
    db_session.commit()

    # The destination came from the rule, and the source names the transfer.
    write = _write(db_session, message_id)
    assert write.to_account_id == SURE_ACCOUNT_NEW
    assert (write.category_id, write.category_source) == (None, "transfer")


def test_retry_with_categorization_off_stores_no_category(sure, db_session):
    # The payee memory knows a category, but the switch is off.
    message_id = _sure_write(
        db_session, status="dead", error_kind="rejected", last_error="x", category_source="llm"
    )
    db_session.add(PayeeCategory(ledger=SURE, payee_key="cafe nile", category_id=GROCERIES))
    jobs.categorize.set_categorization_enabled(db_session, False)
    db_session.commit()

    assert jobs.reset_write_for_retry(db_session, message_id, SURE)
    db_session.commit()

    # The old LLM source goes with the old category.
    write = _write(db_session, message_id)
    assert (write.category_id, write.category_source) == (None, "none")


@pytest.mark.parametrize("kind", ["other", "timeout", "auth"])
def test_other_retries_resend_the_snapshot(sure, db_session, kind):
    message_id = _sure_write(db_session, status="dead", error_kind=kind, last_error="x")

    # A rule edit since the failure must not change what the retry sends.
    db_session.query(Rule).update({Rule.sure_account_id: SURE_ACCOUNT_NEW})
    db_session.add(PayeeCategory(ledger=SURE, payee_key="cafe nile", category_id=GROCERIES))
    db_session.commit()

    assert jobs.reset_write_for_retry(db_session, message_id, SURE)
    db_session.commit()
    jobs.write_message(message_id, SURE, automatic=True)

    sent = sure.posts[-1]["transaction"]
    assert (sent["account_id"], sent["category_id"]) == (SURE_ACCOUNT, DINING)


# --- reason classes ---


@pytest.mark.parametrize("error, kind, expected", [
    ("POST /api/v1/transactions: Sure refused the API key (401)", "auth", "401 key refused"),
    ("POST /api/v1/transactions: Sure API key is read-only (403)", "auth", "403 read-only key"),
    ("list_accounts: MCP auth failed (401), token expired", "auth", "MCP 401"),
    ("POST /api/v1/transactions: Sure rejected the request (HTTP 422)", "rejected", "rejected"),
    ("rule has no Sure account", "no_account", "no account"),
    ("POST /api/v1/transactions: HTTP 429 rate limited", "other", "HTTP 429"),
])
def test_sure_reason_classes(error, kind, expected):
    assert notify.reason_class(error, kind) == expected


# --- review follow-ups: episode edges, Securo route, backoff, transfer legs ---


def test_a_read_does_not_end_a_read_only_keys_episode(sure, stub_server, db_session, pushed):
    sure.scopes = ["read"]
    first = _sure_write(db_session)
    jobs.write_message(first, SURE, automatic=True)

    # A read-only key still reads: the picker list loads fine, and the
    # episode stands, so the next refused write sends nothing new.
    _client(sure, stub_server).categories()
    assert auth_episode.started(SURE) is not None
    second = _sure_write(db_session)
    jobs.write_message(second, SURE, automatic=True)
    assert [title for title, _, _, _ in pushed] == ["Sure key is read-only"]

    # A successful write proves the key can write now: the episode ends.
    sure.scopes = ["read_write"]
    third = _sure_write(db_session)
    jobs.write_message(third, SURE, automatic=True)
    assert auth_episode.started(SURE) is None


def test_an_episode_a_page_load_started_still_notifies_on_the_first_job(
    sure, stub_server, db_session, pushed
):
    # The rule editor's picker meets the refused key first: no notification.
    sure.refuse_status = 401
    with pytest.raises(SureAuthError):
        _client(sure, stub_server).accounts()
    assert pushed == []

    # The first write the episode stops sends the one notification.
    for _ in range(2):
        jobs.write_message(_sure_write(db_session), SURE, automatic=True)
    assert [title for title, _, _, _ in pushed] == ["Sure key refused"]


def test_securo_row_keeps_its_token_route(sure, client, db_session):
    token_episode.mark_expired()

    home = client.get("/").text
    assert 'hx-get="/token"' in home
    assert client.get("/auth/securo", headers={"hx-request": "true"}).status_code == 404
    assert client.post("/auth/securo/retry-all").status_code == 404


def test_429_without_retry_after_keeps_the_normal_backoff(sure, db_session, redis_url, monkeypatch):
    monkeypatch.setattr(jobs, "JOB_RETRY_BACKOFF", 10)
    message_id = _sure_write(db_session)
    sure.fail_posts_status = 429
    connection = redis.Redis.from_url(redis_url)
    rq_queue = Queue(queue_name(), connection=connection)
    rq_queue.empty()
    registry = ScheduledJobRegistry(queue=rq_queue)
    for job_id in registry.get_job_ids():
        registry.remove(job_id, delete_job=True)

    jobs.enqueue_write(message_id, SURE)
    before = datetime.now(timezone.utc)
    run_one_job_cycle(redis_url)

    # No Retry-After: the retry waits the normal 10 s backoff.
    job_ids = registry.get_job_ids()
    assert len(job_ids) == 1
    scheduled = registry.get_scheduled_time(job_ids[0])
    assert timedelta(seconds=5) <= scheduled - before <= timedelta(seconds=20)
    registry.remove(job_ids[0], delete_job=True)


def test_a_failing_destination_leg_warns_that_the_account_leg_exists(sure, db_session, pushed):
    message_id = _sure_write(db_session, to_account_id=SURE_ACCOUNT_NEW, category_id=None)

    # Every attempt stores (or adopts) the account leg, then the
    # destination leg answers 500: posts 2, 4, 6 and 8 fail.
    sure.fail_post_numbers = {2, 4, 6, 8}
    for _ in range(jobs.MAX_ATTEMPTS):
        with pytest.raises(SureError):
            jobs.write_message(message_id, SURE, automatic=True)

    # The row and its one notice both say the account leg may be in Sure.
    note = f"Leg sms-{message_id} may already exist in Sure."
    write = _write(db_session, message_id)
    assert write.status == "dead"
    assert write.last_error.endswith(note)
    assert [body for _, body, _, _ in pushed] == [f"Sure write failed 4 of 4 times: HTTP 5xx. {note}"]
    _no_private_data(pushed)


def test_rejected_transfer_retry_keeps_the_account_of_a_stored_leg(sure, db_session):
    other_destination = "00000000-0000-4000-8000-000000000003"
    message_id = _sure_write(
        db_session, to_account_id=SURE_ACCOUNT_NEW, category_id=None, status="dead",
        error_kind="rejected",
    )
    write = _write(db_session, message_id)
    write.last_error = (
        "POST /api/v1/transactions: Sure rejected the request (HTTP 422) · "
        f"Leg sms-{message_id} may already exist in Sure."
    )

    # The owner edits both accounts of the transfer rule before Retry.
    db_session.query(Rule).update(
        {Rule.sure_account_id: "00000000-0000-4000-8000-000000000004",
         Rule.sure_to_account_id: other_destination, Rule.is_transfer: True}
    )
    db_session.commit()

    # The stored leg's account stays, so Sure's per-account dedupe adopts
    # that leg; only the destination is taken again.
    assert jobs.reset_write_for_retry(db_session, message_id, SURE)
    db_session.commit()
    write = _write(db_session, message_id)
    assert (write.account_id, write.to_account_id) == (SURE_ACCOUNT, other_destination)


# --- owner-started writes send no pushes (#27, #42) ---


def test_an_owner_started_write_that_exhausts_its_retries_sends_no_push(sure, db_session, pushed):
    message_id = _sure_write(db_session)
    sure.fail_posts_status = 503

    # A manual or bulk write job: never automatic. It still retries, then
    # dead-letters into the Inbox like any write.
    for _ in range(jobs.MAX_ATTEMPTS):
        with pytest.raises(SureError):
            jobs.write_message(message_id, SURE)

    write = _write(db_session, message_id)
    assert (write.status, write.attempts) == ("dead", jobs.MAX_ATTEMPTS)
    assert pushed == []
    summaries = [item["summary"] for item in inbox_queue.items(db_session)]
    assert summaries == ["Sure write · 4 of 4 attempts · HTTP 5xx"]


def test_an_owner_started_rejected_write_sends_no_push(sure, db_session, pushed):
    message_id = _sure_write(db_session)
    sure.fail_posts_status = 422

    jobs.write_message(message_id, SURE)

    write = _write(db_session, message_id)
    assert (write.status, write.error_kind) == ("dead", "rejected")
    assert pushed == []


def test_an_owner_started_write_without_a_transaction_sends_no_push(sure, db_session, pushed):
    # A parsed SMS with no stored parse that no rule matches.
    message = Message(
        sender="OTHER-BANK", body="synthetic text no rule matches", status="parsed",
        received_at=datetime.now(timezone.utc),
    )
    db_session.add(message)
    db_session.flush()
    db_session.add(Write(message_id=message.id, ledger=SURE, status="pending", attempts=0))
    db_session.commit()

    jobs.write_message(message.id, SURE)

    write = _write(db_session, message.id)
    assert (write.status, write.error_kind) == ("dead", "no_transaction")
    assert pushed == []


def test_an_owner_started_write_still_notifies_an_auth_episode_start(sure, db_session, pushed):
    message_id = _sure_write(db_session)
    sure.refuse_status = 403

    jobs.write_message(message_id, SURE)

    # The one exception (#27): the episode start is pushed once.
    assert [title for title, _, _, _ in pushed] == ["Sure key is read-only"]
    assert _write(db_session, message_id).error_kind == "auth"
    _no_private_data(pushed)


def test_a_bulk_write_lets_the_llm_pick_a_category_once_before_its_first_attempt(
    sure, db_session, pushed, monkeypatch
):
    # The payee memory knew nothing at the click, so the write has no category.
    message_id = _sure_write(db_session, category_id=None)
    asked = []
    monkeypatch.setattr(
        jobs.categorize, "_ask_llm",
        lambda message, txn, categories, label: asked.append(label) or GROCERIES,
    )

    jobs.write_message(message_id, SURE, pick_category=True)

    # One LLM pick from Sure's list, sent with the write and remembered.
    write = _write(db_session, message_id)
    assert (write.status, write.category_id, write.category_source) == ("succeeded", GROCERIES, "llm")
    assert asked == ["Sure"]
    assert sure.posts[0]["transaction"]["category_id"] == GROCERIES
    memory = db_session.query(PayeeCategory).filter_by(ledger=SURE, payee_key="cafe nile").one()
    assert memory.category_id == GROCERIES


def test_a_failed_bulk_pick_keeps_no_category_and_its_source(sure, db_session, pushed, monkeypatch):
    # The click found no category in the payee memory; the pick then crashes.
    message_id = _sure_write(db_session, category_id=None, category_source="none")

    def crash(message, txn, categories, label):
        raise RuntimeError("synthetic LLM crash")

    monkeypatch.setattr(jobs.categorize, "_ask_llm", crash)

    jobs.write_message(message_id, SURE, pick_category=True)

    # The write still goes out, with no category and the source unchanged.
    write = _write(db_session, message_id)
    assert (write.status, write.category_id, write.category_source) == ("succeeded", None, "none")
    assert sure.posts[0]["transaction"].get("category_id") is None


def test_a_retried_bulk_write_never_asks_the_llm_again(sure, db_session, pushed, monkeypatch):
    message_id = _sure_write(db_session, category_id=None)
    sure.fail_posts_status = 503
    asked = []
    monkeypatch.setattr(
        jobs.categorize, "_ask_llm",
        lambda message, txn, categories, label: asked.append(label) or None,
    )

    # The first attempt asks and finds no fit; the retries resend as-is.
    for _ in range(2):
        with pytest.raises(SureError):
            jobs.write_message(message_id, SURE, pick_category=True)

    assert asked == ["Sure"]
    write = _write(db_session, message_id)
    assert (write.category_id, write.category_source) == (None, "none")
