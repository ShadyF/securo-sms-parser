"""No-account refusals (#40): one waiting group per rule and ledger.

An automatic write whose rule has no account for its ledger dead-letters at
once with error_kind no_account (ADR 0001). The Inbox shows these as one
pinned row per rule and ledger, which stays while any of them waits; it
does not hide when the rule is edited or the active ledger switches back.

This module owns the waiting query and the refusal itself, which tells the
write job whether the SMS opened its rule's row: only that SMS notifies,
and every later SMS joins silently while the row stands. The retry and discard of
a whole group live in jobs, which owns the retry policy. A refused write
whose rule was deleted belongs to no group; it stays an ordinary dead
letter row, since there is no rule to fix.
"""

from typing import Optional

from sqlalchemy import and_, or_

from app.models import ParsedTransaction, Rule, Write

KIND = "no_account"


def _waiting_query(session):
    """Dead no-account writes joined to the rule their parse names."""
    return (
        session.query(Write, ParsedTransaction.rule_id)
        .join(ParsedTransaction, ParsedTransaction.message_id == Write.message_id)
        .filter(Write.status == "dead", Write.error_kind == KIND)
        .filter(ParsedTransaction.rule_id.isnot(None))
    )


def waiting(session, ledger_name: str, rule_id: int) -> list[Write]:
    """The writes one rule's refusal row holds on one ledger, oldest first."""
    rows = (
        _waiting_query(session)
        .filter(Write.ledger == ledger_name, ParsedTransaction.rule_id == rule_id)
        .order_by(Write.id)
        .all()
    )
    return [write for write, _ in rows]


def groups(session) -> list[dict]:
    """Every standing refusal row: the ledger, the rule and its waiting writes.

    Rows come in rule id order within ledger order, so the pinned list keeps
    a stable place for each rule.
    """
    # Group the waiting writes by ledger and rule.
    grouped: dict[tuple[str, int], list[Write]] = {}
    for write, rule_id in _waiting_query(session).order_by(Write.id).all():
        grouped.setdefault((write.ledger, rule_id), []).append(write)

    # A group needs its rule: a deleted rule nulls the pointer, but a
    # concurrent delete may still leave a stale id behind.
    rows = []
    for (ledger_name, rule_id), writes in sorted(grouped.items()):
        rule = session.get(Rule, rule_id)
        if rule is None:
            continue
        rows.append({"ledger": ledger_name, "rule": rule, "writes": writes})
    return rows


def grouped_write_ids(session) -> set[int]:
    """The ids of writes that a refusal row holds, so the queue skips them."""
    return {write.id for row in groups(session) for write in row["writes"]}


def refusal_text(label: str) -> str:
    """The error a refused write keeps; a retry keeps it as its marker."""
    return f"rule has no {label} account"


def refuse(session, message_id: int, ledger_name: str, label: str) -> Optional[int]:
    """Dead-letter a write as a no-account refusal; returns its rule id when
    the refusal opened that rule's row, else None.

    The rule row is locked first, so two refusals of the same rule run one
    after the other: the second sees the first one's dead write and joins
    its row. A row stands while another refusal of the rule waits (dead),
    or while one is back on the queue from Retry all or the save offer
    (pending, still carrying the refusal text): a new SMS in that window
    joins it too. A write whose rule was deleted opens no row. A reset
    write that never runs (its enqueue failed) keeps the row standing for
    the notification; the owner retries it from the SMS list.
    """
    # The write and the rule its parse names, the rule under lock.
    write = (
        session.query(Write)
        .filter(Write.message_id == message_id, Write.ledger == ledger_name)
        .one()
    )
    rule_id = write.parsed.rule_id if write.parsed is not None else None
    rule = session.get(Rule, rule_id, with_for_update=True) if rule_id is not None else None

    # Record the refusal in the same transaction as the check below.
    write.last_error = refusal_text(label)
    write.error_kind = KIND
    write.status = "dead"
    session.flush()
    if rule is None:
        return None

    # Any other waiting or retried refusal of the rule means the row stands.
    standing = (
        session.query(Write.id)
        .join(ParsedTransaction, ParsedTransaction.message_id == Write.message_id)
        .filter(
            Write.ledger == write.ledger,
            ParsedTransaction.rule_id == rule.id,
            Write.id != write.id,
            or_(
                and_(Write.status == "dead", Write.error_kind == KIND),
                and_(Write.status == "pending", Write.last_error == refusal_text(label)),
            ),
        )
        .first()
    )
    return None if standing is not None else rule.id
