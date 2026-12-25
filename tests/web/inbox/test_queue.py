"""Inbox queue (#19): every exception kind in one list, the deep links,
and the retry/discard/dismiss/retry-all actions. TestClient pattern; the job
queue is stubbed, no Securo endpoint is contacted.

Synthetic senders and ids only; the repo is public.
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import re

import pytest
from fastapi.testclient import TestClient

import app.web.inbox.panes
import app.pipeline.jobs
import app.main as main_module
import app.securo.lists
import app.pipeline.token_episode
from app.db import db_session
from app.models import LlmParse, Message, ParsedTransaction, Rule, Suggestion, Write

SENDER = "ALERTS-BANK"
OTHER = "SHOP-LIST"
REGEX = r"charged (?P<amount>[\d.]+) (?P<currency>\w{3}) at (?P<payee>.+) on (?P<day>\d{2})-(?P<month>\d{2})-(?P<year>\d{2,4})"
BODY = "Card 1234 charged 500.00 USD at CAFE on 15-06-26"
NOW = datetime.now(timezone.utc)
TIMEOUT_ERROR = "propose_create_transaction: timed out"
AUTH_ERROR = "create_transaction: MCP auth failed (401), token expired"
HTMX = {"hx-request": "true"}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("SECURO_MCP_URL", "http://stub/mcp")
    monkeypatch.setenv("SECURO_MCP_TOKEN", "t")
    monkeypatch.setattr(
        app.securo.lists,
        "accounts",
        lambda: ([{"id": "acct-1", "name": "Everyday Card"}], True),
    )
    monkeypatch.setattr(app.securo.lists, "categories", lambda: ([], True))


@pytest.fixture
def enqueued(monkeypatch):
    """Record job enqueues instead of touching Redis."""
    calls = []
    monkeypatch.setattr(app.pipeline.jobs, "enqueue_write", lambda mid, ledger_name="securo", **_: calls.append(("write", mid)))
    monkeypatch.setattr(app.pipeline.jobs, "enqueue_parse", lambda mid: calls.append(("parse", mid)))
    return calls


@pytest.fixture
def client(db_session):
    return TestClient(main_module.app)


def _message(db, status="unparsed", sender=SENDER, body=BODY, hours_ago=1):
    message = Message(
        sender=sender, body=body, status=status, received_at=NOW - timedelta(hours=hours_ago)
    )
    db.add(message)
    db.flush()
    return message


def _rule(db, sender=SENDER):
    rule = Rule(sender=sender, regex=REGEX, position=1, type="outflow", securo_account_id="acct-1")
    db.add(rule)
    db.flush()
    return rule


def _write(db, message, status="dead", attempts=4, last_error=TIMEOUT_ERROR, error_kind="other"):
    row = Write(
        message_id=message.id,
        ledger="securo",
        status=status,
        attempts=attempts,
        last_error=last_error,
        error_kind=error_kind,
    )
    db.add(row)
    db.commit()
    return row.id


def _parse(db, message, attempts=4, last_error="HTTP 503 from provider", parsed=None, provider="openrouter", error_kind="other", status=None):
    row = LlmParse(
        message_id=message.id,
        attempts=attempts,
        last_error=last_error,
        parsed=parsed,
        provider=provider,
        error_kind=error_kind,
        status=status,
    )
    db.add(row)
    db.commit()
    return row.id


def _suggestion(db, message, verdict="new"):
    parse = LlmParse(message_id=message.id, provider="openrouter", parsed={"proposed_regex": REGEX})
    db.add(parse)
    db.flush()
    row = Suggestion(
        parse_id=parse.id,
        proposed_regex=REGEX,
        suggested_account_id="acct-1",
        suggested_type="outflow",
        verdict=verdict,
        status="pending",
    )
    db.add(row)
    db.commit()
    return row.id


def test_queue_lists_every_kind(client, db_session):
    dead = _message(db_session, hours_ago=6)
    w_id = _write(db_session, dead)
    parse_dead = _message(db_session, hours_ago=5)
    p_id = _parse(db_session, parse_dead, status="dead")
    retrying = _message(db_session, hours_ago=4)
    _write(db_session, retrying, status="pending", attempts=2, last_error=TIMEOUT_ERROR)
    unparsed = _message(db_session, hours_ago=3)
    _parse(db_session, unparsed, attempts=1, last_error=None, parsed={"kind": None, "verdict": None})
    sugg = _message(db_session, status="suggestion", hours_ago=2)
    _rule(db_session)
    s_id = _suggestion(db_session, sugg)

    body = client.get("/").text
    assert "DEAD LETTER" in body
    assert f'href="/?item=w{w_id}"' in body
    assert f'href="/?item=p{p_id}"' in body
    assert "RETRYING" in body
    assert "attempt 2 of 4" in body
    # Single-kind groups name the kind in their header, not on each row.
    assert "Unparsed · 1" in body
    assert f'href="/?item=u{unparsed.id}"' in body
    assert "To approve · 1" in body
    assert f'href="/?item=s{s_id}"' in body
    # Group headers count their rows; the header counts rows plus the token row.
    assert "Failed · 3" in body
    assert '<span class="count">5</span>' in body


def test_queue_orders_rows_newest_first(client, db_session):
    old = _message(db_session, hours_ago=9)
    _write(db_session, old)
    new = _message(db_session, status="suggestion", hours_ago=1)
    _rule(db_session)
    _suggestion(db_session, new)

    body = client.get("/").text
    assert body.index("?item=s") < body.index("?item=w")


def test_token_row_pins_on_top_and_counts_waiters(client, db_session):
    m1 = _message(db_session, hours_ago=3)
    _write(db_session, m1, attempts=1, last_error=AUTH_ERROR, error_kind="auth")
    m2 = _message(db_session, hours_ago=2, sender=OTHER)
    _write(db_session, m2, attempts=1, last_error=AUTH_ERROR, error_kind="auth")
    assert app.pipeline.token_episode.mark_expired() is True

    body = client.get("/").text
    assert "TOKEN EXPIRED" in body
    assert "MCP 401 · 2 dead letters wait on it" in body
    assert '<span class="count">3</span>' in body  # two dead letters plus the pinned row
    # The pinned row sits above the item rows.
    assert body.index("TOKEN EXPIRED") < body.index("DEAD LETTER")


def test_write_dead_letter_detail(client, db_session):
    message = _message(db_session, hours_ago=6)
    _rule(db_session)
    w_id = _write(db_session, message)

    body = client.get(f"/?item=w{w_id}").text
    assert "Dead letter" in body
    assert "Securo write job" in body  # the job names its ledger (#39)
    assert "4 of 4 attempts failed" in body
    assert TIMEOUT_ERROR in body  # the last error shows in a red frame
    assert "Retry write" in body
    assert "Discard" in body
    assert "cannot write twice" in body  # the adopt note
    assert "500.00 USD" in body  # the write preview amount


def test_write_401_detail_links_the_token_row(client, db_session):
    message = _message(db_session, hours_ago=2)
    w_id = _write(db_session, message, attempts=1, last_error=AUTH_ERROR, error_kind="auth")
    app.pipeline.token_episode.mark_expired()

    body = client.get(f"/?item=w{w_id}").text
    assert "MCP 401" in body
    assert "Securo refused the token. Not retried." in body
    assert "/?item=token" in body


def test_parse_dead_letter_detail(client, db_session):
    message = _message(db_session, hours_ago=5)
    p_id = _parse(db_session, message, status="dead")

    body = client.get(f"/?item=p{p_id}").text
    assert "Dead letter" in body
    assert "LLM parse job" in body
    assert "openrouter" in body
    assert "HTTP 503" in body
    assert "Retry parse" in body
    assert "the SMS rules first, then the LLM" in body


def test_unparsed_detail_shows_rules_tried_and_output(client, db_session):
    message = _message(db_session, hours_ago=3)
    _rule(db_session)
    _parse(db_session, message, attempts=1, last_error=None, parsed={"kind": None, "verdict": None, "notes": "نص تجريبي"})

    body = client.get(f"/?item=u{message.id}").text
    assert "Unparsed SMS" in body
    # The LLM's note leads, and the raw output keeps non-Latin text readable.
    assert "“نص تجريبي”" in body
    assert body.count("نص تجريبي") == 2  # the card and the raw output
    assert "1 rule tried · none matched" in body
    assert "no match" in body
    assert "Raw LLM output" in body
    assert "Open SMS" in body
    assert "/rules/playground" in body
    assert "Dismiss" in body


def test_token_detail_lists_waiters_and_rotation(client, db_session):
    message = _message(db_session, hours_ago=3)
    _write(db_session, message, attempts=1, last_error=AUTH_ERROR, error_kind="auth")
    app.pipeline.token_episode.mark_expired()

    body = client.get("/?item=token").text
    assert "Securo token expired" in body
    assert "Rotate the token" in body
    assert "SECURO_MCP_TOKEN" in body
    assert "Retry all 1" in body
    assert f'href="/?item=w' in body  # the stopped job links to its row


def test_retry_write_resets_and_enqueues(client, db_session, enqueued):
    message = _message(db_session, hours_ago=6)
    w_id = _write(db_session, message)

    resp = client.post(f"/dead-letters/writes/{w_id}/retry", headers=HTMX)
    assert resp.status_code == 200
    assert "Retry queued" in resp.text
    assert ("write", message.id) in enqueued
    db_session.expire_all()
    write = db_session.query(Write).filter(Write.message_id == message.id).one()
    assert write.status == "pending"
    assert write.attempts == 0
    # The prior error stays as the adopt-check marker (owner decision).
    assert write.last_error == TIMEOUT_ERROR


def test_retry_write_without_js_redirects(client, db_session):
    message = _message(db_session, hours_ago=6)
    w_id = _write(db_session, message)

    resp = client.post(f"/dead-letters/writes/{w_id}/retry", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/")


def test_retry_parse_resets_and_enqueues(client, db_session, enqueued):
    message = _message(db_session, hours_ago=5)
    p_id = _parse(db_session, message, status="dead")

    resp = client.post(f"/dead-letters/parses/{p_id}/retry", headers=HTMX)
    assert resp.status_code == 200
    assert "Retry queued" in resp.text
    assert ("parse", message.id) in enqueued
    db_session.expire_all()
    parse = db_session.query(LlmParse).filter(LlmParse.message_id == message.id).one()
    assert parse.attempts == 0
    assert parse.last_error is None


def test_discard_write_leaves_the_list(client, db_session, enqueued):
    message = _message(db_session, hours_ago=6)
    w_id = _write(db_session, message)

    resp = client.post(f"/dead-letters/writes/{w_id}/discard", headers=HTMX)
    assert resp.status_code == 200
    assert "Discarded" in resp.text
    assert enqueued == []
    db_session.expire_all()
    write = db_session.query(Write).filter(Write.message_id == message.id).one()
    assert write.status == "discarded"
    assert f"w{w_id}" not in resp.text.split("hx-swap-oob")[0]  # the row left the queue


def test_discard_parse_marks_the_row(client, db_session, enqueued):
    message = _message(db_session, hours_ago=5)
    p_id = _parse(db_session, message, status="dead")

    resp = client.post(f"/dead-letters/parses/{p_id}/discard", headers=HTMX)
    assert resp.status_code == 200
    db_session.expire_all()
    parse = db_session.query(LlmParse).filter(LlmParse.message_id == message.id).one()
    assert parse.status == "discarded"
    assert message.status == "unparsed"  # the message status stays untouched


def test_dismiss_unparsed_keeps_the_message(client, db_session, enqueued):
    message = _message(db_session, hours_ago=3)
    _parse(db_session, message, attempts=1, last_error=None, parsed={"kind": None, "verdict": None})

    resp = client.post(f"/unparsed/{message.id}/dismiss", headers=HTMX)
    assert resp.status_code == 200
    db_session.expire_all()
    parse = db_session.query(LlmParse).filter(LlmParse.message_id == message.id).one()
    assert parse.status == "dismissed"
    assert message.status == "unparsed"


def test_unparsed_row_shows_the_sms_and_a_hover_dismiss(client, db_session, enqueued):
    message = _message(db_session, hours_ago=3)
    _parse(db_session, message, attempts=1, last_error=None, parsed={"kind": None, "verdict": None})

    page = client.get("/").text
    assert f'<span class="sms">{message.body}</span>' in page
    assert f'action="/unparsed/{message.id}/dismiss"' in page


def test_quiet_dismiss_swaps_only_the_queue(client, db_session, enqueued):
    open_msg = _message(db_session, hours_ago=2)
    _parse(db_session, open_msg, attempts=1, last_error=None, parsed={"kind": None, "verdict": None})
    junk = _message(db_session, hours_ago=3)
    _parse(db_session, junk, attempts=1, last_error=None, parsed={"kind": None, "verdict": None})

    # Dismissing a row that is not open returns the queue alone, still
    # highlighting the open row, with the dismissed row gone.
    resp = client.post(
        f"/unparsed/{junk.id}/dismiss",
        data={"quiet": "1", "selected": f"u{open_msg.id}"},
        headers=HTMX,
    )
    assert resp.status_code == 200
    assert 'id="queue-pane"' in resp.text
    assert 'id="pane-det"' not in resp.text
    assert f"/?item=u{junk.id}" not in resp.text
    assert 'class="sel dx"' in resp.text
    db_session.expire_all()
    parse = db_session.query(LlmParse).filter(LlmParse.message_id == junk.id).one()
    assert parse.status == "dismissed"


def test_retry_all_requeues_every_stopped_job(client, db_session, enqueued):
    m1 = _message(db_session, hours_ago=3)
    w1 = _write(db_session, m1, attempts=1, last_error=AUTH_ERROR, error_kind="auth")
    m2 = _message(db_session, hours_ago=2, sender=OTHER)
    p2 = _parse(db_session, m2, attempts=1, last_error=AUTH_ERROR, error_kind="auth", status="dead")
    # A timeout dead letter is not stopped by the token: it stays.
    m3 = _message(db_session, hours_ago=1)
    _write(db_session, m3)
    app.pipeline.token_episode.mark_expired()

    resp = client.post("/token/retry-all", follow_redirects=False)
    assert resp.status_code == 303
    assert ("write", m1.id) in enqueued
    assert ("parse", m2.id) in enqueued
    assert ("write", m3.id) not in enqueued
    db_session.expire_all()
    assert db_session.get(Write, w1).status == "pending"
    assert db_session.query(LlmParse).filter(LlmParse.message_id == m2.id).one().attempts == 0


def test_stale_deep_link_says_the_item_gone(client, db_session):
    body = client.get("/?item=w99999").text
    assert "no longer waiting" in body


def test_bad_item_key_is_404(client, db_session):
    assert client.get("/?item=zzz9").status_code == 404


def test_refund_row_shows_money_in_without_minus(client, db_session):
    # Owner decision #19: a refund reads as money in; a minus the SMS
    # carries is dropped from every refund display.
    message = _message(
        db_session,
        status="suggestion",
        body="Refund -42.00 USD from CAFE on 15-06-26",
    )
    parse = LlmParse(message_id=message.id, provider="openrouter", parsed={})
    db_session.add(parse)
    db_session.flush()
    regex = (
        r"Refund (?P<amount>-[\d.]+) (?P<currency>\w{3}) from (?P<payee>.+)"
        r" on (?P<day>\d{2})-(?P<month>\d{2})-(?P<year>\d{2})"
    )
    db_session.add(
        Suggestion(
            parse_id=parse.id,
            proposed_regex=regex,
            suggested_account_id="acct-1",
            suggested_type="refund",
            verdict="new",
            status="pending",
        )
    )
    db_session.commit()

    body = client.get("/").text
    # The queue row's amount is money in; the highlighted SMS body still shows
    # the raw capture (it quotes what the SMS said).
    amounts = re.findall(r'<span class="amt">([^<]*)</span>', body)
    assert amounts == ["42.00 USD"]

def test_write_dead_letter_without_transaction_says_what_is_true(client, db_session):
    # A dead letter that could not build a transaction says so plainly; the
    # "Securo did not answer" line would be a false story (#Oracle 7).
    message = _message(db_session, hours_ago=6)
    _rule(db_session)
    w_id = _write(
        db_session, message,
        last_error="no transaction stored for this message",
        error_kind="no_transaction",
    )

    body = client.get(f"/?item=w{w_id}").text
    assert "No transaction could be built from this SMS with the current rules." in body
    assert "Securo did not answer" not in body


def test_retry_write_panel_shows_the_stored_transactions_account(client, db_session, enqueued, monkeypatch):
    # The panel names the account the job will send: the stored transaction's
    # (#8), not the current rule's, which a later edit may have changed.
    message = _message(db_session, hours_ago=6)
    _rule(db_session)
    w_id = _write(db_session, message)
    write = db_session.query(Write).filter(Write.id == w_id).one()
    write.account_id = "acct-2"
    db_session.add(ParsedTransaction(
        message_id=message.id, type="outflow", date="2026-06-15",
        amount=Decimal("500.00"), currency="USD", description="CAFE", payee="CAFE",
    ))
    db_session.commit()

    resp = client.post(f"/dead-letters/writes/{w_id}/retry", headers=HTMX)
    assert resp.status_code == 200
    assert "acct-2" in resp.text  # the stored account, unnamed in the list
    assert "Everyday Card" not in resp.text  # the current rule's account


@pytest.fixture
def enqueued_ledgers(monkeypatch):
    # Records the ledger each re-enqueued write goes to.
    calls = []
    monkeypatch.setattr(
        app.pipeline.jobs, "enqueue_write",
        lambda mid, ledger_name="securo", **_: calls.append((mid, ledger_name)),
    )
    return calls


def _two_ledger_writes(db):
    """One SMS with a succeeded Securo write and a dead Sure write."""
    message = _message(db, hours_ago=6)
    db.add(Write(message_id=message.id, ledger="securo", status="succeeded", attempts=1,
                 ledger_transaction_id="securo-txn-1"))
    sure = Write(message_id=message.id, ledger="sure", status="dead", attempts=4,
                 last_error=TIMEOUT_ERROR, error_kind="timeout")
    db.add(sure)
    db.commit()
    return message, sure.id


def _rows(db, message_id):
    db.expire_all()
    return {w.ledger: w for w in db.query(Write).filter(Write.message_id == message_id)}


def test_retry_acts_on_the_dead_rows_own_ledger(client, db_session, enqueued_ledgers):
    message, sure_id = _two_ledger_writes(db_session)

    resp = client.post(f"/dead-letters/writes/{sure_id}/retry", headers=HTMX)

    # Only the Sure row resets, and the job is queued for Sure.
    assert resp.status_code == 200
    rows = _rows(db_session, message.id)
    assert (rows["sure"].status, rows["sure"].attempts) == ("pending", 0)
    assert (rows["securo"].status, rows["securo"].attempts) == ("succeeded", 1)
    assert enqueued_ledgers == [(message.id, "sure")]


def test_discard_acts_on_the_dead_rows_own_ledger(client, db_session, enqueued_ledgers):
    message, sure_id = _two_ledger_writes(db_session)

    resp = client.post(f"/dead-letters/writes/{sure_id}/discard", headers=HTMX)

    # Only the Sure row is discarded; nothing is queued.
    assert resp.status_code == 200
    rows = _rows(db_session, message.id)
    assert rows["sure"].status == "discarded"
    assert rows["securo"].status == "succeeded"
    assert enqueued_ledgers == []


def test_inbox_retries_are_owner_started_writes(client, db_session, monkeypatch):
    # Inbox Retry and Retry all queue writes the owner started, so they
    # never carry the automatic flag and push no dead letter (#27, #42).
    flags = []
    monkeypatch.setattr(
        app.pipeline.jobs, "enqueue_write",
        lambda mid, ledger_name="securo", automatic=False, **_: flags.append(automatic),
    )
    message = _message(db_session, hours_ago=6)
    w_id = _write(db_session, message)
    client.post(f"/dead-letters/writes/{w_id}/retry", headers=HTMX)

    stopped = _message(db_session, hours_ago=3)
    _write(db_session, stopped, attempts=1, last_error=AUTH_ERROR, error_kind="auth")
    app.pipeline.token_episode.mark_expired()
    client.post("/token/retry-all", follow_redirects=False)

    assert flags == [False, False]
