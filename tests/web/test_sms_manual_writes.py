"""Manual and bulk writes from the SMS list (#42, spec §6, decision #27).

Route-level tests: the per-ledger card's Write / Retry with its inline
confirm, row ticks and "Tick all N matching", the Preview write drawer's
four outcomes with reasons, the confirm that queues ordinary owner-started
write jobs, and the live status refresh. Both ledgers' lists are stubbed
and the queue is captured, so no ledger or worker is contacted. Synthetic
data only (public repo).
"""

from datetime import datetime, timezone
from decimal import Decimal
from html import unescape
import re

import pytest
from fastapi.testclient import TestClient

import app.main as main_module
import app.pipeline.jobs
import app.securo.lists
import app.sure.lists
from app.models import Message, ParsedTransaction, PayeeCategory, Rule, Write
from app.pipeline import manual_write

SECURO_ACCOUNTS = [{"id": "acct-1", "name": "Everyday Card"}]
SECURO_CATEGORIES = [{"id": "cat-1", "name": "Groceries"}]
SURE_ACCOUNTS = [
    {"id": "sure-acct-1", "name": "Bank A Current"},
    {"id": "sure-acct-2", "name": "Cash pot"},
]
SURE_CATEGORIES = [{"id": "sure-cat-1", "name": "Food"}]

# Synthetic bank format: amount, currency, payee and a full date.
RX = r"paid (?P<amount>[\d.]+) (?P<currency>[A-Z]{3}) at (?P<payee>[A-Z ]+?) on (?P<day>\d{2})/(?P<month>\d{2})/(?P<year>\d{2})"


@pytest.fixture(autouse=True)
def _ledgers(monkeypatch):
    # Both ledgers have keys; their lists answer from the synthetic fixtures.
    monkeypatch.setenv("SECURO_MCP_URL", "http://stub/mcp")
    monkeypatch.setenv("SECURO_MCP_TOKEN", "t")
    monkeypatch.setenv("SURE_API_URL", "http://sure.example.test")
    monkeypatch.setenv("SURE_API_KEY", "sure-key-synthetic")
    monkeypatch.setattr(
        app.securo.lists,
        "get_list",
        lambda tool, mcp, now=None: SECURO_ACCOUNTS if tool == "list_accounts" else SECURO_CATEGORIES,
    )
    monkeypatch.setattr(app.sure.lists, "accounts", lambda: (SURE_ACCOUNTS, True))
    monkeypatch.setattr(app.sure.lists, "categories", lambda: (SURE_CATEGORIES, True))


@pytest.fixture
def enqueued(monkeypatch):
    """Every write job queued, as (message id, ledger, automatic, pick_category)."""
    calls = []
    monkeypatch.setattr(
        app.pipeline.jobs,
        "enqueue_write",
        lambda mid, ledger_name="securo", automatic=False, pick_category=False: calls.append(
            (mid, ledger_name, automatic, pick_category)
        ),
    )
    return calls


@pytest.fixture
def client(db_session):
    return TestClient(main_module.app)


def _rule(session, sender, securo="acct-1", sure="sure-acct-1", **extra):
    rule = Rule(
        sender=sender, position=1, regex=RX, type="outflow",
        securo_account_id=securo, sure_account_id=sure, **extra,
    )
    session.add(rule)
    session.flush()
    return rule


def _sms(session, sender, status="parsed", rule=None, day=1, payee="CORNER SHOP", keep_rule=True):
    """One stored SMS; a parsed one also gets its parsed transaction."""
    message = Message(
        sender=sender,
        body="paid 120.00 USD at %s on %02d/11/26" % (payee, day),
        status=status,
        received_at=datetime(2026, 11, day, 9, 0, tzinfo=timezone.utc),
    )
    session.add(message)
    session.flush()
    if status == "parsed":
        session.add(ParsedTransaction(
            message_id=message.id, rule_id=rule.id if rule and keep_rule else None,
            type="outflow", date="2026-11-%02d" % day, amount=Decimal("120.00"),
            currency="USD", description=payee, payee=payee,
        ))
    session.flush()
    return message


