"""Sure auto-write (#37): the active ledger's SMS go to Sure over real HTTP.

The stub Sure server (tests/stubs/stub_sure.py) mirrors Sure's transaction
create: the nature field decides the stored sign, and a repeat of
(account, external_id, source) answers the stored copy with 200. Every
account, category, payee and SMS here is synthetic; the repo is public.
"""

import json
from decimal import Decimal

import pytest

import app.ledger
import app.pipeline.jobs as jobs
import app.sure.client
from app.ledger import SECURO, SURE
from app.models import AppSetting, Message, PayeeCategory, Rule, Write
from app.pipeline import categorize
from app.rules.engine import Transaction
from app.sure import ledger as sure_ledger
from app.sure.client import SureAuthError
from helpers import serve_stub
from stubs.stub_sure import SureStubState, make_sure_app

KEY = "sure-key-synthetic"
SURE_ACCOUNT = "00000000-0000-4000-8000-000000000001"
SECURO_ACCOUNT = "securo-acct-1"
CATEGORIES = [
    {"id": "10000000-0000-4000-8000-000000000001", "name": "Dining"},
    {"id": "10000000-0000-4000-8000-000000000002", "name": "Groceries"},
]
PROVIDER = {"name": "synthetic", "label": "Synthetic"}

# Synthetic SMS shape; never real bank text.
REGEX = r"charged for (?P<currency>\w{3}) (?P<amount>[\d.]+) at (?P<payee>.+) on (?P<day>\d{2})-(?P<month>\d{2})-(?P<year>\d{2,4})"
BODY = "Your card ending 1234 was charged for USD 500.00 at CAFE NILE on 15-06-26"


@pytest.fixture(scope="module")
def stub_server():
    # One stub server per module; each test resets its state.
    state = SureStubState(key=KEY)
    thread, server, port = serve_stub(make_sure_app(state))
    yield state, f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture
def sure(stub_server, monkeypatch):
    """Both ledgers keyed, Sure on the stub; the Securo URL is never called."""
    state, url = stub_server
    state.__init__(key=KEY)
    state.categories = list(CATEGORIES)
    monkeypatch.setenv("SURE_API_URL", url)
    monkeypatch.setenv("SURE_API_KEY", KEY)
    monkeypatch.setenv("SECURO_MCP_URL", "http://127.0.0.1:9/mcp")
    monkeypatch.setenv("SECURO_MCP_TOKEN", "synthetic-token")
    monkeypatch.setattr(app.sure.client, "SURE_TIMEOUT", 2.0)
    monkeypatch.setattr(jobs, "JOB_RETRY_BACKOFF", 0)
    return state


@pytest.fixture
def llm(monkeypatch):
    """One LLM provider whose category answers a test scripts; every prompt
    is kept."""
    state = {"answers": [], "prompts": []}
    monkeypatch.setattr(categorize.config, "llm_providers", lambda: [PROVIDER])

    def chat(provider, messages):
        state["prompts"].append(messages)
        return state["answers"].pop(0)

    monkeypatch.setattr(categorize.llm, "chat", chat)
    return state


def txn(**overrides) -> Transaction:
    fields = dict(
        account_id=SURE_ACCOUNT,
        type="outflow",
        date="2026-06-15",
        amount=Decimal("500.00"),
        currency="USD",
        description="CAFE NILE",
        payee="CAFE NILE",
    )
    fields.update(overrides)
    return Transaction(**fields)


def _activate_sure(session):
    session.add(AppSetting(key="active_ledger", value=SURE))
    session.commit()


def _sms(session) -> int:
    session.add(
        Rule(
            sender="ALERTS-BANK", position=1, regex=REGEX, type="outflow",
            securo_account_id=SECURO_ACCOUNT, sure_account_id=SURE_ACCOUNT,
        )
    )
    message = Message(sender="ALERTS-BANK", body=BODY, status="accepted")
    session.add(message)
    session.commit()
    return message.id


def _parse_and_write(session, message_id, monkeypatch):
    # The parse runs in-process; the write it enqueues runs right after.
    queued = []
    monkeypatch.setattr(jobs, "enqueue_write", lambda mid, name=SECURO, **_: queued.append((mid, name)))
    jobs.parse_message(message_id)
    for mid, name in queued:
        jobs.write_message(mid, name)
    session.expire_all()
    return queued


# --- sign and direction ---


@pytest.mark.parametrize(
    "kind, amount, signed, nature",
    [
        ("outflow", Decimal("500.00"), 500.0, "expense"),
        ("inflow", Decimal("500.00"), -500.0, "income"),
        # A refund parsed with a negative amount: the type decides the sign.
        ("inflow", Decimal("-75.50"), -75.5, "income"),
        ("outflow", Decimal("-75.50"), 75.5, "expense"),
    ],
)
def test_write_sends_nature_and_sures_sign(sure, kind, amount, signed, nature):
    result = app.ledger.get(SURE).write(txn(type=kind, amount=amount), 41, False, set())

    sent = sure.posts[-1]["transaction"]
    assert sent["nature"] == nature
    assert sent["amount"] == signed
    # Sure stored the sign the write meant.
    assert next(iter(sure.transactions.values()))["amount"] == signed
    assert result.transaction_id


