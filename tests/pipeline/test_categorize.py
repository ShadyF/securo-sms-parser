"""The category step (#21): payee memory first, then one LLM pick, else none.

Service tests with the Securo list and the LLM call stubbed in-process; no
real endpoint is contacted. Synthetic payees and category names only; the
repo is public.
"""

import json
from datetime import datetime, timezone
from decimal import Decimal

import pytest

import app.pipeline.categorize as categorize
import app.pipeline.jobs as jobs
from app.models import Message, PayeeCategory, Rule, Write
from app.pipeline import llm
from app.rules.engine import Transaction

CATEGORIES = [
    {"id": "cat-1", "name": "Dining"},
    {"id": "cat-2", "name": "Transfers"},
]
PROVIDER = {"name": "stub", "base_url": "http://stub", "model": "m", "api_key": "k"}
BODY = "Card 1234 charged 500.00 USD at CAFE  NILE on 15-06-26"
REGEX = (
    r"charged (?P<amount>[\d.]+) (?P<currency>\w{3}) at (?P<payee>.+) on "
    r"(?P<day>\d{2})-(?P<month>\d{2})-(?P<year>\d{2,4})"
)


@pytest.fixture
def env(monkeypatch):
    """Live category list and one LLM provider whose answers a test scripts."""
    state = {"categories": (CATEGORIES, True), "answers": [], "calls": 0}
    # Only Securo's keys set: Securo is the active ledger the parse job reads.
    # The URL is never called; the lists below are patched.
    monkeypatch.setenv("SECURO_MCP_URL", "http://127.0.0.1:9/mcp")
    monkeypatch.setenv("SECURO_MCP_TOKEN", "synthetic-token")
    monkeypatch.delenv("SURE_API_URL", raising=False)
    monkeypatch.delenv("SURE_API_KEY", raising=False)
    monkeypatch.setattr(categorize.securo_lists, "categories", lambda: state["categories"])
    monkeypatch.setattr(categorize.config, "llm_providers", lambda: [PROVIDER])

    def chat(provider, messages):
        state["calls"] += 1
        answer = state["answers"].pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(categorize.llm, "chat", chat)
    return state


def txn(**overrides) -> Transaction:
    fields = dict(
        account_id="acct-1",
        type="outflow",
        date="2026-06-15",
        amount=Decimal("500.00"),
        currency="USD",
        description="CAFE  NILE",
        payee="CAFE  NILE",
    )
    fields.update(overrides)
    return Transaction(**fields)


def message() -> Message:
    return Message(sender="ALERTS-BANK", body=BODY, status="accepted")


def test_payee_key_folds_case_and_spaces():
    assert categorize.payee_key(txn()) == "cafe nile"
    # Without a payee the description is the key.
    assert categorize.payee_key(txn(payee=None, description="ATM  Cash")) == "atm cash"


def test_transfer_takes_the_transfers_category_without_asking(db_session, env):
    t = txn(to_account_id="acct-2")

    categorize.assign_category(db_session, message(), t)
    assert t.category_id == "cat-2"
    assert env["calls"] == 0


def test_payee_memory_answers_without_the_llm(db_session, env):
    db_session.add(PayeeCategory(ledger="securo", payee_key="cafe nile", category_id="cat-1"))
    db_session.commit()
    t = txn()

    categorize.assign_category(db_session, message(), t)
    assert t.category_id == "cat-1"
    assert env["calls"] == 0


def test_llm_pick_is_used_and_remembered(db_session, env):
    env["answers"] = [json.dumps({"category": "Dining"})]
    t = txn()

    categorize.assign_category(db_session, message(), t)
    db_session.commit()

    assert t.category_id == "cat-1"
    assert db_session.query(PayeeCategory).one().category_id == "cat-1"