def _write(session, message, ledger, status, **extra):
    write = Write(
        message_id=message.id, ledger=ledger, status=status,
        attempts=extra.pop("attempts", 1), **extra,
    )
    session.add(write)
    session.flush()
    return write


def _seed(session):
    """One SMS per Sure outcome, all from the same day order (newest last)."""
    both = _rule(session, "BANK-A")
    securo_only = _rule(session, "BANK-B", sure=None)
    m = {}
    m["new"] = _sms(session, "BANK-A", rule=both, day=1)
    m["written"] = _sms(session, "BANK-A", rule=both, day=2)
    _write(session, m["written"], "sure", "succeeded", ledger_transaction_id="SR-1", account_id="sure-acct-1")
    m["pending"] = _sms(session, "BANK-A", rule=both, day=3)
    _write(session, m["pending"], "sure", "pending", account_id="sure-acct-1")
    m["dead"] = _sms(session, "BANK-A", rule=both, day=4)
    _write(session, m["dead"], "sure", "dead", attempts=4, account_id="sure-acct-1",
           last_error="Sure HTTP 503", error_kind="other")
    m["discarded"] = _sms(session, "BANK-A", rule=both, day=5)
    _write(session, m["discarded"], "sure", "discarded", account_id="sure-acct-1")
    m["no_account"] = _sms(session, "BANK-B", rule=securo_only, day=6)
    m["unparsed"] = _sms(session, "BANK-B", status="unparsed", day=7)
    m["rule_gone"] = _sms(session, "BANK-A", rule=both, day=8, keep_rule=False)
    session.commit()
    return m, both


def _outcomes(session, ids, ledger="sure"):
    return {o.message_id: (o.kind, o.reason) for o in manual_write.plan(session, ids, ledger)}


# --- the plan: will write / will retry / will skip / will refuse ---


def test_plan_sorts_every_sms_into_an_outcome_with_its_reason(db_session):
    m, _ = _seed(db_session)

    found = _outcomes(db_session, [x.id for x in m.values()])

    assert found == {
        m["new"].id: ("write", "New in Sure"),
        m["written"].id: ("skip", "Already in Sure"),
        m["pending"].id: ("skip", "A Sure write is already in progress"),
        m["dead"].id: ("retry", "Retry: the last Sure write failed"),
        m["discarded"].id: ("retry", "Retry: discarded from the Inbox"),
        m["no_account"].id: ("refuse", "Rule #1 (BANK-B) has no Sure account"),
        m["unparsed"].id: ("refuse", "Unparsed: nothing to write"),
        m["rule_gone"].id: ("refuse", "The rule that parsed it is gone"),
    }


def test_a_failed_refusal_whose_rule_still_lacks_an_account_is_refused(db_session):
    securo_only = _rule(db_session, "BANK-B", sure=None)
    message = _sms(db_session, "BANK-B", rule=securo_only)
    _write(db_session, message, "sure", "dead", error_kind="no_account", last_error="rule has no Sure account")
    db_session.commit()

    # A retry would only be refused again, so the preview says so up front.
    assert _outcomes(db_session, [message.id]) == {
        message.id: ("refuse", "Rule #1 (BANK-B) has no Sure account"),
    }


def test_a_transfer_rule_without_both_accounts_names_the_destination(db_session):
    rule = _rule(db_session, "BANK-T", is_transfer=True, sure_to_account_id=None)
    message = _sms(db_session, "BANK-T", rule=rule)
    db_session.commit()

    assert _outcomes(db_session, [message.id]) == {
        message.id: ("refuse", "Rule #1 (BANK-T) has no Sure account and destination"),
    }


def test_a_ledger_without_a_key_refuses_everything(db_session, monkeypatch):
    m, _ = _seed(db_session)
    monkeypatch.delenv("SURE_API_KEY")

    found = _outcomes(db_session, [m["new"].id, m["dead"].id])

    assert set(found.values()) == {("refuse", "Sure has no key set")}


