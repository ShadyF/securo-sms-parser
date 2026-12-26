"""SMS list ledger table and row detail (#41, spec §6).

Route-level tests: one status column per ledger with header filters and
counts, and the inline row detail. Both ledgers' lists are stubbed so no
Securo or Sure endpoint is contacted. Synthetic data only (public repo).
"""

from datetime import datetime, timezone
from decimal import Decimal
from html import unescape
import re

import pytest
from fastapi.testclient import TestClient

import app.securo.lists
import app.sure.lists
import app.main as main_module
import app.pipeline.categorize as categorize
import app.pipeline.jobs as jobs
from app.rules.engine import Transaction
from app.models import LlmParse, Message, ParsedTransaction, Rule, Suggestion, Write

SECURO_ACCOUNTS = [{"id": "acct-1", "name": "Everyday Card"}, {"id": "acct-2", "name": "Savings"}]
SECURO_CATEGORIES = [{"id": "cat-1", "name": "Groceries"}]
SURE_ACCOUNTS = [{"id": "sure-acct-1", "name": "Bank A Current"}, {"id": "sure-acct-2", "name": "Cash pot"}]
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


def _sms(session, sender, body, status="parsed", rule=None, day=1, payee="CORNER SHOP"):
    """One stored SMS; a parsed one also gets its parsed transaction."""
    message = Message(
        sender=sender, body=body, status=status,
        received_at=datetime(2026, 11, day, 9, 0, tzinfo=timezone.utc),
    )
    session.add(message)
    session.flush()
    if status == "parsed":
        session.add(ParsedTransaction(
            message_id=message.id, rule_id=rule.id if rule else None, type="outflow",
            date="2026-11-%02d" % day, amount=Decimal("120.00"), currency="USD",
            description=payee, payee=payee,
        ))
    session.flush()
    return message


def _write(session, message, ledger, status, **extra):
    session.add(Write(message_id=message.id, ledger=ledger, status=status, attempts=extra.pop("attempts", 1), **extra))
    session.flush()


def _seed_states(session):
    """One SMS per interesting pair of ledger states."""
    both = _rule(session, "BANK-A")
    securo_only = _rule(session, "BANK-B", sure=None)
    m = {}
    m["written"] = _sms(session, "BANK-A", "paid 120.00 USD at CORNER SHOP on 01/11/26", rule=both, day=1)
    _write(session, m["written"], "securo", "succeeded", ledger_transaction_id="SX-1", account_id="acct-1", category_id="cat-1")
    _write(session, m["written"], "sure", "pending", account_id="sure-acct-1")
    m["failed"] = _sms(session, "BANK-A", "paid 120.00 USD at CORNER SHOP on 02/11/26", rule=both, day=2)
    _write(session, m["failed"], "securo", "dead", attempts=3, last_error="Securo 502", error_kind="timeout")
    _write(session, m["failed"], "sure", "dead", error_kind="no_account", last_error="no Sure account")
    m["discarded"] = _sms(session, "BANK-A", "paid 120.00 USD at CORNER SHOP on 03/11/26", rule=both, day=3)
    _write(session, m["discarded"], "securo", "discarded")
    m["no_sure"] = _sms(session, "BANK-B", "paid 120.00 USD at CORNER SHOP on 04/11/26", rule=securo_only, day=4)
    m["unparsed"] = _sms(session, "BANK-B", "synthetic unparsed text", status="unparsed", day=5)
    session.commit()
    return m


def _row(html, message_id):
    match = re.search(r'<tr class="[^"]*" data-id="%d">(.*?)</tr>' % message_id, html, re.S)
    assert match, "row %d not listed" % message_id
    return match.group(1)


def _states(html, message_id):
    """The (tone, word) in each ledger column of one row, Securo then Sure."""
    found = re.findall(r'<td class="c-led"[^>]*><span class="ls (\w+)">(?:<svg.*?</svg>)?([^<]+)</span>', _row(html, message_id))
    return [(tone, unescape(word)) for tone, word in found]


def _select(html, name):
    return re.search(r'<select name="%s".*?</select>' % name, html, re.S).group(0)


