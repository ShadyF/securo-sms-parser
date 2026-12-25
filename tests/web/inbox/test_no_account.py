"""No-account refusals in the Inbox (#40): one pinned row per rule, one
notification per row, the rule-save offer, and Retry all / Discard all.

Stub ledgers stand in for Securo and Sure, so the real jobs and routes run
with no endpoint called. Synthetic senders, accounts and payees only; the
repo is public.
"""

import threading
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

import app.ledger
import app.main as main_module
import app.pipeline.jobs as jobs
import app.pipeline.notify
from app.db import get_engine
from app.db import db_session as app_db_session
from app.ledger import SECURO, SURE, WriteResult
from app.models import AppSetting, Message, Rule, Write
from app.pipeline import categorize, no_account
from app.web.inbox import keys
from app.web.inbox import queue as inbox_queue

SENDER = "ALERTS-BANK"
OTHER_SENDER = "CARD-NOTES"
REGEX = r"Paid (?P<amount>\d+) at (?P<payee>.+)"
BODY = "Paid 4321 at SYNTHETIC GROCER"
SURE_ACCOUNTS = [{"id": "sure-acct-1", "name": "Bank A Current"}]
SECURO_ACCOUNTS = [{"id": "securo-acct-1", "name": "Everyday Card"}]


class StubLedger:
    """Answers its account list and records every write it receives."""

    def __init__(self, name: str, label: str, accounts: list):
        self.name = name
        self.label = label
        self._accounts = accounts
        self.writes = []

    def accounts(self):
        return self._accounts, True

    def categories(self):
        return [], True

    def reference_lists(self):
        return [], self._accounts

    def transfer_category_id(self, categories):
        return None

    def write(self, transaction, message_id, check_existing, claimed):
        self.writes.append(transaction)
        return WriteResult(f"{self.name}-txn-{message_id}")


@pytest.fixture
def ledgers(monkeypatch, db_session):
    """Both ledgers keyed and stubbed, Sure active, no categorization."""
    monkeypatch.setenv("SECURO_MCP_URL", "http://securo.example.test/mcp")
    monkeypatch.setenv("SECURO_MCP_TOKEN", "synthetic-token")
    monkeypatch.setenv("SURE_API_URL", "http://sure.example.test")
    monkeypatch.setenv("SURE_API_KEY", "sure-key-synthetic")
    stubs = {
        SECURO: StubLedger(SECURO, "Securo", SECURO_ACCOUNTS),
        SURE: StubLedger(SURE, "Sure", SURE_ACCOUNTS),
    }
    for key, stub in stubs.items():
        monkeypatch.setitem(app.ledger._registry, key, lambda stub=stub: stub)
    monkeypatch.setattr(categorize, "categorization_enabled", lambda session: False)
    db_session.add(AppSetting(key="active_ledger", value=SURE))
    db_session.commit()
    return stubs


@pytest.fixture
def enqueued(monkeypatch):
    """Every write job put on the queue, as (message id, ledger)."""
    calls = []
    monkeypatch.setattr(
        jobs,
        "enqueue_write",
        lambda mid, ledger_name=SECURO, automatic=False: calls.append(
            (mid, ledger_name, automatic) if automatic else (mid, ledger_name)
        ),
    )
    return calls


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


def _rule(session, sender: str = SENDER, **accounts) -> Rule:
    """A rule with only a Securo account unless told otherwise."""
    fields = {"securo_account_id": "securo-acct-1", **accounts}
    rule = Rule(sender=sender, position=1, regex=REGEX, type="outflow", **fields)
    session.add(rule)
    session.commit()
    return rule


def _refused_sms(session, sender: str = SENDER, minutes_ago: int = 0) -> int:
    """One SMS through the real parse and write jobs; returns the message id."""
    message = Message(
        sender=sender, body=BODY, status="accepted",
        received_at=datetime.now(timezone.utc) - timedelta(minutes=minutes_ago),
    )
    session.add(message)
    session.commit()
    jobs.parse_message(message.id)
    jobs.write_message(message.id, SURE, automatic=True)
    return message.id


