"""Suggestion inbox routes (#18): the queue, the detail pane, and the two
decisions, in the TestClient pattern the other UI suites use. The account and
category pickers and the write queue are stubbed; no Securo endpoint is
contacted.

Synthetic senders, regexes, and ids only; the repo is public.
"""

import json

import pytest
from fastapi.testclient import TestClient
from markupsafe import escape

import app.web.inbox.panes as panes
import app.web.inbox.routes as routes
import app.main as main_module
import app.securo.lists
from app.db import db_session

from app.models import LlmParse, Message, Rule, Suggestion
from helpers import serve_stub
from stubs.stub_llm import StubLlmState, make_stub_llm_app

# Synthetic; the repo is public, never real account names or ids.
ACCOUNTS = [{"id": "acct-1", "name": "Everyday Card"}, {"id": "acct-2", "name": "Travel"}]
CATEGORIES = [{"id": "cat-1", "name": "Groceries"}]
SENDER = "ALERTS-BANK"
REGEX = r"charged (?P<amount>[\d.]+) (?P<currency>\w{3}) at (?P<payee>.+) on (?P<day>\d{2})-(?P<month>\d{2})-(?P<year>\d{2,4})"
BODY = "Card 1234 charged 500.00 USD at CAFE on 15-06-26"
NESTED = r"charged (?P<amount>(\d+,?)+)"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("SECURO_MCP_URL", "http://stub/mcp")
    monkeypatch.setenv("SECURO_MCP_TOKEN", "t")
    monkeypatch.setattr(app.securo.lists, "accounts", lambda: (ACCOUNTS, True))
    monkeypatch.setattr(app.securo.lists, "categories", lambda: (CATEGORIES, True))


@pytest.fixture
def writes(monkeypatch):
    """Record enqueue_write calls instead of touching Redis."""
    enqueued = []
    monkeypatch.setattr(
        routes.jobs, "enqueue_write", lambda mid, ledger_name="securo", **_: enqueued.append(mid)
    )
    return enqueued


@pytest.fixture
def parses(monkeypatch):
    """Record enqueue_parse calls instead of touching Redis."""
    enqueued = []
    monkeypatch.setattr(routes.jobs, "enqueue_parse", enqueued.append)
    return enqueued


@pytest.fixture
def client(db_session):
    return TestClient(main_module.app)


def seed(db, *, regex=REGEX, verdict="new", kind="outflow", account="acct-1", category="", sender=SENDER, body=BODY):
    """One pending suggestion with its message and parse row."""
    message = Message(sender=sender, body=body, status="suggestion")
    db.add(message)
    db.flush()
    parse = LlmParse(
        message_id=message.id,
        provider="openrouter",
        parsed={"proposed_regex": regex, "verdict": verdict},
    )
    db.add(parse)
    db.flush()
    suggestion = Suggestion(
        parse_id=parse.id,
        proposed_regex=regex,
        suggested_account_id=account,
        suggested_type=kind,
        suggested_category=category,
        verdict=verdict,
        status="pending",
    )
    db.add(suggestion)
    db.commit()
    return suggestion.id, message.id


def test_home_lists_the_queue_newest_first(client, db_session):
    first, _ = seed(db_session)
    older = Message(sender=SENDER, body=BODY, status="suggestion")
    db_session.add(older)
    db_session.flush()
    older_parse = LlmParse(message_id=older.id, parsed={})
    db_session.add(older_parse)
    db_session.flush()
    db_session.add(
        Suggestion(
            parse_id=older_parse.id,
            proposed_regex=REGEX,
            suggested_type="outflow",
            verdict="format_variation",
            status="pending",
        )
    )
    db_session.commit()

    body = client.get("/").text
    assert "ALERTS-BANK" in body
    assert "To approve · 2" in body
    assert "500.00 USD" in body  # the newest row carries the amount
    assert 'href="/" class="on"' in body  # the rail marks / active
    assert '<i class="dotc"></i>' in body  # the queue dot shows with pending work


