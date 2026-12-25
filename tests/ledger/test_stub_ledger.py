"""The ledger seam (#33): a stub ledger stands in for Securo end to end.

Each test swaps Securo's factory in app.ledger for an in-process stub, then
drives the real write job, category step and rule page. No MCP endpoint is
configured, so any call that bypassed the seam would fail. Synthetic
accounts, categories and payees only; the repo is public.
"""

from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

import app.ledger
import app.pipeline.notify
import app.main as main_module
import app.pipeline.categorize as categorize
import app.pipeline.jobs as jobs
from app.ledger import Ledger, LedgerAuthError, LedgerError, WriteResult
from app.models import LlmParse, Message, Write
from app.securo.ledger import SecuroLedger
from app.rules.engine import Transaction

ACCOUNTS = [
    {"id": "stub-acct-1", "name": "Stub Everyday"},
    {"id": "stub-acct-2", "name": "Stub Savings"},
]
PROVIDER = {"name": "stub", "base_url": "http://stub", "model": "m", "api_key": "k"}
CATEGORIES = [
    {"id": "stub-cat-1", "name": "Stub Dining"},
    {"id": "stub-cat-2", "name": "Stub Moves"},
]


class StubLedger:
    """Records every call; answers from fixed lists and a scripted outcome."""

    name = "securo"
    label = "Securo"

    def accounts(self):
        return ACCOUNTS, True

    def categories(self):
        return CATEGORIES, True

    def __init__(self):
        self.writes = []
        self.outcome = WriteResult("stub-txn-1", None)
        self.lists_error = None

    def reference_lists(self):
        if self.lists_error is not None:
            raise self.lists_error
        return CATEGORIES, ACCOUNTS

    def transfer_category_id(self, categories):
        return "stub-cat-2"

    def write(self, transaction, message_id, check_existing, claimed):
        self.writes.append((transaction, message_id, check_existing, claimed))
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


@pytest.fixture
def stub(monkeypatch):
    # No Securo endpoint: a call that skipped the seam cannot succeed.
    monkeypatch.delenv("SECURO_MCP_URL", raising=False)
    monkeypatch.delenv("SECURO_MCP_TOKEN", raising=False)

    # The stub replaces Securo's factory for this test only.
    ledger = StubLedger()
    monkeypatch.setitem(app.ledger._registry, app.ledger.SECURO, lambda: ledger)
    return ledger


@pytest.fixture
def pushes(monkeypatch):
    # The jobs run in-process here, so a list records every notification.
    sent = []
    monkeypatch.setattr(app.pipeline.notify, "push", lambda title, body, priority, click: sent.append((title, body)))
    return sent


# Both ledgers must offer what the pipeline calls; a static check of the
# Protocol, since the repo runs no type checker.
_securo: Ledger = SecuroLedger()
_stub: Ledger = StubLedger()


def test_securo_and_stub_cover_the_ledger_protocol():
    members = {"name", "label"} | {
        attr for attr, value in vars(Ledger).items() if callable(value) and not attr.startswith("_")
    }
    for ledger in (SecuroLedger(), StubLedger()):
        assert all(hasattr(ledger, attr) for attr in members), type(ledger).__name__


def txn(**overrides) -> Transaction:
    fields = dict(
        account_id="stub-acct-1",
        type="outflow",
        date="2026-06-15",
        amount=Decimal("120.00"),
        currency="USD",
        description="SYNTHETIC CAFE",
        payee="SYNTHETIC CAFE",
    )
    fields.update(overrides)
    return Transaction(**fields)


def _parsed_message(session, transaction: Transaction) -> int:
    """A parsed SMS with its transaction stored, ready for the write job."""
    message = Message(sender="ALERTS-BANK", body="synthetic alert", status="parsed")
    session.add(message)
    session.flush()
    jobs.store_parsed_transaction(session, message.id, None, transaction)
    session.commit()
    return message.id


def test_write_job_writes_through_the_stub(db_session, stub):
    message_id = _parsed_message(db_session, txn())

    jobs.write_message(message_id)

    # The stub got the stored transaction, with no adopt check on a first try.
    [(sent, sent_id, check_existing, _claimed)] = stub.writes
    assert (sent.account_id, sent.amount, sent_id) == ("stub-acct-1", Decimal("120.00"), message_id)
    assert check_existing is False

    # The row records the stub's id as written.
    db_session.expire_all()
    write = db_session.query(Write).filter(Write.message_id == message_id).one()
    assert (write.status, write.ledger_transaction_id) == ("succeeded", "stub-txn-1")
    assert write.ledger == "securo"
    # Written is per ledger: the message stays at its pipeline stage.
    assert db_session.get(Message, message_id).status == "parsed"


