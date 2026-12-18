"""Suggestion approval: the decision that makes a proposed rule live (#18).

Approve runs the shared #14 validator on the regex, resolves the category
(an existing pick, or a confirmed new creation via propose_create_category),
creates the rule at the end of the sender's order, and re-runs the
originating SMS plus every other unparsed/suggestion SMS of the sender the
new rule matches — those write to Securo and their pending suggestions close.
Reject records the decision and is final. Nothing here renders; the UI
module calls these and turns the outcome into panels.
"""

from datetime import datetime, timezone
from typing import Optional

from sqlalchemy.orm import Session

import app.config as config
from app.models import LlmParse, Message, Suggestion
from app.regex_validation import validate_regex_with_hint
from app.rules_admin import RULE_TYPES, RuleError, create_rule
from app.rules_engine import find_transaction
from app.securo_mcp import McpClient, McpError

# Messages eligible for the re-run on approval: they match no live rule yet.
RERUN_STATUSES = ("unparsed", "suggestion")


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


def proposed_category_name(parse: Optional[LlmParse]) -> str:
    """The LLM's proposed new category name, empty when one exists or none."""
    if parse is None or not isinstance(parse.parsed, dict):
        return ""
    return parse.parsed.get("proposed_category") or ""


def _create_category(client: McpClient, name: str) -> str:
    """Create the new Securo category; adopt an existing row on a race."""
    try:
        created = client.call_tool("propose_create_category", {"name": name, "apply": True})
    except McpError as exc:
        if exc.payload.get("error") != "duplicate_category_name":
            raise
        # Another caller created it in the meantime: adopt the existing id.
        items = client.call_tool("list_categories", {}).get("items") or []
        existing = next(
            (c for c in items if str(c.get("name", "")).lower() == name.lower()),
            None,
        )
        if existing is None:
            raise
        return str(existing["id"])
    return str(created["id"])


def approve_suggestion(
    session: Session,
    suggestion_id: int,
    *,
    account_id: str,
    regex: str,
    rule_type: str,
    category_id: str = "",
    create_category: bool = False,
    client: Optional[McpClient] = None,
) -> Optional[list[int]]:
    """Make the proposal live and re-run matching messages.

    Returns {"rerun": [message ids whose writes to enqueue, originating
    first], "rule_position": int, "account_id": str}, or None when the
    suggestion is already decided. Raises RuleError on a refusal; the message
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

    # The account is the owner's pick; the LLM only suggests one.
    if not account_id:
        raise RuleError("Pick a Securo account to approve.")
    if rule_type not in RULE_TYPES:
        raise RuleError(f"Type must be one of: {', '.join(RULE_TYPES)}.")

    # The same validator as a manual rule edit: a failing regex is fixed, not
    # merely rejected (#18 decision).
    validation_error, hint = validate_regex_with_hint(regex)
    if validation_error:
        raise RuleError(validation_error, hint)

    # Category: an existing pick, a confirmed new creation, or none. When the
    # LLM proposed a new name, the owner must resolve it one way (#18).
    new_name = proposed_category_name(parse)
    if category_id and create_category:
        raise RuleError("Pick a category or create the new one, not both.")
    if create_category:
        if not new_name:
            raise RuleError("There is no proposed category name to create.")
        if client is None:
            client = McpClient(config.securo_mcp_url(), config.securo_mcp_token())
        category_id = _create_category(client, new_name)
    elif not category_id and new_name:
        raise RuleError("Pick an existing category or confirm creating the new one.")

    # The rule joins at the end of the sender's order (#18 decision).
    rule = create_rule(
        session,
        sender=message.sender,
        regex=regex,
        account_id=account_id,
        rule_type=rule_type,
        category_id=category_id or "",
    )

    suggestion.status = "approved"
    suggestion.decided_at = datetime.now(timezone.utc)
    message.status = "parsed"

    # The originating SMS re-runs through the engine on write; so do the
    # sender's other unparsed/suggestion messages the new rule matches, and
    # their pending suggestions close (#18 decision).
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
        if find_transaction([rule], other.body) is None:
            continue
        closed = _pending_suggestion_for(session, other.id)
        if closed is not None:
            closed.status = "superseded"
            closed.decided_at = suggestion.decided_at
        other.status = "parsed"
        rerun.append(other.id)

    session.flush()
    return {
        "rerun": rerun,
        "rule_position": rule.position,
        "account_id": account_id,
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