def _sure_write(session, message_id: int) -> Write:
    session.expire_all()
    return session.query(Write).filter_by(message_id=message_id, ledger=SURE).one()


def _no_private_data(calls) -> None:
    """Notifications never carry SMS text, amounts, payees or account names."""
    for title, body, _, click in calls:
        text = f"{title} {body} {click}"
        for private in (BODY, "4321", "SYNTHETIC GROCER", "sure-acct-1", "securo-acct-1",
                        "Bank A Current", "Everyday Card"):
            assert private not in text


# --- the pinned row ---


def test_refusals_of_one_rule_share_one_pinned_row(db_session, ledgers, enqueued, pushed):
    rule = _rule(db_session)
    first = _refused_sms(db_session, minutes_ago=30)
    _refused_sms(db_session)

    # Both SMS are refused as no-account dead letters; nothing reached Sure.
    assert _sure_write(db_session, first).error_kind == "no_account"
    assert ledgers[SURE].writes == []

    # One pinned row for the rule; neither SMS has a row of its own.
    [row] = inbox_queue.no_account_conditions(db_session)
    assert row["key"] == keys.no_account_key(SURE, rule.id)
    assert f"{row['title']} {row['reason']} · {row['summary']}" == (
        f"Rule #{rule.id} · {SENDER} has no Sure account · 2 SMS waiting"
    )
    assert row["age"] == "30m"
    assert inbox_queue.items(db_session) == []


def test_each_rule_and_ledger_gets_its_own_row(db_session, ledgers, enqueued, pushed):
    _rule(db_session)
    _rule(db_session, sender=OTHER_SENDER)
    _refused_sms(db_session)
    _refused_sms(db_session, sender=OTHER_SENDER)

    rows = inbox_queue.no_account_conditions(db_session)
    assert [(r["ledger"], r["title"].split(" · ")[1]) for r in rows] == [
        (SURE, SENDER), (SURE, OTHER_SENDER),
    ]


def test_a_refusal_of_a_deleted_rule_stays_an_ordinary_dead_letter(
    db_session, ledgers, enqueued, pushed
):
    rule = _rule(db_session)
    message_id = _refused_sms(db_session)
    db_session.delete(rule)
    db_session.commit()

    # No rule to fix: no pinned row, and the write keeps its own row.
    assert inbox_queue.no_account_conditions(db_session) == []
    [item] = inbox_queue.items(db_session)
    assert item["key"] == keys.write_key(_sure_write(db_session, message_id).id)
    assert item["summary"] == "Sure write · no account · stopped at once"


def test_inbox_page_pins_the_row_and_its_pane_links_the_rule(db_session, ledgers, enqueued, pushed, client):
    rule = _rule(db_session)
    _refused_sms(db_session)
    _refused_sms(db_session)
    key = keys.no_account_key(SURE, rule.id)

    # The Inbox opens the pinned row when nothing else waits.
    html = client.get("/").text
    assert f'href="/?item={key}"' in html
    assert "has no Sure account · 2 SMS waiting" in html

    # The pane links the rule editor and offers Retry all and Discard all.
    pane = client.get(f"/no-account/sure/{rule.id}", headers={"hx-request": "1"}).text
    assert f'href="/rules?sender={SENDER}&amp;rule={rule.id}"' in pane
    assert "Retry all 2" in pane
    assert "Discard all 2" in pane
    assert f'action="/no-account/sure/{rule.id}/retry-all"' in pane
    assert f'action="/no-account/sure/{rule.id}/discard-all"' in pane

    # A direct load of the fragment lands on the full page with it selected.
    direct = client.get(f"/no-account/sure/{rule.id}", follow_redirects=False)
    assert direct.headers["location"] == f"/?item={key}"


def test_a_bad_refusal_link_is_refused(client, db_session):
    assert client.get("/no-account/ledgerx/1").status_code == 404
    assert client.get("/?item=noacct-ledgerx-1").status_code == 404
    assert client.get("/?item=noacct-sure-\u00b2").status_code == 404