# --- ticks, the floating bar and the Preview write drawer ---


def _drawer(html):
    match = re.search(r'<aside class="sl-drawer" aria-label="Write preview">(.*?)</aside>', html, re.S)
    assert match, "no preview drawer"
    return match.group(1)


def _sums(drawer):
    found = re.findall(r'<div class="sl-sum-(\w+)"><b class="amt">(\d+)</b>', drawer)
    return {kind: int(count) for kind, count in found}


def _groups(drawer):
    found = re.findall(r'<details class="sl-g (\w+)".*?<span>(.*?)</span><b class="amt">(\d+)</b>', drawer, re.S)
    return [(kind, unescape(reason), int(count)) for kind, reason, count in found]


def test_rows_have_tick_boxes_and_a_floating_bar_that_picks_the_ledger(client, db_session):
    m, _ = _seed(db_session)

    html = client.get("/sms?ids=%d&to=sure" % m["new"].id).text

    # Every row has a tick box; the ticked one is checked and highlighted.
    assert html.count('<input type="checkbox" name="ids"') == len(m)
    assert 'name="ids" value="%d" aria-label="Tick SMS %d" checked' % (m["new"].id, m["new"].id) in html
    assert 'data-id="%d"' % m["new"].id in html and " tk\" data-id=\"%d\"" % m["new"].id in html
    # The bar shows, counts the ticks and offers both ledgers, Sure picked.
    assert 'class="sl has-sel"' in html
    assert '<b data-tick-count>1</b> ticked' in html
    assert "Tick all %d matching" % len(m) in html
    assert '<input type="radio" name="to" value="sure" checked>Sure' in html
    assert '<input type="radio" name="to" value="securo">Securo' in html
    assert 'name="step" value="preview"' in html


def test_no_ticks_hide_the_bar(client, db_session):
    _seed(db_session)

    html = client.get("/sms").text

    assert 'class="sl"' in html and "has-sel" not in html.split("<form")[0]
    assert "sl-drawer" not in html


def test_preview_counts_will_write_retry_skip_and_refuse_with_reasons(client, db_session):
    m, _ = _seed(db_session)
    query = "&".join("ids=%d" % x.id for x in m.values())

    drawer = _drawer(client.get("/sms?%s&to=sure&step=preview" % query).text)

    assert "Write 8 SMS to Sure" in drawer
    assert _sums(drawer) == {"write": 1, "retry": 2, "skip": 2, "refuse": 3}
    assert _groups(drawer) == [
        ("write", "New in Sure", 1),
        ("retry", "Retry: the last Sure write failed", 1),
        ("retry", "Retry: discarded from the Inbox", 1),
        ("skip", "Already in Sure", 1),
        ("skip", "A Sure write is already in progress", 1),
        ("refuse", "Rule #1 (BANK-B) has no Sure account", 1),
        ("refuse", "Unparsed: nothing to write", 1),
        ("refuse", "The rule that parsed it is gone", 1),
    ]
    # The confirm writes the new and the retried SMS.
    assert 'form="sl-bulk">Write 3 SMS to Sure</button>' in drawer


def test_preview_with_nothing_to_write_disables_the_confirm(client, db_session):
    m, _ = _seed(db_session)

    drawer = _drawer(client.get("/sms?ids=%d&to=sure&step=preview" % m["written"].id).text)

    assert ">Nothing to write</button>" in drawer
    assert 'form="sl-bulk"' not in drawer