def test_sign_holds_even_if_sure_ignored_nature():
    # The amount alone already carries Sure's sign: positive out, negative in.
    assert sure_ledger.signed_amount(txn(type="outflow")) == Decimal("500.00")
    assert sure_ledger.signed_amount(txn(type="inflow")) == Decimal("-500.00")


def test_write_sends_payee_as_name_and_the_category(sure):
    app.ledger.get(SURE).write(
        txn(description="CARD PURCHASE CAFE NILE", category_id=CATEGORIES[0]["id"]), 41, False, set()
    )

    sent = sure.posts[-1]["transaction"]
    assert sent["account_id"] == SURE_ACCOUNT
    assert sent["date"] == "2026-06-15"
    assert sent["currency"] == "USD"
    assert sent["name"] == "CAFE NILE"
    assert sent["notes"] == "CARD PURCHASE CAFE NILE"
    assert sent["category_id"] == CATEGORIES[0]["id"]


# --- dedupe ---


def test_external_id_and_fixed_source_make_a_repeat_return_the_same_transaction(sure):
    ledger = app.ledger.get(SURE)

    first = ledger.write(txn(), 41, False, set())
    again = ledger.write(txn(), 41, True, set())

    assert [p["transaction"]["external_id"] for p in sure.posts] == ["sms-41", "sms-41"]
    assert {p["transaction"]["source"] for p in sure.posts} == {"securo-sms-parser"}
    # One stored transaction; the repeat answered its id.
    assert len(sure.transactions) == 1
    assert again.transaction_id == first.transaction_id


def test_another_sms_gets_its_own_transaction(sure):
    ledger = app.ledger.get(SURE)

    first = ledger.write(txn(), 41, False, set())
    second = ledger.write(txn(), 42, False, set())

    assert first.transaction_id != second.transaction_id


# --- refused key ---


@pytest.mark.parametrize("scopes, status", [(["read"], 403)])
def test_read_only_key_is_an_auth_error(sure, scopes, status):
    sure.scopes = scopes

    with pytest.raises(SureAuthError) as caught:
        app.ledger.get(SURE).write(txn(), 41, False, set())

    assert caught.value.status == status


# --- the active ledger end to end ---


def test_new_sms_goes_to_sure_when_sure_is_active(sure, db_session, llm, monkeypatch):
    _activate_sure(db_session)
    message_id = _sms(db_session)
    llm["answers"] = [json.dumps({"category": "Dining"})]

    queued = _parse_and_write(db_session, message_id, monkeypatch)

    # One write, to Sure, on the rule's Sure account; none to Securo.
    assert queued == [(message_id, SURE)]
    writes = db_session.query(Write).filter(Write.message_id == message_id).all()
    assert [(w.ledger, w.status, w.account_id) for w in writes] == [
        (SURE, "succeeded", SURE_ACCOUNT)
    ]
    sent = sure.posts[-1]["transaction"]
    assert sent["external_id"] == f"sms-{message_id}"
    assert (sent["amount"], sent["nature"]) == (500.0, "expense")
    assert writes[0].ledger_transaction_id == next(iter(sure.transactions.values()))["id"]

    # The category came from Sure's list, and Sure's payee memory keeps it.
    assert sent["category_id"] == CATEGORIES[0]["id"]
    assert "Sure categories: Dining, Groceries" in llm["prompts"][0][1]["content"]
    memory = db_session.query(PayeeCategory).one()
    assert (memory.ledger, memory.category_id) == (SURE, CATEGORIES[0]["id"])


def test_sure_payee_memory_answers_without_the_llm(sure, db_session, llm, monkeypatch):
    _activate_sure(db_session)
    db_session.add(PayeeCategory(ledger=SURE, payee_key="cafe nile", category_id=CATEGORIES[1]["id"]))
    message_id = _sms(db_session)

    _parse_and_write(db_session, message_id, monkeypatch)

    assert sure.posts[-1]["transaction"]["category_id"] == CATEGORIES[1]["id"]
    assert llm["prompts"] == []


def test_securo_payee_memory_never_answers_for_sure(sure, db_session, llm, monkeypatch):
    _activate_sure(db_session)
    db_session.add(PayeeCategory(ledger=SECURO, payee_key="cafe nile", category_id="securo-cat-1"))
    message_id = _sms(db_session)
    llm["answers"] = [json.dumps({"category": None})]

    _parse_and_write(db_session, message_id, monkeypatch)

    # Securo's memory is ignored: one LLM ask, and no fit leaves it empty.
    assert len(llm["prompts"]) == 1
    assert "category_id" not in sure.posts[-1]["transaction"]