def test_one_status_column_per_ledger_with_every_state(client, db_session):
    m = _seed_states(db_session)

    html = client.get("/sms").text

    assert _states(html, m["written"].id) == [("ok", "Written"), ("amb", "Pending")]
    assert _states(html, m["failed"].id) == [("bad", "Failed"), ("bad", "No account")]
    assert _states(html, m["discarded"].id) == [("mut", "Not written"), ("mut", "Not written")]
    assert _states(html, m["no_sure"].id) == [("mut", "Not written"), ("bad", "No account")]
    assert _states(html, m["unparsed"].id) == [("mut", "Can't write"), ("mut", "Can't write")]
    # Full-width table columns: received, sender, SMS, amount, then the ledgers.
    assert '<th class="c-led">' in html and html.count('<th class="c-led">') == 2
    assert "−120.00" in _row(html, m["written"].id)


def test_ledger_header_filters_with_counts(client, db_session):
    m = _seed_states(db_session)

    # Unfiltered, each option counts every row in that state.
    html = client.get("/sms").text
    assert "No account (2)</option>" in _select(html, "sure")
    assert "Can&#39;t write (1)</option>" in _select(html, "securo")

    # A ledger filter keeps its state only; the other header's counts follow it.
    html = client.get("/sms", params={"sure": "no_account"}).text
    listed = {int(i) for i in re.findall(r'data-id="(\d+)"', html)}
    assert listed == {m["failed"].id, m["no_sure"].id}
    securo = _select(html, "securo")
    assert "Failed (1)</option>" in securo
    assert "Not written (1)</option>" in securo
    assert "Written (0)</option>" in securo
    # The filtering header keeps its own unfiltered counts and shows as on.
    assert '<option value="no_account" selected>No account (2)</option>' in _select(html, "sure")
    assert 'class="sl-hf on"' in html


def test_row_detail_opens_inline_one_at_a_time(client, db_session):
    m = _seed_states(db_session)

    # No detail until a row is opened.
    closed = client.get("/sms").text
    assert 'class="sl-x"' not in closed

    # Opening one row puts its detail right under it, and only that one.
    html = client.get("/sms", params={"sender": "BANK-A", "sms": m["written"].id}).text
    assert html.count('class="sl-x"') == 1
    assert html.count('<tr class="open"') == 1
    after = html.split('data-id="%d"' % m["written"].id, 1)[1]
    assert "data-id=" not in after.split('class="sl-x"', 1)[0]
    # Date and text toggle: the open row closes, others open, filters stay.
    row = _row(html, m["written"].id)
    assert row.count('href="/sms?sender=BANK-A"') == 2
    other = _row(html, m["failed"].id)
    assert other.count('href="/sms?sender=BANK-A&amp;sms=%d"' % m["failed"].id) == 2


def test_rule_chip_links_directly_to_that_rule(client, db_session):
    m = _seed_states(db_session)
    rule_id = db_session.query(Rule).filter(Rule.sender == "BANK-A").one().id

    html = client.get("/sms", params={"sms": m["written"].id}).text

    assert 'class="sl-by" href="/rules?sender=BANK-A&amp;rule=%d" hx-boost="false"' % rule_id in html
    assert "<b>Rule #1</b><span>BANK-A</span>" in html
    assert '<span class="sl-ty">Outflow</span>' in html


def test_extracted_groups_highlighted_with_values_and_regex(client, db_session):
    m = _seed_states(db_session)

    html = client.get("/sms", params={"sms": m["written"].id}).text

    # Captured spans carry the same palette slot as their legend swatch.
    assert 'paid <mark class="m1">120.00</mark> <mark class="m2">USD</mark> at <mark class="m3">CORNER SHOP</mark>' in html
    assert '<i style="background:var(--rg3)"></i><code>payee</code><b>CORNER SHOP</b>' in html
    assert '<details class="sl-rx"><summary>Rule #1 regex</summary>' in html
    assert '<span class="rg1">(?P&lt;amount&gt;' in html


def test_parsed_transaction_shared_fields_and_per_ledger_table(client, db_session):
    m = _seed_states(db_session)

    html = client.get("/sms", params={"sms": m["written"].id}).text
    kv = re.search(r'<dl class="sl-kv">(.*?)</dl>', html, re.S).group(1)

    # Shared fields name where each value came from.
    assert "<dt>Date</dt><dd><span class=\"\">01 Nov 2026</span><small>day + month + year groups</small>" in kv
    assert '<span class="amt">−120.00</span><small>amount group</small>' in kv
    assert "<small>currency group</small>" in kv
    assert "<small>Rule setting</small>" in kv
    assert "<small>payee group</small>" in kv
    assert "<small>Copied from payee</small>" in kv

    # Per ledger: names from each ledger's list, rows that differ marked.
    table = re.search(r'<table class="sl-pl">(.*?)</table>', html, re.S).group(1)
    assert '<tr class="diff">\n          <th scope="row">Account<em>differs</em></th>' in table
    assert "<td>Everyday Card</td>" in table and "<td>Bank A Current</td>" in table
    assert "<td>Groceries</td>" in table
    # The category source: the first write for this payee was the LLM's pick;
    # Sure's pending write has no category yet.
    assert "<td>LLM pick</td>" in table


