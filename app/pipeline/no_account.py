"""No-account refusals (#40): one waiting group per rule and ledger.

An automatic write whose rule has no account for its ledger dead-letters at
once with error_kind no_account (ADR 0001). The Inbox shows these as one
pinned row per rule and ledger, which stays while any of them waits; it
does not hide when the rule is edited or the active ledger switches back.

This module owns the waiting query and the notification decision: one
normal-priority notification when the first SMS of a rule is refused, and
silence for every later SMS while the row stands. The retry and discard of
a whole group live in jobs, which owns the retry policy. A refused write
whose rule was deleted belongs to no group; it stays an ordinary dead
letter row, since there is no rule to fix.
"""

from typing import Optional

from app.models import ParsedTransaction, Rule, Write
from app.pipeline import notify
from app.web.inbox import keys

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


def starts_row(session, write_id: int) -> Optional[tuple[int, str]]:
    """(rule id, ledger) when this refused write opened its rule's row.

    The oldest waiting write of a group owns the row. Each refusal commits
    before it asks, so of two refusals racing for an empty row exactly one
    sees itself as the oldest. None when the write joined a standing row or
    belongs to no group.
    """
    # The write and the rule its parse names.
    row = _waiting_query(session).filter(Write.id == write_id).one_or_none()
    if row is None:
        return None
    write, rule_id = row

    # The row is new when no older write of the same rule waits on it.
    older = (
        _waiting_query(session)
        .filter(
            Write.ledger == write.ledger,
            ParsedTransaction.rule_id == rule_id,
            Write.id < write.id,
        )
        .first()
    )
    return None if older is not None else (rule_id, write.ledger)


def notify_refused(session, write_id: int, sender: str, label: str) -> None:
    """Send the one notification of a rule's refusal row, if this write opened it.

    ``label`` is the ledger's owner-facing name. The notification names the
    rule number, the sender and the ledger; never SMS text, amounts, payees
    or account names.
    """
    opened = starts_row(session, write_id)
    if opened is None:
        return
    rule_id, ledger_name = opened
    notify.event_no_account(sender, rule_id, label, keys.no_account_key(ledger_name, rule_id))
