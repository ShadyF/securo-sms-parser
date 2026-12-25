"""Per-ledger data model (#34): one parsed transaction, one write per ledger.

Stub ledgers stand in for Securo and Sure, so the real jobs run with no
endpoint configured. Synthetic accounts, categories and payees only; the
repo is public.
"""

from datetime import datetime, timezone
from decimal import Decimal

import pytest

import app.ledger
import app.pipeline.jobs as jobs
from app.ledger import SECURO, SURE, WriteResult, resolve_active_ledger
from app.models import AppSetting, Message, ParsedTransaction, PayeeCategory, Rule, Write
from app.pipeline import categorize
from app.rules.engine import Transaction, find_transaction


class RecordingLedger:
    """Records every write and answers with an id that names the ledger."""

    def __init__(self, name: str, label: str):
        self.name = name
        self.label = label
        self.writes = []

    def accounts(self):
        return [], True

    def categories(self):
        return [], True

    def reference_lists(self):
        return [], []

    def transfer_category_id(self, categories):
        return None

    def write(self, transaction, message_id, check_existing, claimed):
        self.writes.append((transaction, claimed))
        return WriteResult(f"{self.name}-txn-{message_id}")


@pytest.fixture
def ledgers(monkeypatch):
    # No Securo endpoint: a call that skipped the seam cannot succeed.
    monkeypatch.delenv("SECURO_MCP_URL", raising=False)
    monkeypatch.delenv("SECURO_MCP_TOKEN", raising=False)

    # One stub per ledger key, for this test only.
    stubs = {SECURO: RecordingLedger(SECURO, "Securo"), SURE: RecordingLedger(SURE, "Sure")}
    for key, stub in stubs.items():
        monkeypatch.setitem(app.ledger._registry, key, lambda stub=stub: stub)
    return stubs


def txn(**overrides) -> Transaction:
    fields = dict(
        account_id="securo-acct-1",
        type="outflow",
        date="2026-06-15",
        amount=Decimal("120.00"),
        currency="USD",
        description="SYNTHETIC CAFE",
        payee="SYNTHETIC CAFE",
    )
    fields.update(overrides)
    return Transaction(**fields)


def _message(session, body: str = "synthetic alert") -> int:
    message = Message(sender="ALERTS-BANK", body=body, status="parsed")
    session.add(message)
    session.flush()
    return message.id


def _write(session, message_id: int, ledger_name: str) -> Write:
    session.expire_all()
    return (
        session.query(Write)
        .filter(Write.message_id == message_id, Write.ledger == ledger_name)
        .one()
    )


def test_each_ledger_gets_its_own_write_over_one_parsed_transaction(db_session, ledgers):
    message_id = _message(db_session)

    # Both ledgers' writes share the parse; each keeps its own account.
    jobs.store_parsed_transaction(db_session, message_id, None, txn())
    jobs.store_parsed_transaction(
        db_session, message_id, None, txn(account_id="sure-acct-1"), ledger_name=SURE
    )
    db_session.commit()
    assert db_session.query(ParsedTransaction).filter_by(message_id=message_id).count() == 1

    jobs.write_message(message_id, SURE)

    # Only Sure was called, with Sure's account and the shared parse.
    assert ledgers[SECURO].writes == []
    [(sent, _claimed)] = ledgers[SURE].writes
    assert (sent.account_id, sent.amount, sent.payee) == (
        "sure-acct-1", Decimal("120.00"), "SYNTHETIC CAFE",
    )

    # Sure's row is written; Securo's row is untouched and still pending.
    sure = _write(db_session, message_id, SURE)
    assert (sure.status, sure.ledger_transaction_id) == ("succeeded", f"sure-txn-{message_id}")
    securo = _write(db_session, message_id, SECURO)
    assert (securo.status, securo.ledger_transaction_id, securo.attempts) == ("pending", None, 0)

    # The message status stays the pipeline stage.
    assert db_session.get(Message, message_id).status == "parsed"


def test_adoption_skips_only_ids_claimed_in_the_same_ledger(db_session, ledgers):
    # Another SMS already recorded one id in each ledger.
    other = _message(db_session, "other alert")
    db_session.add_all([
        Write(message_id=other, ledger=SECURO, status="succeeded", attempts=1,
              ledger_transaction_id="shared-id-1"),
        Write(message_id=other, ledger=SURE, status="succeeded", attempts=1,
              ledger_transaction_id="sure-id-9", ledger_transfer_leg_id="sure-leg-9"),
    ])
    message_id = _message(db_session)
    jobs.store_parsed_transaction(db_session, message_id, None, txn(), ledger_name=SURE)
    db_session.commit()

    jobs.write_message(message_id, SURE)

    # Sure's claimed set holds Sure's ids only, never Securo's.
    [(_sent, claimed)] = ledgers[SURE].writes
    assert claimed == {"sure-id-9", "sure-leg-9"}


