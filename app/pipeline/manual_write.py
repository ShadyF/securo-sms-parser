"""Manual and bulk writes from the SMS list (#42, spec §6, decision #27).

The owner writes one SMS, or many ticked SMS, to a chosen ledger. Before
the confirm, plan() sorts every SMS into what the write would do:

- write: a parsed SMS with no write row in that ledger;
- retry: its write there is dead or discarded; the confirm resets it;
- skip: its write there succeeded or is already queued;
- refuse: it can't go to that ledger (not parsed, rule gone, no account,
  no key). A refusal stores nothing (ADR 0001).

The confirm (request) re-plans under the same rules, prepares each row and
returns the message ids to enqueue after the commit. The jobs are ordinary
write jobs, so a failure follows the normal path: retry, dead letter,
Inbox. They are never automatic, so they push no notification except an
auth episode start.
"""

from dataclasses import dataclass
from typing import Iterable, Optional

from sqlalchemy.orm import Session

from app import ledger
from app.models import Message, ParsedTransaction, Rule, Write
from app.pipeline import jobs

WRITE = "write"
RETRY = "retry"
SKIP = "skip"
REFUSE = "refuse"

# The outcomes in the order the preview lists them.
KINDS = (WRITE, RETRY, SKIP, REFUSE)

# Why an SMS in a stage other than parsed can't go to any ledger.
STAGE_REASONS = {
    "accepted": "Not parsed yet",
    "duplicate": "Duplicate: stored, never written",
    "unparsed": "Unparsed: nothing to write",
    "suggestion": "Waits on the LLM suggestion",
    "rejected": "The LLM suggestion was rejected",
    "skipped_declined": "Declined payment: never written",
}

# Owner-facing ledger names for the reasons.
LABELS = {ledger.SECURO: "Securo", ledger.SURE: "Sure"}


@dataclass
class Outcome:
    """What a write would do to one SMS, and why."""

    message_id: int
    kind: str
    reason: str


def no_account_reason(rule: Rule, label: str) -> str:
    """Why a rule's SMS can't go to a ledger it has no account for."""
    what = "account and destination" if rule.is_transfer else "account"
    return f"Rule #{rule.position} ({rule.sender}) has no {label} {what}"


def outcome(
    message: Message,
    parsed: Optional[ParsedTransaction],
    write: Optional[Write],
    rule: Optional[Rule],
    ledger_name: str,
) -> Outcome:
    """What a write to ``ledger_name`` would do to one SMS.

    The write row answers first: written or queued SMS are skipped. Then
    the SMS must be parsed, with its rule still there and holding an
    account for the ledger. A dead or discarded row is a retry; no row is
    a new write.
    """
    label = LABELS[ledger_name]

    # A ledger without its key can take nothing.
    if not ledger.configured(ledger_name):
        return Outcome(message.id, REFUSE, f"{label} has no key set")

    # A written or queued SMS is left alone.
    if write is not None and write.status == "succeeded":
        return Outcome(message.id, SKIP, f"Already in {label}")
    if write is not None and write.status == "pending":
        return Outcome(message.id, SKIP, f"A {label} write is already in progress")

    # Only a parsed SMS with its stored parse has something to write.
    if message.status != "parsed":
        return Outcome(message.id, REFUSE, STAGE_REASONS.get(message.status, "Not parsed"))
    if parsed is None:
        return Outcome(message.id, REFUSE, "No parsed transaction stored")

    # The rule as it is now gives the accounts (ADR 0001).
    if rule is None:
        return Outcome(message.id, REFUSE, "The rule that parsed it is gone")
    if rule.accounts_for(ledger_name)[0] is None:
        return Outcome(message.id, REFUSE, no_account_reason(rule, label))

    # A failed or discarded write goes again; otherwise it is new.
    if write is not None and write.status == "dead":
        return Outcome(message.id, RETRY, f"Retry: the last {label} write failed")
    if write is not None:
        return Outcome(message.id, RETRY, "Retry: discarded from the Inbox")
    return Outcome(message.id, WRITE, f"New in {label}")


def plan(session: Session, message_ids: Iterable[int], ledger_name: str) -> list[Outcome]:
    """What a write to ``ledger_name`` would do to each SMS, in id order.

    Ids that name no stored SMS are dropped.
    """
    ids = sorted(set(message_ids))
    if not ids:
        return []

    # One lookup each for the messages, parses, write rows and rules, a
    # chunk per query so a long tick list stays under the parameter limit.
    messages = {m.id: m for m in _in_chunks(session, Message, Message.id, ids)}
    parses = {
        p.message_id: p
        for p in _in_chunks(session, ParsedTransaction, ParsedTransaction.message_id, ids)
    }
    writes = {
        w.message_id: w
        for w in _in_chunks(session, Write, Write.message_id, ids)
        if w.ledger == ledger_name
    }
    rule_ids = {p.rule_id for p in parses.values() if p.rule_id is not None}
    rules = {r.id: r for r in _in_chunks(session, Rule, Rule.id, sorted(rule_ids))}

    # One outcome per stored SMS.
    return [
        outcome(
            messages[i],
            parses.get(i),
            writes.get(i),
            rules.get(parses[i].rule_id) if i in parses else None,
            ledger_name,
        )
        for i in ids
        if i in messages
    ]


def request(
    session: Session, message_ids: Iterable[int], ledger_name: str
) -> tuple[list[Outcome], list[int]]:
    """Confirm a write: prepare every SMS the plan writes or retries.

    Returns the outcomes as they turned out and the message ids to enqueue
    on ``ledger_name`` once the caller's session committed. A row that
    changed since the plan (written, or queued by another click) turns
    into a skip.
    """
    outcomes = plan(session, message_ids, ledger_name)
    queued = []
    for item in outcomes:
        if item.kind not in (WRITE, RETRY):
            continue

        # Each row is prepared under lock; a lost race is a skip.
        if jobs.request_owner_write(session, item.message_id, ledger_name):
            queued.append(item.message_id)
            continue

        # The skip names what the row turned into: written, or queued.
        status = (
            session.query(Write.status)
            .filter(Write.message_id == item.message_id, Write.ledger == ledger_name)
            .scalar()
        )
        label = LABELS[ledger_name]
        item.kind = SKIP
        item.reason = (
            f"Already in {label}" if status == "succeeded"
            else f"A {label} write is already in progress"
        )
    return outcomes, queued


def enqueue(message_ids: list[int], ledger_name: str) -> None:
    """Put the confirmed writes on the queue: ordinary, owner-started jobs.

    Never automatic, so they push nothing but an auth episode start; each
    may ask the LLM once for a category its payee memory lacked.
    """
    for message_id in message_ids:
        jobs.enqueue_write(message_id, ledger_name, pick_category=True)


def counts(outcomes: list[Outcome]) -> dict[str, int]:
    """How many SMS fall in each outcome."""
    return {kind: sum(1 for o in outcomes if o.kind == kind) for kind in KINDS}


def _in_chunks(session: Session, model, column, ids: list[int], size: int = 500):
    """Rows of ``model`` whose ``column`` is in ``ids``, a chunk per query."""
    for start in range(0, len(ids), size):
        yield from session.query(model).filter(column.in_(ids[start:start + size]))
