"""Suggestion approval: the decision that makes a proposed rule live (#18).

Approve runs the shared #14 validator on the regex, creates the rule at the
end of the sender's order, and re-runs the originating SMS plus every other
unparsed/suggestion SMS of the sender the new rule matches — their pending
suggestions close. The re-run is a fresh parse job per message, so each SMS
gets its own category through the category step (#21) before it writes.
The rule gets an account for the active ledger only, the ledger whose list
the LLM picked from; the other ledger stays "no account" until the owner
fills it in the rule editor (spec §7, #29). Reject records the decision and
is final. Nothing here renders; the UI
module calls these and turns the outcome into panels.
"""

from datetime import datetime, timezone
from typing import Optional, TypedDict

from sqlalchemy.orm import Session

from app import ledger
from app.models import LlmParse, Message, Suggestion
from app.rules.validation import validate_regex_with_hint
from app.rules.admin import RULE_TYPES, RuleError, create_rule
from app.rules.engine import evaluate, trial

# Messages eligible for the re-run on approval: they match no live rule yet.
RERUN_STATUSES = ("unparsed", "suggestion")


class ApprovalResult(TypedDict):
    """What approve_suggestion reports: the re-run ids and the rule's home."""

    rerun: list[int]
    rule_position: int
    account_id: str
    ledger: str


def _pending_suggestion_for(session: Session, message_id: int) -> Optional[Suggestion]:
    """The open suggestion of one message, through its parse row."""
    parse = session.query(LlmParse).filter(LlmParse.message_id == message_id).one_or_none()
    if parse is None:
        return None
    return (
        session.query(Suggestion)
        .filter(Suggestion.parse_id == parse.id, Suggestion.status == "pending")
        .one_or_none()
    )


def approve_suggestion(
    session: Session,
    suggestion_id: int,
    *,
    account_id: str,
    regex: str,
    rule_type: str,
    to_account_id: str = "",
    ledger_name: Optional[str] = None,
) -> Optional[ApprovalResult]:
    """Make the proposal live and re-run matching messages.

    ``account_id`` / ``to_account_id`` are picks from ``ledger_name``'s
    list, the active ledger when not given. Returns {"rerun": [message ids
    whose parse jobs to enqueue, originating first], "rule_position": int,
    "account_id": str, "ledger": str}, or None when the suggestion is
    already decided. Raises RuleError on a refusal; the message
    is shown to the user as-is.
    """
    # The row lock serialises two tabs deciding at once: the loser sees the
    # committed status and returns None instead of racing the unique index.
    suggestion = (
        session.query(Suggestion)
        .filter(Suggestion.id == suggestion_id)
        .with_for_update()
        .one_or_none()
    )
    if suggestion is None:
        raise RuleError("Suggestion not found.")
    if suggestion.status != "pending":
        # A decided suggestion stays decided; the UI shows its outcome.
        return None

    parse = session.get(LlmParse, suggestion.parse_id)
    message = session.get(Message, parse.message_id) if parse else None
    if message is None:
        raise RuleError("Suggestion has no message.")

    # The picks belong to the active ledger unless the caller pinned the
    # ledger its form showed.
    target = ledger_name or ledger.active_ledger(session)
    label = ledger.get(target).label

    # The account is the owner's pick; the LLM only suggests one.
    if not account_id:
        raise RuleError(f"Pick a {label} account to approve.")
    if rule_type not in RULE_TYPES:
        raise RuleError(f"Type must be one of: {', '.join(RULE_TYPES)}.")

    # The same validator as a manual rule edit: a failing regex is fixed, not
    # merely rejected (#18 decision).
    validation_error, hint = validate_regex_with_hint(regex)
    if validation_error:
        raise RuleError(validation_error, hint)

    # The edited regex must produce a transaction for its own SMS (#2): a
    # rule that cannot write the message it was proposed for is refused.
    own = trial(
        regex, rule_type, account_id, message.body,
        received_at=message.received_at,
    ).transaction
    if own is None:
        raise RuleError("The regex does not produce a transaction for this SMS")

    # The rule joins at the end of the sender's order (#18 decision). Only
    # the target ledger gets picks; the other ledger is left out, so it
    # stays "no account".
    rule = create_rule(
        session,
        sender=message.sender,
        regex=regex,
        rule_type=rule_type,
        accounts={target: (account_id, to_account_id)},
        is_transfer=bool(to_account_id),
    )

    suggestion.status = "approved"
    suggestion.decided_at = datetime.now(timezone.utc)
    # The originating SMS re-runs through the parse job: the new rule now
    # matches it, and the category step picks its category (#21).
    message.status = "accepted"

    # The sender's other unparsed/suggestion messages the new rule matches
    # re-run too, and their pending suggestions close (#18 decision).
    rerun = [message.id]
    others = (
        session.query(Message)
        .filter(
            Message.sender == message.sender,
            Message.status.in_(RERUN_STATUSES),
            Message.id != message.id,
        )
        .all()
    )
    for other in others:
        txn = evaluate([rule], other.body, received_at=other.received_at).transaction
        if txn is None:
            continue
        closed = _pending_suggestion_for(session, other.id)
        if closed is not None:
            closed.status = "superseded"
            closed.decided_at = suggestion.decided_at
        other.status = "accepted"
        rerun.append(other.id)

    session.flush()
    return {
        "rerun": rerun,
        "rule_position": rule.position,
        "account_id": account_id,
        "ledger": target,
    }


def reject_suggestion(session: Session, suggestion_id: int) -> Optional[Message]:
    """Record the rejection and mark the message rejected. Final (#18).

    Returns the message, or None when the suggestion is already decided.
    """
    # The same row lock as approve: a decided suggestion stays decided.
    suggestion = (
        session.query(Suggestion)
        .filter(Suggestion.id == suggestion_id)
        .with_for_update()
        .one_or_none()
    )
    if suggestion is None:
        raise RuleError("Suggestion not found.")
    if suggestion.status != "pending":
        return None

    parse = session.get(LlmParse, suggestion.parse_id)
    message = session.get(Message, parse.message_id) if parse else None
    if message is None:
        raise RuleError("Suggestion has no message.")

    suggestion.status = "rejected"
    suggestion.decided_at = datetime.now(timezone.utc)
    message.status = "rejected"
    session.flush()
    return message