def test_tick_all_matching_takes_every_sms_the_filters_keep(client, db_session, monkeypatch):
    m, _ = _seed(db_session)
    # The display cap shows two rows, but "all matching" means every one.
    monkeypatch.setattr("app.web.sms_browser.LIST_LIMIT", 2)

    html = client.get("/sms?sender=BANK-A&all=1&to=sure&step=preview").text

    assert '<b data-tick-count>6</b> ticked<span data-tick-all> · all matching SMS</span>' in html
    assert _sums(_drawer(html)) == {"write": 1, "retry": 2, "skip": 2, "refuse": 1}
    # The confirm form carries every matching id, also those past the cap.
    bulk = re.search(r'<form id="sl-bulk".*?</form>', html, re.S).group(0)
    assert sorted(int(i) for i in re.findall(r'name="write_ids" value="(\d+)"', bulk)) == sorted(
        x.id for x in m.values() if x.sender == "BANK-A"
    )


def test_ticks_of_rows_the_filters_hide_are_dropped(client, db_session):
    m, _ = _seed(db_session)

    html = client.get("/sms?sender=BANK-A&ids=%d&ids=%d&to=sure&step=preview" % (m["new"].id, m["unparsed"].id)).text

    assert "Write 1 SMS to Sure" in _drawer(html)


# --- the confirm: ordinary owner-started jobs, counts, re-snapshot ---


def _post(client, ids, ledger="sure", origin="bulk", **extra):
    data = {"to": ledger, "origin": origin, "write_ids": [str(i) for i in ids], **extra}
    return client.post("/sms/write", data=data)


def test_confirm_queues_owner_started_writes_and_shows_counts(client, db_session, enqueued):
    m, _ = _seed(db_session)

    html = _post(client, [x.id for x in m.values()]).text

    # Ordinary write jobs, never automatic, each allowed one category pick.
    assert sorted(enqueued) == sorted(
        (m[k].id, "sure", False, True) for k in ("new", "dead", "discarded")
    )
    # The result counts queued, skipped and refused.
    assert "3 writes queued for Sure" in html
    assert "2 skipped and 3 refused; nothing changed in Securo." in html
    # The queued rows read Pending at once.
    for key in ("new", "dead", "discarded"):
        assert 'id="st-%d-sure"><span class="ls amb">' % m[key].id in html


def test_confirm_takes_the_ledger_fields_again_at_the_click(client, db_session, enqueued):
    m, rule = _seed(db_session)
    # The rule moved to another Sure account since the dead write; the payee
    # memory knows a Sure category.
    rule.sure_account_id = "sure-acct-2"
    db_session.add(PayeeCategory(ledger="sure", payee_key="corner shop", category_id="sure-cat-1"))
    db_session.commit()

    _post(client, [m["new"].id, m["dead"].id, m["discarded"].id])

    db_session.expire_all()
    for key in ("new", "discarded"):
        write = db_session.query(Write).filter_by(message_id=m[key].id, ledger="sure").one()
        assert (write.status, write.attempts, write.error_kind) == ("pending", 0, None)
        assert (write.account_id, write.category_id) == ("sure-acct-2", "sure-cat-1")
        # The category came from the payee memory, and the row says so (#44).
        assert write.category_source == "memory"

    # The write that failed with HTTP 5xx may be in Sure already: it keeps
    # its snapshot, so the adopt check looks where the copy would be, and
    # its prior error stays as the adopt-check marker.
    dead = db_session.query(Write).filter_by(message_id=m["dead"].id, ledger="sure").one()
    assert (dead.status, dead.attempts, dead.error_kind) == ("pending", 0, None)
    assert (dead.account_id, dead.category_id) == ("sure-acct-1", None)
    assert dead.last_error == "Sure HTTP 503"


def test_a_new_write_with_no_remembered_category_stores_no_category(client, db_session, enqueued):
    # A parsed SMS with no Sure write yet, and nothing in Sure's payee memory.
    rule = _rule(db_session, "BANK-A", sure="sure-acct-2")
    message = _sms(db_session, "BANK-A", rule=rule)
    db_session.commit()

    _post(client, [message.id])

    # The new row has no category yet; the job's one LLM pick may fill it.
    db_session.expire_all()
    write = db_session.query(Write).filter_by(message_id=message.id, ledger="sure").one()
    assert (write.category_id, write.category_source) == (None, "none")