def test_category_source_payee_memory_transfer_and_none(client, db_session):
    rule = _rule(db_session, "BANK-A", sure=None)
    first = _sms(db_session, "BANK-A", "paid 120.00 USD at CORNER SHOP on 01/11/26", rule=rule, day=1)
    _write(db_session, first, "securo", "succeeded", account_id="acct-1", category_id="cat-1")
    second = _sms(db_session, "BANK-A", "paid 120.00 USD at corner  shop on 02/11/26", rule=rule, day=2, payee="corner  shop")
    _write(db_session, second, "securo", "succeeded", account_id="acct-1", category_id="cat-1")
    none = _sms(db_session, "BANK-A", "paid 120.00 USD at OTHER on 03/11/26", rule=rule, day=3, payee="OTHER")
    _write(db_session, none, "securo", "succeeded", account_id="acct-1")
    transfer = _rule(db_session, "BANK-T", securo_to_account_id="acct-2", sure=None, is_transfer=True)
    move = _sms(db_session, "BANK-T", "paid 120.00 USD at SAVINGS on 04/11/26", rule=transfer, day=4, payee="SAVINGS")
    _write(db_session, move, "securo", "succeeded", account_id="acct-1", to_account_id="acct-2")
    db_session.commit()

    def source_row(message):
        html = client.get("/sms", params={"sms": message.id}).text
        return re.search(r'<th scope="row">Category source</th>(.*?)</tr>', html, re.S).group(1)

    # The same payee (spacing and case aside) later comes from the memory.
    assert "<td>Payee memory</td>" in source_row(second)
    assert "<td>None</td>" in source_row(none)
    transfer_html = client.get("/sms", params={"sms": move.id}).text
    assert "<td>Transfer</td>" in transfer_html
    assert 'Transfer to' in transfer_html and "<td>Savings</td>" in transfer_html


def _source_cell(client, message):
    """The Category source row of one SMS's detail."""
    html = client.get("/sms", params={"sms": message.id}).text
    return re.search(r'<th scope="row">Category source</th>(.*?)</tr>', html, re.S).group(1)


def test_category_deleted_and_picked_again_keeps_the_llm_label(client, db_session, monkeypatch):
    # Securo's live category list and the LLM's picks, scripted per SMS.
    live = {"ids": ["cat-1"]}
    every = [{"id": "cat-1", "name": "Groceries"}, {"id": "cat-2", "name": "Dining"}]
    monkeypatch.setattr(
        app.securo.lists, "categories", lambda: ([c for c in every if c["id"] in live["ids"]], True)
    )
    picks = []
    monkeypatch.setattr(categorize, "_ask_llm", lambda message, txn, categories, label: picks.pop(0))
    rule = _rule(db_session, "BANK-A", sure=None)

    def parse(day, pick=None):
        """One SMS from the same payee through the category step and the
        write row, as the parse job runs them."""
        body = "paid 120.00 USD at CORNER SHOP on %02d/11/26" % day
        message = _sms(db_session, "BANK-A", body, rule=rule, day=day)
        picks.extend([pick] if pick else [])
        txn = Transaction(
            account_id="acct-1", type="outflow", date="2026-11-%02d" % day,
            amount=Decimal("120.00"), currency="USD", description="CORNER SHOP",
            payee="CORNER SHOP", rule_id=rule.id,
        )
        categorize.assign_category(db_session, message, txn, "securo")
        jobs.store_parsed_transaction(db_session, message.id, rule.id, txn, "securo")
        db_session.commit()
        return message

    # The LLM picks cat-1, then the payee memory repeats it.
    first = parse(1, pick="cat-1")
    second = parse(2)
    # cat-1 leaves the list: the LLM picks cat-2 for the payee instead.
    live["ids"] = ["cat-2"]
    third = parse(3, pick="cat-2")
    # cat-1 is back and cat-2 is gone: the LLM picks cat-1 again. An earlier
    # write with this payee and cat-1 exists, so the old derivation would
    # call this one Payee memory.
    live["ids"] = ["cat-1"]
    fourth = parse(4, pick="cat-1")

    # The ids alone cannot tell the first and fourth writes apart.
    stored = [w.category_id for w in db_session.query(Write).order_by(Write.id)]
    assert stored == ["cat-1", "cat-1", "cat-2", "cat-1"]
    assert "<td>LLM pick</td>" in _source_cell(client, first)
    assert "<td>Payee memory</td>" in _source_cell(client, second)
    assert "<td>LLM pick</td>" in _source_cell(client, third)
    assert "<td>LLM pick</td>" in _source_cell(client, fourth)
    assert picks == []