def test_securo_stays_the_target_when_securo_is_active(sure, db_session, llm, monkeypatch):
    # Both keys set and no stored choice: Securo is active. The parse stores
    # Securo's write row and enqueues it there; Sure is never written.
    message_id = _sms(db_session)
    llm["answers"] = [json.dumps({"category": None})]
    queued = []
    monkeypatch.setattr(jobs, "enqueue_write", lambda mid, name=SECURO, **_: queued.append((mid, name)))
    monkeypatch.setattr(categorize.securo_lists, "categories", lambda: ([], True))

    jobs.parse_message(message_id)

    db_session.expire_all()
    assert queued == [(message_id, SECURO)]
    write = db_session.query(Write).one()
    assert (write.ledger, write.account_id) == (SECURO, SECURO_ACCOUNT)
    assert sure.posts == []


def test_rule_without_a_sure_account_is_refused_when_sure_is_active(sure, db_session, llm, monkeypatch):
    _activate_sure(db_session)
    message_id = _sms(db_session)
    db_session.query(Rule).update({Rule.sure_account_id: None})
    db_session.commit()

    _parse_and_write(db_session, message_id, monkeypatch)

    # A no-account refusal: dead at once, no LLM call, nothing sent.
    write = db_session.query(Write).one()
    assert (write.ledger, write.status, write.error_kind) == (SURE, "dead", "no_account")
    assert llm["prompts"] == []
    assert sure.posts == []


def test_retried_sure_write_stores_the_same_transaction(sure, db_session, llm, monkeypatch):
    _activate_sure(db_session)
    message_id = _sms(db_session)
    llm["answers"] = [json.dumps({"category": None})]
    _parse_and_write(db_session, message_id, monkeypatch)
    first_id = db_session.query(Write).one().ledger_transaction_id

    # The owner retries the row (as after a lost answer): the repeat create
    # answers the stored copy, so the row keeps the one Sure transaction.
    write = db_session.query(Write).one()
    write.status = "dead"
    write.last_error = "synthetic lost answer"
    db_session.commit()
    assert jobs.reset_write_for_retry(db_session, message_id, SURE)
    db_session.commit()
    jobs.write_message(message_id, SURE)

    db_session.expire_all()
    assert db_session.query(Write).one().ledger_transaction_id == first_id
    assert len(sure.posts) == 2
    assert len(sure.transactions) == 1


def test_write_enqueued_for_sure_stays_on_sure_after_a_switch_back(sure, db_session, llm, monkeypatch):
    _activate_sure(db_session)
    message_id = _sms(db_session)
    llm["answers"] = [json.dumps({"category": None})]
    queued = []
    monkeypatch.setattr(jobs, "enqueue_write", lambda mid, name=SECURO, **_: queued.append((mid, name)))
    jobs.parse_message(message_id)

    # The owner switches back to Securo before the write job runs.
    db_session.query(AppSetting).filter(AppSetting.key == "active_ledger").update(
        {AppSetting.value: SECURO}
    )
    db_session.commit()
    for mid, name in queued:
        jobs.write_message(mid, name)

    # The ledger was fixed when the write was requested.
    db_session.expire_all()
    write = db_session.query(Write).one()
    assert (write.ledger, write.status) == (SURE, "succeeded")
    assert len(sure.posts) == 1


# --- transfer legs (#38) ---

DESTINATION = "00000000-0000-4000-8000-000000000002"


def _transfer_rule(session, kind="outflow"):
    # The SMS's rule becomes a Sure transfer to the synthetic destination.
    session.query(Rule).update(
        {Rule.type: kind, Rule.is_transfer: True, Rule.sure_to_account_id: DESTINATION}
    )
    session.commit()


def test_outflow_transfer_writes_two_mirrored_legs(sure):
    result = app.ledger.get(SURE).write(
        txn(to_account_id=DESTINATION, category_id=CATEGORIES[0]["id"]), 41, False, set()
    )

    account_leg, destination_leg = (p["transaction"] for p in sure.posts)
    # The rule's account sends the money: expense, positive, under sms-<id>.
    assert (account_leg["account_id"], account_leg["external_id"]) == (SURE_ACCOUNT, "sms-41")
    assert (account_leg["nature"], account_leg["amount"]) == ("expense", 500.0)
    # The destination receives it: income, negative, under sms-<id>:to.
    assert (destination_leg["account_id"], destination_leg["external_id"]) == (DESTINATION, "sms-41:to")
    assert (destination_leg["nature"], destination_leg["amount"]) == ("income", -500.0)

    # Both legs mirror each other and carry no category, even when the
    # transaction holds one.
    for field in ("date", "currency", "name", "source"):
        assert account_leg[field] == destination_leg[field]
    assert "category_id" not in account_leg and "category_id" not in destination_leg

    # Sure stored the signs the legs meant; the result names both legs.
    stored = {t["external_id"]: t for t in sure.transactions.values()}
    assert (stored["sms-41"]["amount"], stored["sms-41:to"]["amount"]) == (500.0, -500.0)
    assert (result.transaction_id, result.transfer_leg_id) == (
        stored["sms-41"]["id"], stored["sms-41:to"]["id"]
    )