@pytest.mark.parametrize("kind", ["rejected", "no_account"])
def test_a_rejected_or_refused_write_takes_the_fields_again(client, db_session, enqueued, kind):
    rule = _rule(db_session, "BANK-A", sure="sure-acct-2")
    message = _sms(db_session, "BANK-A", rule=rule)
    _write(db_session, message, "sure", "dead", account_id="sure-acct-1" if kind == "rejected" else None,
           error_kind=kind, last_error="synthetic failure")
    db_session.commit()

    _post(client, [message.id])

    # Nothing reached Sure, and the same data would fail again.
    db_session.expire_all()
    write = db_session.query(Write).filter_by(message_id=message.id, ledger="sure").one()
    assert (write.status, write.account_id) == ("pending", "sure-acct-2")


def test_refusals_store_nothing(client, db_session, enqueued):
    m, _ = _seed(db_session)

    _post(client, [m["no_account"].id, m["unparsed"].id, m["rule_gone"].id])

    db_session.expire_all()
    assert enqueued == []
    assert db_session.query(Write).filter(
        Write.message_id.in_([m["no_account"].id, m["unparsed"].id, m["rule_gone"].id])
    ).count() == 0


def test_a_row_queued_since_the_preview_is_skipped(client, db_session, enqueued):
    m, _ = _seed(db_session)
    # The pipeline (or another tab) queued the SMS after the preview.
    _write(db_session, m["new"], "sure", "pending", account_id="sure-acct-1")
    db_session.commit()

    html = _post(client, [m["new"].id]).text

    assert enqueued == []
    assert "0 writes queued for Sure" in html and "1 skipped and 0 refused" in html


def test_a_concurrent_create_loses_to_the_unique_key(db_session):
    m, _ = _seed(db_session)

    # The row appears between the locked read and the insert: the savepoint
    # rolls back alone and the request reports a skip.
    class Racing:
        """The locked read finds no row, then another request inserts one."""

        def filter(self, *args):
            return self

        def with_for_update(self):
            return self

        def populate_existing(self):
            return self

        def one_or_none(self):
            other = Write(message_id=m["new"].id, ledger="sure", status="pending", attempts=0)
            db_session.add(other)
            db_session.flush()
            db_session.expunge(other)
            return None

    real_query = db_session.query
    db_session.query = lambda *args, **kwargs: Racing() if args == (Write,) else real_query(*args, **kwargs)
    try:
        ready = app.pipeline.jobs.request_owner_write(db_session, m["new"].id, "sure")
    finally:
        db_session.query = real_query

    # The other request's row stands untouched, and the session still works.
    assert ready is False
    assert db_session.query(Write).filter_by(message_id=m["new"].id, ledger="sure").count() == 1


def test_a_retry_another_session_committed_first_is_not_reset_twice(db_session):
    from sqlalchemy.orm import Session

    m, _ = _seed(db_session)
    # This request's plan loaded the dead row into its session.
    assert _outcomes(db_session, [m["dead"].id])[m["dead"].id][0] == "retry"

    # Meanwhile an Inbox Retry in another session reset it and committed.
    with Session(db_session.get_bind()) as other:
        write = other.query(Write).filter_by(message_id=m["dead"].id, ledger="sure").one()
        write.status, write.attempts = "pending", 0
        other.commit()

    # The locked read sees that committed status, not the loaded copy, so
    # the row is not reset a second time and no second job is queued.
    assert app.pipeline.jobs.request_owner_write(db_session, m["dead"].id, "sure") is False
    db_session.rollback()


def test_an_unknown_ledger_is_a_bad_request(client, db_session, enqueued):
    m, _ = _seed(db_session)

    assert _post(client, [m["new"].id], ledger="ledger-x").status_code == 400
    assert enqueued == []


# --- the per-ledger card in the row detail ---