def test_a_stored_source_wins_over_the_derivation(client, db_session):
    # Same payee and category as an earlier write, but the stored source
    # says the LLM picked it: the stored value is shown.
    rule = _rule(db_session, "BANK-A", sure=None)
    first = _sms(db_session, "BANK-A", "paid 120.00 USD at CORNER SHOP on 01/11/26", rule=rule, day=1)
    _write(db_session, first, "securo", "succeeded", account_id="acct-1", category_id="cat-1")
    second = _sms(db_session, "BANK-A", "paid 120.00 USD at CORNER SHOP on 02/11/26", rule=rule, day=2)
    _write(
        db_session, second, "securo", "succeeded",
        account_id="acct-1", category_id="cat-1", category_source="llm",
    )
    db_session.commit()

    # The old row has no stored source and falls back to the derivation.
    assert "<td>LLM pick</td>" in _source_cell(client, first)
    assert "<td>LLM pick</td>" in _source_cell(client, second)


def test_llm_chip_links_to_its_suggestion(client, db_session):
    message = _sms(db_session, "BANK-L", "synthetic new format 42.00", status="suggestion")
    parse = LlmParse(
        message_id=message.id, provider="stub-llm", verdict="new",
        parsed={"amount": 42.0, "currency": "USD", "date": "2026-11-05", "payee": "KIOSK", "kind": "outflow"},
    )
    db_session.add(parse)
    db_session.flush()
    suggestion = Suggestion(parse_id=parse.id, proposed_regex="x", suggested_type="outflow", status="pending")
    db_session.add(suggestion)
    db_session.commit()

    html = client.get("/sms", params={"sms": message.id}).text

    assert "<b>LLM · stub-llm</b><span>new</span>" in html
    assert 'href="/?item=s%d" hx-boost="false"' % suggestion.id in html
    assert "<small>LLM · stub-llm</small>" in html
    assert _states(html, message.id) == [("mut", "Can't write"), ("mut", "Can't write")]


def test_duplicate_links_to_the_original(client, db_session):
    rule = _rule(db_session, "BANK-A")
    original = _sms(db_session, "BANK-A", "paid 9.00 USD at TEA on 01/11/26", rule=rule)
    copy = _sms(db_session, "BANK-A", "paid 9.00 USD at TEA on 01/11/26", status="duplicate", day=2)
    db_session.commit()

    html = client.get("/sms", params={"sms": copy.id}).text

    assert "<span>of SMS #%d</span>" % original.id in html
    assert 'href="/sms?sms=%d">Open the original</a>' % original.id in html
    assert "duplicates are stored, never reprocessed" in html


def test_unparsed_and_retrying_llm_say_why(client, db_session):
    message = _sms(db_session, "BANK-U", "synthetic text with no rule", status="unparsed")
    db_session.add(LlmParse(message_id=message.id, provider="stub-llm", attempts=2, last_error="timeout"))
    db_session.commit()

    html = client.get("/sms", params={"sms": message.id}).text

    assert "<b>Unparsed</b>" in html
    assert "The worker is retrying the LLM parse." in html
    assert "Open in playground" in html
    assert "Unparsed: nothing to write" in html


def test_ledger_cards_show_reference_error_and_attempts(client, db_session):
    m = _seed_states(db_session)

    written = client.get("/sms", params={"sms": m["written"].id}).text
    assert '<dt>Securo transaction</dt><dd class="mono">SX-1</dd>' in written
    failed = client.get("/sms", params={"sms": m["failed"].id}).text
    assert '<p class="err">Securo 502</p>' in failed
    assert "3 attempts" in failed
    no_sure = client.get("/sms", params={"sms": m["no_sure"].id}).text
    assert "The rule has no Sure account" in no_sure
    discarded = client.get("/sms", params={"sms": m["discarded"].id}).text
    assert "Discarded from the Inbox" in discarded