def test_inflow_transfer_swaps_the_accounts(sure):
    app.ledger.get(SURE).write(txn(type="inflow", to_account_id=DESTINATION), 41, False, set())

    account_leg, destination_leg = (p["transaction"] for p in sure.posts)
    # The rule's account receives the money; the destination sends it.
    assert (account_leg["account_id"], account_leg["nature"], account_leg["amount"]) == (
        SURE_ACCOUNT, "income", -500.0
    )
    assert (destination_leg["account_id"], destination_leg["nature"], destination_leg["amount"]) == (
        DESTINATION, "expense", 500.0
    )
    assert destination_leg["external_id"] == "sms-41:to"


def test_transfer_makes_no_link_call(sure):
    app.ledger.get(SURE).write(txn(to_account_id=DESTINATION), 41, False, set())

    # Two creates and nothing else: no transfer endpoint, no list lookup.
    assert len(sure.posts) == 2
    assert sure.calls == []
    assert sure.unserved == []


def test_sure_transfer_is_written_with_both_legs(sure, db_session, llm, monkeypatch):
    _activate_sure(db_session)
    message_id = _sms(db_session)
    _transfer_rule(db_session)

    _parse_and_write(db_session, message_id, monkeypatch)

    # One write row holds both legs; no category was looked for.
    write = db_session.query(Write).one()
    stored = {t["external_id"]: t["id"] for t in sure.transactions.values()}
    assert (write.ledger, write.status, write.attempts) == (SURE, "succeeded", 1)
    assert (write.ledger_transaction_id, write.ledger_transfer_leg_id) == (
        stored[f"sms-{message_id}"], stored[f"sms-{message_id}:to"]
    )
    assert write.category_id is None
    assert llm["prompts"] == []


def test_transfer_is_not_written_until_both_legs_succeed(sure, db_session, llm, monkeypatch):
    _activate_sure(db_session)
    message_id = _sms(db_session)
    _transfer_rule(db_session)
    # The second create (the destination leg) fails once.
    sure.fail_post_numbers = {2}

    with pytest.raises(app.sure.client.SureError):
        _parse_and_write(db_session, message_id, monkeypatch)

    # The account leg landed, but the row is not Written and names no leg.
    db_session.expire_all()
    write = db_session.query(Write).one()
    assert write.status == "pending"
    assert (write.ledger_transaction_id, write.ledger_transfer_leg_id) == (None, None)
    assert len(sure.transactions) == 1

    # The job's retry resends both legs: the account leg answers its stored
    # copy, the destination leg is created, and nothing doubles.
    jobs.write_message(message_id, SURE)

    db_session.expire_all()
    write = db_session.query(Write).one()
    assert [p["transaction"]["external_id"] for p in sure.posts] == [
        f"sms-{message_id}", f"sms-{message_id}:to", f"sms-{message_id}", f"sms-{message_id}:to"
    ]
    stored = {t["external_id"]: t["id"] for t in sure.transactions.values()}
    assert (write.status, write.ledger_transaction_id, write.ledger_transfer_leg_id) == (
        "succeeded", stored[f"sms-{message_id}"], stored[f"sms-{message_id}:to"]
    )
    assert len(sure.transactions) == 2


def test_owner_retry_of_a_transfer_resends_both_legs_without_doubling(sure, db_session, llm, monkeypatch):
    _activate_sure(db_session)
    message_id = _sms(db_session)
    _transfer_rule(db_session)
    _parse_and_write(db_session, message_id, monkeypatch)
    first = db_session.query(Write).one()
    ids = (first.ledger_transaction_id, first.ledger_transfer_leg_id)

    # The owner retries the row as after a lost answer.
    first.status = "dead"
    first.last_error = "synthetic lost answer"
    db_session.commit()
    assert jobs.reset_write_for_retry(db_session, message_id, SURE)
    db_session.commit()
    jobs.write_message(message_id, SURE)

    # Both legs went again; Sure still holds two transactions, the same ids.
    db_session.expire_all()
    write = db_session.query(Write).one()
    assert len(sure.posts) == 4
    assert len(sure.transactions) == 2
    assert (write.status, write.ledger_transaction_id, write.ledger_transfer_leg_id) == (
        "succeeded", *ids
    )