def test_memory_pointing_at_a_deleted_category_asks_the_llm(db_session, env):
    db_session.add(PayeeCategory(ledger="securo", payee_key="cafe nile", category_id="cat-gone"))
    db_session.commit()
    env["answers"] = [json.dumps({"category": "Dining"})]
    t = txn()

    categorize.assign_category(db_session, message(), t)
    db_session.commit()

    assert t.category_id == "cat-1"
    assert db_session.query(PayeeCategory).one().category_id == "cat-1"


@pytest.mark.parametrize(
    "answer",
    [
        json.dumps({"category": None}),
        json.dumps({"category": "Not A Securo Category"}),
        llm.LlmError("provider HTTP 500"),
    ],
)
def test_no_fit_leaves_the_category_empty(db_session, env, answer):
    env["answers"] = [answer]
    t = txn()

    categorize.assign_category(db_session, message(), t)
    assert t.category_id is None
    assert db_session.query(PayeeCategory).count() == 0


def test_unavailable_category_list_leaves_it_empty(db_session, env):
    env["categories"] = ([], False)
    t = txn()

    categorize.assign_category(db_session, message(), t)
    assert t.category_id is None
    assert env["calls"] == 0


def test_no_llm_provider_leaves_it_empty(db_session, env, monkeypatch):
    monkeypatch.setattr(categorize.config, "llm_providers", lambda: [])
    t = txn()

    categorize.assign_category(db_session, message(), t)
    assert t.category_id is None


def test_parse_job_writes_without_a_category_when_nothing_fits(
    db_session, env, monkeypatch
):
    # The rule matches, but no category fits: the write goes out with none,
    # and the owner sets it in Securo (owner decision).
    env["answers"] = [json.dumps({"category": None})]
    enqueued = []
    monkeypatch.setattr(
        jobs, "enqueue_write", lambda mid, ledger_name="securo", **_: enqueued.append(mid)
    )
    db_session.add(
        Rule(sender="ALERTS-BANK", position=1, regex=REGEX, type="outflow", securo_account_id="acct-1")
    )
    msg = Message(
        sender="ALERTS-BANK", body=BODY, status="accepted",
        received_at=datetime(2026, 6, 15, tzinfo=timezone.utc),
    )
    db_session.add(msg)
    db_session.commit()

    jobs.parse_message(msg.id)

    db_session.expire_all()
    write = db_session.query(Write).one()
    assert (write.status, write.category_id) == ("pending", None)
    assert write.parsed.amount == Decimal("500.00")
    assert db_session.get(Message, msg.id).status == "parsed"
    assert enqueued == [msg.id]


def test_parse_job_writes_when_the_category_is_known(db_session, env, monkeypatch):
    enqueued = []
    monkeypatch.setattr(
        jobs, "enqueue_write", lambda mid, ledger_name="securo", **_: enqueued.append(mid)
    )
    db_session.add(PayeeCategory(ledger="securo", payee_key="cafe nile", category_id="cat-1"))
    db_session.add(
        Rule(sender="ALERTS-BANK", position=1, regex=REGEX, type="outflow", securo_account_id="acct-1")
    )
    msg = Message(sender="ALERTS-BANK", body=BODY, status="accepted")
    db_session.add(msg)
    db_session.commit()

    jobs.parse_message(msg.id)

    db_session.expire_all()
    write = db_session.query(Write).one()
    assert (write.status, write.category_id) == ("pending", "cat-1")
    assert db_session.get(Message, msg.id).status == "parsed"
    assert enqueued == [msg.id]


def test_switch_off_sets_no_category_not_even_for_a_seen_payee(db_session, env):
    categorize.set_categorization_enabled(db_session, False)
    db_session.add(PayeeCategory(ledger="securo", payee_key="cafe nile", category_id="cat-1"))
    db_session.commit()

    # A seen payee gets no category, and the LLM is never called.
    known = txn()
    categorize.assign_category(db_session, message(), known)
    assert known.category_id is None

    new = txn(payee="KIOSK", description="KIOSK")
    categorize.assign_category(db_session, message(), new)
    assert new.category_id is None
    assert env["calls"] == 0