def test_sure_transfer_card_names_both_legs(client, db_session):
    rule = _rule(db_session, "BANK-T", securo=None, sure_to_account_id="sure-acct-2", is_transfer=True)
    message = _sms(db_session, "BANK-T", "paid 120.00 USD at SAVINGS on 04/11/26", rule=rule, payee="SAVINGS")
    _write(db_session, message, "sure", "succeeded", ledger_transaction_id="sure-tx-1",
           ledger_transfer_leg_id="sure-tx-2", account_id="sure-acct-1", to_account_id="sure-acct-2")
    db_session.commit()

    html = client.get("/sms", params={"sms": message.id}).text

    assert "2 legs written · confirm the transfer in Sure" in html
    assert '<dt>Account leg</dt><dd class="mono">sure-tx-1</dd>' in html
    assert '<dt>Destination leg</dt><dd class="mono">sure-tx-2</dd>' in html


def test_open_sms_outside_the_filter_shows_on_its_own(client, db_session):
    m = _seed_states(db_session)

    html = client.get("/sms", params={"sure": "pending", "sms": m["no_sure"].id}).text

    assert "This SMS is not in the filtered list." in html
    assert "The rule has no Sure account" in html


def test_deep_link_and_unknown_ids(client, db_session):
    m = _seed_states(db_session)

    assert 'class="sl-x"' in client.get("/sms/%d" % m["written"].id).text
    assert client.get("/sms", params={"sms": "abc"}).status_code == 404
    assert client.get("/sms", params={"sms": 999999}).status_code == 404


def test_plain_sure_write_card(client, db_session):
    # A non-transfer Sure write: one transaction reference, no legs line.
    rule = _rule(db_session, "BANK-A", securo=None)
    message = _sms(db_session, "BANK-A", "paid 120.00 USD at CORNER SHOP on 01/11/26", rule=rule)
    _write(db_session, message, "sure", "succeeded", ledger_transaction_id="sure-tx-9",
           account_id="sure-acct-1", category_id="sure-cat-1", attempts=2)
    db_session.commit()

    html = client.get("/sms", params={"sms": message.id}).text
    card = re.search(r'<div class="sl-led">\s*<div class="sl-led-h"><b>Sure</b>(.*?)</div>\s*</div>', html, re.S).group(1)

    assert _states(html, message.id) == [("bad", "No account"), ("ok", "Written")]
    assert '<dt>Sure transaction</dt><dd class="mono">sure-tx-9</dd>' in card
    assert "2 attempts" in card
    assert "2 legs written" not in html
    assert "<td>Bank A Current</td>" in html and "<td>Food</td>" in html


def test_deleted_rule_is_never_replaced_by_another(client, db_session):
    # The stored parse's rule was deleted (rule_id NULL); a current rule that
    # matches the same text must not take its place in the list or detail.
    _rule(db_session, "BANK-A")
    message = _sms(db_session, "BANK-A", "paid 120.00 USD at CORNER SHOP on 01/11/26", rule=None)
    _write(db_session, message, "securo", "succeeded", ledger_transaction_id="SX-7", account_id="acct-1")
    db_session.commit()

    html = client.get("/sms", params={"sms": message.id}).text

    assert _states(html, message.id) == [("ok", "Written"), ("bad", "No account")]
    assert "<b>Deleted rule</b>" in html
    assert "<b>Rule #" not in html and "<mark" not in html
    assert "The rule that parsed it is gone" in html
    # Without a match the field sources are unknown, so none is claimed.
    assert "<small>" not in re.search(r'<dl class="sl-kv">(.*?)</dl>', html, re.S).group(1)


def test_legacy_row_without_a_stored_parse_recomputes_its_rule(client, db_session):
    rule = _rule(db_session, "BANK-A", sure=None)
    message = Message(
        sender="BANK-A", body="paid 5.00 USD at KIOSK on 02/11/26", status="parsed",
        received_at=datetime(2026, 11, 2, 9, 0, tzinfo=timezone.utc),
    )
    db_session.add(message)
    db_session.commit()

    html = client.get("/sms", params={"sms": message.id}).text

    assert _states(html, message.id) == [("mut", "Not written"), ("bad", "No account")]
    assert 'href="/rules?sender=BANK-A&amp;rule=%d"' % rule.id in html
    assert '<mark class="m1">5.00</mark>' in html