def test_empty_queue(client):
    body = client.get("/").text
    assert body.count("Inbox empty.") == 2  # queue pane and detail pane


def test_item_selects_a_row(client, db_session):
    sid, _ = seed(db_session)
    body = client.get(f"/?item=s{sid}").text
    assert f'href="/?item=s{sid}"' in body
    assert "aria-current" in body


def test_detail_renders_the_review(client, db_session):
    sid, mid = seed(db_session, category="Groceries")
    body = client.get(f"/suggestions/{sid}", headers={"hx-request": "true"}).text
    assert SENDER in body
    assert "received " in body
    assert "LLM · openrouter" in body
    assert "New" in body  # verdict badge
    assert 'name="regex"' in body
    assert 'name="category_id"' not in body  # rules carry no category (#21)
    assert 'name="to_account_id"' in body
    assert "THIS SMS" in body  # the test run tags the originating message
    assert f"/sms?sms={mid}" not in body  # the review form carries no done links
    # The queue follows the selection out of band (design: .sel moves).
    assert 'hx-swap-oob="true"' in body
    assert f'href="/?item=s{sid}"' in body
    assert "aria-current" in body


def test_fragment_route_reload_lands_on_the_full_page(client, db_session):
    # A plain reload of a fragment route has no CSS; it must land on the inbox.
    sid, _ = seed(db_session)
    resp = client.get(f"/suggestions/{sid}", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == f"/?item=s{sid}"


def test_row_click_pushes_the_full_page_url(client, db_session):
    # The address bar must hold a URL that reloads as the whole page.
    sid, _ = seed(db_session)
    body = client.get("/").text
    assert f'hx-push-url="/?item=s{sid}"' in body
    assert 'hx-push-url="true"' not in body


def test_invalid_regex_state(client, db_session):
    sid, _ = seed(db_session, regex=NESTED)
    body = client.get(f"/suggestions/{sid}", headers={"hx-request": "true"}).text
    assert "Nested quantifiers" in body  # the shared validator's message
    assert "Not run" in body  # the test run stays off
    assert "disabled" in body  # Approve is off


def test_approve_creates_the_rule_and_reports(client, db_session, parses):
    sid, mid = seed(db_session)
    resp = client.post(
        f"/suggestions/{sid}/approve",
        data={"regex": REGEX, "rule_type": "outflow", "account_id": "acct-1"},
        headers={"hx-request": "true"},
    )
    assert resp.status_code == 200
    assert "Approved · rule 1" in resp.text
    assert "re-ran through the rule engine" in resp.text
    # The queue row leaves in the same response, out of band.
    assert 'hx-swap-oob="true"' in resp.text
    assert "Inbox empty." in resp.text
    # The parse job is queued after the commit, for the originating message.
    assert parses == [mid]
    assert db_session.query(Rule).count() == 1


def test_approve_reruns_matching_messages(client, db_session, parses):
    sid, mid = seed(db_session)
    match = Message(sender=SENDER, body=BODY.replace("CAFE", "KIOSK"), status="unparsed")
    db_session.add(match)
    db_session.flush()
    match_parse = LlmParse(message_id=match.id, parsed={})
    db_session.add(match_parse)
    db_session.flush()
    db_session.add(
        Suggestion(
            parse_id=match_parse.id,
            proposed_regex=REGEX,
            suggested_type="outflow",
            status="pending",
        )
    )
    db_session.commit()

    resp = client.post(
        f"/suggestions/{sid}/approve",
        data={"regex": REGEX, "rule_type": "outflow", "account_id": "acct-1"},
        headers={"hx-request": "true"},
    )
    assert resp.status_code == 200
    assert sorted(parses) == sorted([mid, match.id])  # approval enqueues parse, not write
    assert "1 other message" in resp.text  # the re-run count is reported


def test_approve_without_account_is_422(client, db_session):
    sid, _ = seed(db_session, account="")
    resp = client.post(
        f"/suggestions/{sid}/approve",
        data={"regex": REGEX, "rule_type": "outflow", "account_id": ""},
        headers={"hx-request": "true"},
    )
    assert resp.status_code == 422
    assert "Pick a Securo account" in resp.text


def test_approve_with_invalid_regex_is_422(client, db_session):
    sid, _ = seed(db_session)
    resp = client.post(
        f"/suggestions/{sid}/approve",
        data={"regex": NESTED, "rule_type": "outflow", "account_id": "acct-1"},
        headers={"hx-request": "true"},
    )
    assert resp.status_code == 422
    assert "Nested quantifiers" in resp.text
    assert escape(NESTED) in resp.text  # the owner's edit stays in the textarea


def test_approve_refuses_a_regex_that_yields_no_transaction(client, db_session, writes):
    # The regex passes the group check but matches nothing in its own SMS:
    # the engine cannot build a transaction, so the decision is refused.
    sid, _ = seed(db_session)
    resp = client.post(
        f"/suggestions/{sid}/approve",
        data={
            "regex": r"charged (?P<amount>[a-z]+) (?P<currency>\w{3}) at (?P<payee>.+) on (?P<day>\d{2})-(?P<month>\d{2})-(?P<year>\d{2,4})",
            "rule_type": "outflow",
            "account_id": "acct-1",
        },
        headers={"hx-request": "true"},
    )
    assert resp.status_code == 422
    assert "does not produce a transaction" in resp.text
    assert db_session.query(Rule).count() == 0
    assert writes == []


def test_approve_rejects_a_stale_account(client, db_session):
    sid, _ = seed(db_session)
    resp = client.post(
        f"/suggestions/{sid}/approve",
        data={"regex": REGEX, "rule_type": "outflow", "account_id": "acct-99"},
        headers={"hx-request": "true"},
    )
    assert resp.status_code == 422
    assert db_session.query(Rule).count() == 0


def test_approve_stores_a_transfer_rule(client, db_session, parses):
    sid, _ = seed(db_session)
    resp = client.post(
        f"/suggestions/{sid}/approve",
        data={"regex": REGEX, "rule_type": "outflow", "account_id": "acct-1", "to_account_id": "acct-2"},
        headers={"hx-request": "true"},
    )
    assert resp.status_code == 200
    rule = db_session.query(Rule).one()
    assert rule.securo_to_account_id == "acct-2"
    assert rule.is_transfer is True


def test_approve_refuses_a_transfer_to_the_same_account(client, db_session, parses):
    sid, _ = seed(db_session)
    resp = client.post(
        f"/suggestions/{sid}/approve",
        data={"regex": REGEX, "rule_type": "outflow", "account_id": "acct-1", "to_account_id": "acct-1"},
        headers={"hx-request": "true"},
    )
    assert resp.status_code == 422
    assert db_session.query(Rule).count() == 0
    assert parses == []


def test_reject_reports_and_is_final(client, db_session, writes):
    sid, mid = seed(db_session)
    resp = client.post(
        f"/suggestions/{sid}/reject",
        headers={"hx-request": "true"},
    )
    assert resp.status_code == 200
    assert "Rejected · no rule created" in resp.text
    assert "Inbox empty." in resp.text
    assert writes == []  # rejection never writes
    db_session.expire_all()  # the decision committed in the route's own session
    assert db_session.get(Message, mid).status == "rejected"
    assert db_session.query(Rule).count() == 0


def test_decisions_redirect_without_js(client, db_session, parses):
    sid1, mid1 = seed(db_session)
    # A different sender: approving sid1 supersedes same-sender suggestions.
    sid2, _ = seed(db_session, regex=REGEX.replace(r"\w{3}", r"[A-Z]{3}"), sender="SHOPS-STORE")
    resp = client.post(
        f"/suggestions/{sid1}/approve",
        data={"regex": REGEX, "rule_type": "outflow", "account_id": "acct-1"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == f"/?item=s{sid2}"  # the other pending stays
    # The plain form post must not lose the parse jobs (AC2 without JS).
    assert parses == [mid1]

    resp = client.post(f"/suggestions/{sid2}/reject", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/"  # the queue is empty after the decision


def test_captured_currency_is_escaped(client, db_session):
    # The regex is owner-editable: a currency group can carry HTML. The queue
    # and the test run must render it as text, never as markup.
    payload = "<svg onload=alert(1)>"
    body = f"charged 5 {payload} at Y on 01-06-26"
    sid, _ = seed(
        db_session,
        sender="CAPS-TEST",
        body=body,
        regex=r"charged (?P<amount>[\d]+) (?P<currency>.+) at (?P<payee>.+) on (?P<day>\d{2})-(?P<month>\d{2})-(?P<year>\d{2,4})",
    )
    out = client.get(f"/?item=s{sid}").text
    assert payload not in out
    assert "&lt;svg" in out  # the escaped form shows in summary and test rows


def test_approve_twice_reports_the_recorded_decision(client, db_session, parses):
    # Two tabs: the second decision must not race the unique index or the queue.
    sid, mid = seed(db_session)
    first = client.post(
        f"/suggestions/{sid}/approve",
        data={"regex": REGEX, "rule_type": "outflow", "account_id": "acct-1"},
        headers={"hx-request": "true"},
    )
    assert "Approved · rule 1" in first.text
    second = client.post(
        f"/suggestions/{sid}/approve",
        data={"regex": REGEX, "rule_type": "outflow", "account_id": "acct-1"},
        headers={"hx-request": "true"},
    )
    assert second.status_code == 200
    assert "Approved in another tab" in second.text
    assert parses == [mid]  # the second decision enqueues nothing
    assert db_session.query(Rule).count() == 1

# --- Ask LLM again ----------------------------------------------------------


@pytest.fixture
def stub_llm(monkeypatch):
    """Stub OpenAI-compatible provider; the only LLM provider configured."""
    for name in ("LLM_OPENROUTER_API_KEY", "LLM_OPENROUTER_MODEL"):
        monkeypatch.delenv(name, raising=False)
    state = StubLlmState()
    thread, server, port = serve_stub(make_stub_llm_app(state))
    monkeypatch.setenv("LLM_OPENAI_BASE_URL", f"http://127.0.0.1:{port}/v1")
    monkeypatch.setenv("LLM_OPENAI_API_KEY", "synthetic-stub-key")
    monkeypatch.setenv("LLM_OPENAI_MODEL", "stub-model")
    yield state
    server.should_exit = True
    thread.join(timeout=5)


def test_ask_again_replaces_a_failing_regex(client, db_session, stub_llm):
    # The stored regex misses its SMS; the LLM hears why and answers a fix.
    broken = r"charged (?P<amount>[\d.]+) (?P<currency>\w{3}) at (?P<payee>.+) in"
    sid, _ = seed(db_session, regex=broken)
    stub_llm.responses = [json.dumps({"proposed_regex": REGEX})]
    resp = client.post(
        f"/suggestions/{sid}/ask-again",
        data={"regex": broken, "rule_type": "outflow", "account_id": "acct-1"},
        headers={"hx-request": "true"},
    )
    assert resp.status_code == 200
    prompt = stub_llm.calls[0]["messages"][1]["content"]
    assert broken in prompt
    assert "does not match this SMS" in prompt
    assert "New regex from openai." in resp.text
    assert "500.00 USD" in resp.text  # the write preview runs on the new regex
    db_session.expire_all()
    assert db_session.get(Suggestion, sid).proposed_regex == REGEX


def test_ask_again_llm_error_keeps_the_regex(client, db_session, stub_llm):
    sid, _ = seed(db_session)
    stub_llm.responses = ["not json at all"]
    resp = client.post(
        f"/suggestions/{sid}/ask-again",
        data={"regex": "keep-me", "rule_type": "outflow", "account_id": "acct-1"},
        headers={"hx-request": "true"},
    )
    assert resp.status_code == 422
    assert "Try again, or edit the regex by hand." in resp.text
    assert "keep-me" in resp.text
    db_session.expire_all()
    assert db_session.get(Suggestion, sid).proposed_regex == REGEX