def test_a_row_that_emptied_opens_the_gone_panel(db_session, ledgers, enqueued, pushed, client):
    rule = _rule(db_session)
    message_id = _refused_sms(db_session)
    jobs.discard_write(db_session, message_id, SURE)
    db_session.commit()
    html = client.get(f"/?item=noacct-sure-{rule.id}").text
    assert "This item is no longer waiting" in html


def test_retry_all_from_a_stale_tab_or_without_javascript(db_session, ledgers, enqueued, pushed, client):
    rule = _rule(db_session)
    _refused_sms(db_session)

    # A plain form post lands on the Inbox; a second click finds nothing.
    first = client.post(f"/no-account/sure/{rule.id}/retry-all", follow_redirects=False)
    assert first.status_code == 303
    stale = client.post(f"/no-account/sure/{rule.id}/retry-all", headers={"hx-request": "1"})
    assert "This item is no longer waiting" in stale.text


# --- the notification ---


def test_only_the_first_refusal_of_a_rule_notifies(db_session, ledgers, enqueued, pushed):
    rule = _rule(db_session)
    _refused_sms(db_session)

    # One normal-priority notification naming the rule, sender and ledger.
    assert pushed == [
        (
            f"No Sure account · {SENDER}",
            f"Rule #{rule.id} has no Sure account. Its SMS wait in the Inbox until "
            "you add one and write them.",
            app.pipeline.notify.NORMAL,
            f"https://sms.example.test/?item=noacct-sure-{rule.id}",
        )
    ]

    # Later SMS of the same rule join the row silently.
    _refused_sms(db_session)
    _refused_sms(db_session)
    assert len(pushed) == 1
    _no_private_data(pushed)


def test_a_new_row_after_the_old_one_left_notifies_again(db_session, ledgers, enqueued, pushed):
    _rule(db_session)
    first = _refused_sms(db_session)

    # The owner discards the row; the next refusal opens a new one.
    jobs.discard_write(db_session, first, SURE)
    db_session.commit()
    _refused_sms(db_session)
    assert len(pushed) == 2


def test_a_retry_that_is_refused_again_stays_silent(db_session, ledgers, enqueued, pushed):
    rule = _rule(db_session)
    message_id = _refused_sms(db_session)
    pushed.clear()

    # Retry all with the rule still lacking a Sure account: the owner
    # started it, so the refusal sends nothing and the row comes back.
    assert jobs.retry_no_account(db_session, SURE, rule.id) == [message_id]
    db_session.commit()
    jobs.write_message(message_id, SURE)
    assert pushed == []
    assert len(no_account.waiting(db_session, SURE, rule.id)) == 1


def test_two_refusals_that_race_for_a_new_row_open_it_once(db_session, ledgers, enqueued):
    # Two parsed SMS of one rule, both still waiting for their write job.
    rule = _rule(db_session)
    message_ids = []
    for _ in range(2):
        message = Message(sender=SENDER, body=BODY, status="accepted",
                          received_at=datetime.now(timezone.utc))
        db_session.add(message)
        db_session.commit()
        jobs.parse_message(message.id)
        message_ids.append(message.id)

    # The first refusal holds the rule's lock while the second one starts.
    first_session = Session(bind=get_engine())
    opened = {}
    worker = None
    try:
        opened["first"] = no_account.refuse(first_session, message_ids[0], SURE, "Sure")

        def second():
            with app_db_session() as session:
                opened["second"] = no_account.refuse(session, message_ids[1], SURE, "Sure")

        worker = threading.Thread(target=second)
        worker.start()
        worker.join(timeout=1)
        assert worker.is_alive(), "the second refusal must wait for the rule lock"

        # Once the first commits, the second sees its row and joins it.
        first_session.commit()
        worker.join(timeout=10)
    finally:
        # Never leave the second thread running past the test.
        first_session.close()
        if worker is not None:
            worker.join(timeout=10)
    assert opened == {"first": rule.id, "second": None}