def test_switch_off_keeps_the_transfers_category(db_session, env):
    categorize.set_categorization_enabled(db_session, False)
    db_session.commit()
    t = txn(to_account_id="acct-2")

    categorize.assign_category(db_session, message(), t)
    assert t.category_id == "cat-2"
    assert env["calls"] == 0


def test_switch_defaults_on_and_turns_back_on(db_session):
    assert categorize.categorization_enabled(db_session) is True
    categorize.set_categorization_enabled(db_session, False)
    assert categorize.categorization_enabled(db_session) is False
    categorize.set_categorization_enabled(db_session, True)
    assert categorize.categorization_enabled(db_session) is True


# --- the stored category source (#44) ---


def test_each_step_records_its_source(db_session, env):
    # A transfer, the LLM's pick, then the payee memory for the same payee.
    transfer = txn(to_account_id="acct-2")
    categorize.assign_category(db_session, message(), transfer)
    picked = txn()
    env["answers"] = [json.dumps({"category": "Dining"})]
    categorize.assign_category(db_session, message(), picked)
    again = txn()
    categorize.assign_category(db_session, message(), again)

    # No fit from the LLM leaves no category.
    unknown = txn(payee="KIOSK", description="KIOSK")
    env["answers"] = [json.dumps({"category": None})]
    categorize.assign_category(db_session, message(), unknown)

    assert [(t.category_id, t.category_source) for t in (transfer, picked, again, unknown)] == [
        ("cat-2", "transfer"), ("cat-1", "llm"), ("cat-1", "memory"), (None, "none"),
    ]


def test_switch_off_records_no_category(db_session, env):
    categorize.set_categorization_enabled(db_session, False)
    db_session.commit()
    # A category the transaction carried in is dropped, not left beside "none".
    t = txn(category_id="cat-1")

    categorize.assign_category(db_session, message(), t)

    assert (t.category_id, t.category_source) == (None, "none")


@pytest.mark.parametrize("remembered, answers, expected", [
    (None, [json.dumps({"category": "Dining"})], ("cat-1", "llm")),
    ("cat-1", [], ("cat-1", "memory")),
    (None, [json.dumps({"category": None})], (None, "none")),
])
def test_parse_job_stores_the_source_on_the_write(db_session, env, monkeypatch, remembered, answers, expected):
    # One SMS from a known or new payee through the real parse job.
    monkeypatch.setattr(jobs, "enqueue_write", lambda *a, **k: None)
    env["answers"] = answers
    if remembered:
        db_session.add(PayeeCategory(ledger="securo", payee_key="cafe nile", category_id=remembered))
    db_session.add(
        Rule(sender="ALERTS-BANK", position=1, regex=REGEX, type="outflow", securo_account_id="acct-1")
    )
    msg = Message(sender="ALERTS-BANK", body=BODY, status="accepted")
    db_session.add(msg)
    db_session.commit()

    jobs.parse_message(msg.id)

    # The write row keeps the category with the step that found it.
    db_session.expire_all()
    write = db_session.query(Write).one()
    assert (write.category_id, write.category_source) == expected


def test_a_rule_without_an_account_stores_no_category(db_session, env, monkeypatch):
    # The category step never runs for a write that will be refused.
    monkeypatch.setattr(jobs, "enqueue_write", lambda *a, **k: None)
    db_session.add(Rule(sender="ALERTS-BANK", position=1, regex=REGEX, type="outflow"))
    msg = Message(sender="ALERTS-BANK", body=BODY, status="accepted")
    db_session.add(msg)
    db_session.commit()

    jobs.parse_message(msg.id)

    db_session.expire_all()
    write = db_session.query(Write).one()
    assert (write.category_id, write.category_source) == (None, "none")
    assert env["calls"] == 0