def test_rule_without_an_account_for_the_ledger_is_refused_at_write(db_session, ledgers, monkeypatch):
    # The rule has a Sure account only: it still parses, Securo refuses it.
    db_session.add(Rule(
        sender="ALERTS-BANK", position=1, regex=r"Paid (?P<amount>\d+) at (?P<payee>.+)",
        type="outflow", sure_account_id="sure-acct-1",
    ))
    message = Message(sender="ALERTS-BANK", body="Paid 40 at SYNTHETIC GROCER", status="accepted")
    db_session.add(message)
    db_session.commit()
    monkeypatch.setattr(jobs, "enqueue_write", lambda mid, ledger_name=SECURO, **_: None)
    monkeypatch.setattr(categorize, "categorization_enabled", lambda session: False)

    jobs.parse_message(message.id)
    jobs.write_message(message.id)

    # The parse is stored; the Securo write dead-letters as a no-account
    # refusal without calling Securo.
    parsed = db_session.query(ParsedTransaction).filter_by(message_id=message.id).one()
    assert (parsed.amount, parsed.payee) == (Decimal("40.00"), "SYNTHETIC GROCER")
    write = _write(db_session, message.id, SECURO)
    assert (write.status, write.error_kind, write.account_id) == ("dead", "no_account", None)
    assert write.last_error == "rule has no Securo account"
    assert ledgers[SECURO].writes == []


def test_retry_of_a_no_account_refusal_takes_the_rules_accounts_again(db_session, ledgers):
    # A refused Securo write for a rule that had no Securo account.
    rule = Rule(sender="ALERTS-BANK", position=1, regex="x", type="outflow",
                sure_account_id="sure-acct-1")
    db_session.add(rule)
    db_session.flush()
    message_id = _message(db_session)
    jobs.store_parsed_transaction(db_session, message_id, rule.id, txn(account_id=None))
    write = _write(db_session, message_id, SECURO)
    write.status, write.error_kind = "dead", "no_account"
    db_session.commit()

    # The owner adds a Securo account, then retries.
    rule.securo_account_id = "securo-acct-2"
    assert jobs.reset_write_for_retry(db_session, message_id) is True
    db_session.commit()
    jobs.write_message(message_id)

    # The retry sent the rule's current account and the write succeeded.
    [(sent, _claimed)] = ledgers[SECURO].writes
    assert sent.account_id == "securo-acct-2"
    assert _write(db_session, message_id, SECURO).status == "succeeded"


def test_payee_memory_never_answers_for_the_other_ledger(db_session):
    sale = txn()

    # Sure learns a category for the payee; Securo still knows nothing.
    categorize.remember(db_session, sale, "sure-cat-1", SURE)
    db_session.flush()
    assert categorize.remembered(db_session, sale, SURE) == "sure-cat-1"
    assert categorize.remembered(db_session, sale, SECURO) is None

    # Securo's own pick lives next to Sure's under the same payee key.
    categorize.remember(db_session, sale, "securo-cat-1", SECURO)
    db_session.flush()
    rows = {(r.ledger, r.category_id) for r in db_session.query(PayeeCategory)}
    assert rows == {(SURE, "sure-cat-1"), (SECURO, "securo-cat-1")}


@pytest.mark.parametrize(
    ("fields", "securo", "sure"),
    [
        (dict(securo_account_id="a1"), ("a1", None), (None, None)),
        (dict(securo_account_id="a1", securo_to_account_id="a2"), ("a1", None), (None, None)),
        (
            dict(is_transfer=True, securo_account_id="a1", securo_to_account_id="a2",
                 sure_account_id="s1"),
            ("a1", "a2"),
            (None, None),
        ),
        (
            dict(is_transfer=True, sure_account_id="s1", sure_to_account_id="s2"),
            (None, None),
            ("s1", "s2"),
        ),
    ],
    ids=["plain", "plain-ignores-destination", "transfer-missing-sure-leg", "sure-only-transfer"],
)
def test_rule_accounts_per_ledger(fields, securo, sure):
    # A transfer rule without both accounts for a ledger has none there.
    rule = Rule(sender="ALERTS-BANK", position=1, regex="x", type="outflow", **fields)
    assert rule.accounts_for(SECURO) == securo
    assert rule.accounts_for(SURE) == sure


def test_engine_carries_the_named_ledgers_accounts():
    rule = Rule(
        id=7, sender="ALERTS-BANK", position=1, regex=r"Moved (?P<amount>\d+) (?P<payee>\w+)",
        type="outflow", is_transfer=True, securo_account_id="a1", securo_to_account_id="a2",
        sure_account_id="s1", sure_to_account_id="s2",
    )
    body = "Moved 10 SYNTHETIC"
    received = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)

    sure = find_transaction([rule], body, received_at=received, ledger=SURE)
    assert (sure.account_id, sure.to_account_id) == ("s1", "s2")
    securo = find_transaction([rule], body, received_at=received)
    assert (securo.account_id, securo.to_account_id) == ("a1", "a2")


@pytest.mark.parametrize(
    ("stored", "securo_set", "sure_set", "active"),
    [
        (None, True, True, SECURO),
        (None, False, False, SURE),
        (SURE, True, True, SURE),
        ("bogus", True, True, SECURO),
        (SURE, True, False, SECURO),
        (SECURO, False, True, SURE),
        (None, False, True, SURE),
    ],
)
def test_active_ledger_resolution(stored, securo_set, sure_set, active):
    # Missing row: Securo if its key is set, else Sure; one key set wins.
    assert resolve_active_ledger(stored, securo_set, sure_set) == active


def test_active_ledger_reads_the_stored_setting(db_session, monkeypatch):
    # Both keys set: the stored row decides, and no row means Securo.
    monkeypatch.setattr(app.ledger.config, "securo_configured", lambda: True)
    monkeypatch.setattr(app.ledger.config, "sure_configured", lambda: True)
    assert app.ledger.active_ledger(db_session) == SECURO
    db_session.add(AppSetting(key=app.ledger.ACTIVE_LEDGER_KEY, value=SURE))
    db_session.flush()
    assert app.ledger.active_ledger(db_session) == SURE