def test_a_new_sms_during_retry_all_joins_the_row_silently(db_session, ledgers, enqueued, pushed):
    rule = _rule(db_session)
    _refused_sms(db_session)
    pushed.clear()

    # Retry all put the waiting SMS back on the queue; a new SMS is refused
    # before that retry ran. The row still stands, so nothing is pushed.
    jobs.retry_no_account(db_session, SURE, rule.id)
    db_session.commit()
    _refused_sms(db_session)
    assert pushed == []


def test_an_owner_started_write_never_notifies(db_session, ledgers, enqueued, pushed):
    # A write job without the automatic flag, as bulk and manual writes
    # will start them (#42), refuses without a push.
    _rule(db_session)
    message = Message(sender=SENDER, body=BODY, status="accepted",
                      received_at=datetime.now(timezone.utc))
    db_session.add(message)
    db_session.commit()
    jobs.parse_message(message.id)
    jobs.write_message(message.id, SURE)
    assert _sure_write(db_session, message.id).error_kind == "no_account"
    assert pushed == []


def test_parse_marks_its_write_job_automatic(db_session, ledgers, enqueued):
    _rule(db_session)
    message = Message(sender=SENDER, body=BODY, status="accepted",
                      received_at=datetime.now(timezone.utc))
    db_session.add(message)
    db_session.commit()
    jobs.parse_message(message.id)
    assert enqueued == [(message.id, SURE, True)]


def test_a_transfer_without_its_destination_is_refused_into_the_row(
    db_session, ledgers, enqueued, pushed
):
    # A Sure source account but no Sure destination: no account for Sure.
    rule = _rule(db_session, sure_account_id="sure-acct-1", is_transfer=True,
                 securo_to_account_id="securo-acct-2")
    _refused_sms(db_session)
    [row] = inbox_queue.no_account_conditions(db_session)
    assert row["key"] == keys.no_account_key(SURE, rule.id)
    assert len(pushed) == 1


def test_a_securo_refusal_gets_a_securo_row(db_session, ledgers, enqueued, pushed):
    # Securo active, and the rule has only a Sure account.
    db_session.query(AppSetting).filter_by(key="active_ledger").update({"value": SECURO})
    db_session.commit()
    rule = _rule(db_session, securo_account_id=None, sure_account_id="sure-acct-1")
    message = Message(sender=SENDER, body=BODY, status="accepted",
                      received_at=datetime.now(timezone.utc))
    db_session.add(message)
    db_session.commit()
    jobs.parse_message(message.id)
    jobs.write_message(message.id, SECURO, automatic=True)

    [row] = inbox_queue.no_account_conditions(db_session)
    assert (row["key"], row["reason"]) == (keys.no_account_key(SECURO, rule.id), "has no Securo account")
    assert pushed[0][0] == f"No Securo account · {SENDER}"


# --- Retry all and Discard all ---


def test_retry_all_writes_every_sms_with_the_rules_current_account(
    db_session, ledgers, enqueued, pushed, client
):
    rule = _rule(db_session)
    ids = [_refused_sms(db_session), _refused_sms(db_session)]
    enqueued.clear()

    # The owner gives the rule a Sure account, then uses Retry all.
    rule.sure_account_id = "sure-acct-1"
    db_session.commit()
    resp = client.post(f"/no-account/sure/{rule.id}/retry-all", headers={"hx-request": "1"})
    assert resp.status_code == 200
    assert f"Retry queued · 2 SMS to Sure for rule #{rule.id}" in resp.text
    assert sorted(enqueued) == sorted((mid, SURE) for mid in ids)

    # The row leaves the list as the writes go back on the queue.
    assert inbox_queue.no_account_conditions(db_session) == []

    # The jobs send the rule's current account and the writes succeed.
    for mid in ids:
        jobs.write_message(mid, SURE)
    assert [t.account_id for t in ledgers[SURE].writes] == ["sure-acct-1", "sure-acct-1"]
    assert {_sure_write(db_session, mid).status for mid in ids} == {"succeeded"}


