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
import app.main as main_module
import app.pipeline.categorize as categorize
import app.pipeline.jobs as jobs
from app.ledger import LedgerAuthError, LedgerError, WriteResult
from app.models import Message, Write
from app.rules.engine import Transaction

ACCOUNTS = [{"id": "stub-acct-1", "name": "Stub Everyday"}]
CATEGORIES = [
    {"id": "stub-cat-1", "name": "Stub Dining"},
    {"id": "stub-cat-2", "name": "Stub Moves"},
]


class StubLedger:
    """Records every call; answers from fixed lists and a scripted outcome."""

    name = "securo"
    label = "Securo"

    def __init__(self):
        self.writes = []
        self.outcome = WriteResult("stub-txn-1", None)

    def accounts(self):
        return ACCOUNTS, True

    def categories(self):
        return CATEGORIES, True

    def reference_lists(self):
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
    assert (write.status, write.securo_transaction_id) == ("succeeded", "stub-txn-1")
    assert db_session.get(Message, message_id).status == "written"


def test_write_job_keeps_the_transfer_leg_id(db_session, stub):
    stub.outcome = WriteResult("stub-txn-1", "stub-leg-1")
    message_id = _parsed_message(db_session, txn(to_account_id="stub-acct-2"))

    jobs.write_message(message_id)

    db_session.expire_all()
    write = db_session.query(Write).filter(Write.message_id == message_id).one()
    assert write.securo_transfer_leg_id == "stub-leg-1"


def test_auth_refusal_from_any_ledger_dead_letters_at_once(db_session, stub):
    stub.outcome = LedgerAuthError("stub: credentials refused")
    message_id = _parsed_message(db_session, txn())

    jobs.write_message(message_id)

    db_session.expire_all()
    write = db_session.query(Write).filter(Write.message_id == message_id).one()
    assert (write.status, write.error_kind) == ("dead", "auth")


def test_other_ledger_failure_counts_an_attempt_and_raises(db_session, stub):
    stub.outcome = LedgerError("stub: unavailable")
    message_id = _parsed_message(db_session, txn())

    # The job raises so RQ retries it; the row stays pending until exhausted.
    with pytest.raises(LedgerError):
        jobs.write_message(message_id)

    db_session.expire_all()
    write = db_session.query(Write).filter(Write.message_id == message_id).one()
    assert (write.status, write.attempts, write.error_kind) == ("pending", 1, "other")


def test_category_step_reads_the_stub(db_session, stub):
    transfer = txn(to_account_id="stub-acct-2")

    categorize.assign_category(db_session, Message(sender="ALERTS-BANK", body="x"), transfer)

    assert transfer.category_id == "stub-cat-2"


def test_rule_page_lists_the_stub_accounts(db_session, stub):
    body = TestClient(main_module.app).get("/rules/new").text

    assert "Stub Everyday" in body