def _card(html, label):
    match = re.search(r'<div class="sl-led-h"><b>%s</b>(.*?)(?=<div class="sl-led">|</section>)' % label, html, re.S)
    assert match, "no %s card" % label
    return match.group(1)


def test_card_offers_write_and_retry_or_says_why_not(client, db_session):
    m, _ = _seed(db_session)

    new = _card(client.get("/sms?sms=%d" % m["new"].id).text, "Sure")
    dead = _card(client.get("/sms?sms=%d" % m["dead"].id).text, "Sure")
    written = _card(client.get("/sms?sms=%d" % m["written"].id).text, "Sure")
    refused = _card(client.get("/sms?sms=%d" % m["no_account"].id).text, "Sure")

    assert 'href="/sms?sms=%d&amp;write=sure"' % m["new"].id in new and ">Write to Sure</a>" in new
    assert ">Retry to Sure</a>" in dead
    assert "to Sure</a>" not in written
    assert "to Sure</a>" not in refused and "The rule has no Sure account" in refused


def test_card_confirm_names_amount_and_account_then_queues(client, db_session, enqueued):
    m, _ = _seed(db_session)

    # The inline confirm names the amount and the account by its Sure name.
    html = client.get("/sms?sms=%d&write=sure" % m["new"].id).text
    card = _card(html, "Sure")
    assert "Write <b class=\"amt\">−120.00 USD</b> to <b>Bank A Current</b> in Sure?" in card
    assert '<button class="btn pri" form="sl-one">Write to Sure</button>' in card
    one = re.search(r'<form id="sl-one".*?</form>', html, re.S).group(0)
    assert 'name="write_ids" value="%d"' % m["new"].id in one and 'name="origin" value="card"' in one

    # Confirming queues one owner-started write and says so on the card.
    html = _post(client, [m["new"].id], origin="card", sms=str(m["new"].id)).text
    assert enqueued == [(m["new"].id, "sure", False, True)]
    assert "Queued for Sure." in _card(html, "Sure")
    assert "sl-drawer" not in html


def test_card_retry_of_a_refused_write_says_why_it_cant_go(client, db_session):
    securo_only = _rule(db_session, "BANK-B", sure=None)
    message = _sms(db_session, "BANK-B", rule=securo_only)
    _write(db_session, message, "sure", "dead", error_kind="no_account", last_error="rule has no Sure account")
    db_session.commit()

    card = _card(client.get("/sms?sms=%d" % message.id).text, "Sure")

    assert "Rule #1 (BANK-B) has no Sure account" in card
    assert "to Sure</a>" not in card


# --- status columns update as jobs finish ---


def test_list_refreshes_while_listed_writes_are_queued(client, db_session):
    m, _ = _seed(db_session)

    html = client.get("/sms").text

    poller = re.search(r'<div id="sl-live"[^>]*>', html).group(0)
    assert 'hx-get="/sms/live?ids=%d"' % m["pending"].id in poller
    assert 'hx-trigger="every 3s"' in poller and 'hx-swap="none"' in poller


def test_live_refresh_swaps_cells_and_stops_once_nothing_is_queued(client, db_session):
    m, _ = _seed(db_session)

    # Still queued: the cell comes back pending, and the poller goes on.
    html = client.get("/sms/live?ids=%d" % m["pending"].id).text
    assert '<td class="c-led" id="st-%d-sure" hx-swap-oob="true"><span class="ls amb">' % m["pending"].id in html
    assert 'hx-get="/sms/live?ids=%d"' % m["pending"].id in html

    # The job finished: the cell reads Written and the poller goes quiet.
    write = db_session.query(Write).filter_by(message_id=m["pending"].id, ledger="sure").one()
    write.status = "succeeded"
    db_session.commit()
    html = client.get("/sms/live?ids=%d" % m["pending"].id).text
    assert 'id="st-%d-sure" hx-swap-oob="true"><span class="ls ok">' % m["pending"].id in html
    assert '<div id="sl-live" hx-swap-oob="true" hidden></div>' in html