def test_discard_all_drops_the_row(db_session, ledgers, enqueued, pushed, client):
    rule = _rule(db_session)
    ids = [_refused_sms(db_session), _refused_sms(db_session)]

    resp = client.post(f"/no-account/sure/{rule.id}/discard-all", headers={"hx-request": "1"})
    assert "Discarded · 2 SMS · nothing went to Sure" in resp.text
    assert {_sure_write(db_session, mid).status for mid in ids} == {"discarded"}
    assert inbox_queue.no_account_conditions(db_session) == []

    # A second click from a stale tab finds nothing left.
    stale = client.post(f"/no-account/sure/{rule.id}/discard-all", headers={"hx-request": "1"})
    assert "This item is no longer waiting" in stale.text


def test_the_row_stays_until_every_sms_is_written_or_discarded(
    db_session, ledgers, enqueued, pushed
):
    rule = _rule(db_session)
    first = _refused_sms(db_session)
    _refused_sms(db_session)

    # Switching the active ledger back or editing the rule keeps the row.
    db_session.query(AppSetting).filter_by(key="active_ledger").update({"value": SECURO})
    rule.regex = REGEX + " "
    db_session.commit()
    assert inbox_queue.no_account_conditions(db_session)[0]["waiters"] == 2

    # One SMS discarded: the row stays for the other.
    jobs.discard_write(db_session, first, SURE)
    db_session.commit()
    assert inbox_queue.no_account_conditions(db_session)[0]["waiters"] == 1


# --- the rule-save offer ---


def _save(client, rule: Rule, sure_account_id: str):
    return client.post(
        f"/rules/{rule.id}",
        data={
            "sender": rule.sender, "regex": rule.regex, "rule_type": rule.type,
            "securo_account_id": "securo-acct-1", "sure_account_id": sure_account_id,
        },
        headers={"hx-request": "1"},
    )


def test_saving_the_rule_with_an_account_offers_to_write_the_waiting_sms(
    db_session, ledgers, enqueued, pushed, client
):
    rule = _rule(db_session)
    ids = [_refused_sms(db_session), _refused_sms(db_session)]
    enqueued.clear()

    # A save that still has no Sure account offers nothing.
    assert "waiting SMS" not in _save(client, rule, "").text

    # A save with a Sure account offers to write both SMS.
    html = _save(client, rule, "sure-acct-1").text
    assert "Write the 2 waiting SMS to Sure" in html
    assert f'hx-post="/rules/{rule.id}/write-waiting/sure"' in html

    # Accepting the offer queues both writes with the rule's new account.
    resp = client.post(f"/rules/{rule.id}/write-waiting/sure", headers={"hx-request": "1"})
    assert "Write queued · 2 SMS to Sure." in resp.text
    assert sorted(enqueued) == sorted((mid, SURE) for mid in ids)
    assert {_sure_write(db_session, mid).account_id for mid in ids} == {"sure-acct-1"}
    assert inbox_queue.no_account_conditions(db_session) == []


def test_declining_the_offer_leaves_the_row(db_session, ledgers, enqueued, pushed, client):
    rule = _rule(db_session)
    _refused_sms(db_session)

    # The owner saves with an account and walks away from the offer.
    assert "Write the 1 waiting SMS to Sure" in _save(client, rule, "sure-acct-1").text
    [row] = inbox_queue.no_account_conditions(db_session)
    assert row["waiters"] == 1


def test_the_offer_without_javascript_returns_to_the_rule(db_session, ledgers, enqueued, pushed, client):
    rule = _rule(db_session, sure_account_id="sure-acct-1")
    resp = client.post(f"/rules/{rule.id}/write-waiting/sure", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == f"/rules?sender={SENDER}&rule={rule.id}"
    assert client.post(f"/rules/{rule.id}/write-waiting/ledgerx").status_code == 404


def test_a_stale_offer_for_a_rule_without_an_account_writes_nothing(
    db_session, ledgers, enqueued, pushed, client
):
    rule = _rule(db_session)
    _refused_sms(db_session)
    enqueued.clear()

    # The account was removed after the offer showed: nothing is queued.
    resp = client.post(f"/rules/{rule.id}/write-waiting/sure", headers={"hx-request": "1"})
    assert "The rule has no Sure account now." in resp.text
    assert enqueued == []
    assert inbox_queue.no_account_conditions(db_session)[0]["waiters"] == 1