def test_write_job_keeps_the_transfer_leg_id(db_session, stub):
    stub.outcome = WriteResult("stub-txn-1", "stub-leg-1")
    message_id = _parsed_message(db_session, txn(to_account_id="stub-acct-2"))

    jobs.write_message(message_id)

    db_session.expire_all()
    write = db_session.query(Write).filter(Write.message_id == message_id).one()
    assert write.ledger_transfer_leg_id == "stub-leg-1"


def test_auth_refusal_from_any_ledger_dead_letters_at_once(db_session, stub, pushes):
    # The refusal that starts an episode carries the episode flag.
    refusal = LedgerAuthError("stub: credentials refused")
    refusal.episode = True
    stub.outcome = refusal
    message_id = _parsed_message(db_session, txn())

    jobs.write_message(message_id)

    # The episode notice fires once, and the row waits on it as a dead letter.
    assert [title for title, _ in pushes] == ["Securo token expired"]
    db_session.expire_all()
    write = db_session.query(Write).filter(Write.message_id == message_id).one()
    assert (write.status, write.error_kind) == ("dead", "auth")


def test_other_ledger_failure_counts_an_attempt_and_raises(db_session, stub):
    # A plain ledger failure on the first attempt.
    stub.outcome = LedgerError("stub: unavailable")
    message_id = _parsed_message(db_session, txn())

    # The job raises so RQ retries it; the row stays pending until exhausted.
    with pytest.raises(LedgerError):
        jobs.write_message(message_id)

    db_session.expire_all()
    write = db_session.query(Write).filter(Write.message_id == message_id).one()
    assert (write.status, write.attempts, write.error_kind) == ("pending", 1, "other")


def test_last_failed_attempt_names_the_ledger_in_the_notice(db_session, stub, pushes):
    # One attempt is left before the row dead-letters.
    stub.outcome = LedgerError("stub: unavailable")
    message_id = _parsed_message(db_session, txn())
    write = db_session.query(Write).filter(Write.message_id == message_id).one()
    write.attempts = jobs.MAX_ATTEMPTS - 1
    db_session.commit()

    # The pipeline's own write, the kind that notifies (#27).
    with pytest.raises(LedgerError):
        jobs.write_message(message_id, automatic=True)

    # The notice quotes the ledger's label, as it did before the seam.
    [(_, body)] = pushes
    assert body.startswith("Securo write failed")


def _unmatched_message(session) -> int:
    """An accepted SMS from a sender with no rules, bound for the LLM fallback."""
    message = Message(sender="UNKNOWN-BANK", body="synthetic unknown format", status="accepted")
    session.add(message)
    session.commit()
    return message.id


def test_llm_fallback_auth_refusal_dead_letters_the_parse(db_session, stub, monkeypatch):
    # The fallback reads the active ledger's lists: Securo, the stubbed one.
    monkeypatch.setattr(app.ledger.config, "securo_configured", lambda: True)
    # A provider is set, so the fallback reaches the ledger's lists.
    monkeypatch.setattr(jobs.config, "llm_providers", lambda: [PROVIDER])
    stub.lists_error = LedgerAuthError("stub: credentials refused")
    message_id = _unmatched_message(db_session)

    jobs.parse_message(message_id)

    # Retrying cannot fix refused credentials: the parse stops at once.
    db_session.expire_all()
    parse = db_session.query(LlmParse).filter(LlmParse.message_id == message_id).one()
    assert (parse.status, parse.error_kind) == ("dead", "auth")


def test_llm_fallback_list_failure_raises_for_a_retry(db_session, stub, monkeypatch):
    # The fallback reads the active ledger's lists: Securo, the stubbed one.
    monkeypatch.setattr(app.ledger.config, "securo_configured", lambda: True)
    # The lists are read live, so a ledger failure reaches the retry policy.
    monkeypatch.setattr(jobs.config, "llm_providers", lambda: [PROVIDER])
    stub.lists_error = LedgerError("stub: unavailable")
    message_id = _unmatched_message(db_session)

    with pytest.raises(LedgerError):
        jobs.parse_message(message_id)

    db_session.expire_all()
    parse = db_session.query(LlmParse).filter(LlmParse.message_id == message_id).one()
    assert (parse.status, parse.error_kind, parse.attempts) == (None, "other", 1)


def test_category_step_reads_the_stub(db_session, stub):
    transfer = txn(to_account_id="stub-acct-2")

    categorize.assign_category(db_session, Message(sender="ALERTS-BANK", body="x"), transfer)

    assert transfer.category_id == "stub-cat-2"


def test_rule_page_lists_the_stub_accounts(db_session, stub, monkeypatch):
    # The grid asks only a ledger with its keys set for accounts (#36).
    monkeypatch.setenv("SECURO_MCP_URL", "http://stub/mcp")
    monkeypatch.setenv("SECURO_MCP_TOKEN", "t")
    body = TestClient(main_module.app).get("/rules/new").text

    assert "Stub Everyday" in body