def test_sms_text_and_regex_are_escaped(client, db_session):
    rule = Rule(sender="BANK-X", position=1, regex=r"<b>(?P<amount>\d+)&", type="outflow", securo_account_id="acct-1")
    db_session.add(rule)
    db_session.flush()
    message = _sms(db_session, "BANK-X", '<script>alert("x")</script> <b>12& done', rule=rule)
    db_session.commit()

    html = client.get("/sms", params={"sms": message.id}).text

    assert '<script>alert("x")</script>' not in html
    assert "&lt;script&gt;alert(&#34;x&#34;)&lt;/script&gt;" in html
    assert '&lt;b&gt;<mark class="m1">12</mark>&amp; done' in html
    assert '&lt;b&gt;<span class="rg1">(?P&lt;amount&gt;\\d+)</span>&amp;' in html


def test_only_ledgers_with_a_key_or_writes_get_a_column(client, db_session, monkeypatch):
    monkeypatch.delenv("SURE_API_URL")
    monkeypatch.delenv("SURE_API_KEY")
    rule = _rule(db_session, "BANK-A")
    message = _sms(db_session, "BANK-A", "paid 120.00 USD at CORNER SHOP on 01/11/26", rule=rule)
    db_session.commit()

    # Sure has no key and no writes: Securo is the only column.
    html = client.get("/sms").text
    assert html.count('<th class="c-led">') == 1
    assert '<select name="sure"' not in html

    # A Sure write row brings the column back, even without a key.
    _write(db_session, message, "sure", "dead", last_error="Sure 503")
    db_session.commit()
    html = client.get("/sms", params={"sms": message.id}).text
    assert html.count('<th class="c-led">') == 2
    assert _states(html, message.id) == [("mut", "Not written"), ("bad", "Failed")]


def test_both_header_filters_together(client, db_session):
    m = _seed_states(db_session)

    html = client.get("/sms", params={"securo": "failed", "sure": "no_account"}).text

    assert {int(i) for i in re.findall(r'data-id="(\d+)"', html)} == {m["failed"].id}
    assert '<option value="failed" selected>Failed (1)</option>' in _select(html, "securo")


def test_header_count_says_how_many_are_shown(client, db_session, monkeypatch):
    import app.web.sms_browser as browser

    _seed_states(db_session)
    monkeypatch.setattr(browser, "LIST_LIMIT", 2)

    html = client.get("/sms").text

    assert '<span class="count">2 of 5</span>' in html
    assert len(re.findall(r'data-id="(\d+)"', html)) == 2


def test_discarded_write_shows_whether_it_can_be_written_now(client, db_session):
    rule = _rule(db_session, "BANK-A", sure=None)
    message = _sms(db_session, "BANK-A", "paid 120.00 USD at CORNER SHOP on 01/11/26", rule=rule)
    _write(db_session, message, "sure", "discarded")
    db_session.commit()

    html = client.get("/sms", params={"sms": message.id}).text

    assert _states(html, message.id) == [("mut", "Not written"), ("bad", "No account")]
    assert "Discarded from the Inbox" in html


def test_category_source_reads_the_write_for_transfers(client, db_session):
    # The rule lost its transfer flag after the write; the write still knows.
    rule = _rule(db_session, "BANK-A", sure=None)
    message = _sms(db_session, "BANK-A", "paid 120.00 USD at SAVINGS on 01/11/26", rule=rule, payee="SAVINGS")
    _write(db_session, message, "securo", "succeeded", account_id="acct-1", to_account_id="acct-2", category_id="cat-1")
    db_session.commit()

    html = client.get("/sms", params={"sms": message.id}).text

    assert "<td>Transfer</td>" in re.search(r'<th scope="row">Category source</th>(.*?)</tr>', html, re.S).group(1)


def test_queued_and_rejected_chips(client, db_session):
    queued = _sms(db_session, "BANK-Q", "synthetic queued text", status="accepted")
    rejected = _sms(db_session, "BANK-Q", "synthetic rejected text", status="rejected", day=2)
    parse = LlmParse(message_id=rejected.id, provider="stub-llm", verdict="new")
    db_session.add(parse)
    db_session.flush()
    db_session.add(Suggestion(parse_id=parse.id, proposed_regex="x", suggested_type="outflow", status="rejected"))
    db_session.commit()

    html = client.get("/sms", params={"sms": queued.id}).text
    assert "<b>Queued</b>" in html and "No transaction yet" in html

    # A decided suggestion is named, not linked: the Inbox no longer holds it.
    html = client.get("/sms", params={"sms": rejected.id}).text
    assert "<span>Suggestion rejected</span>" in html
    assert "/?item=s" not in html
