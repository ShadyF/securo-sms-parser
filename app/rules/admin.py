"""Rule manager service: create, edit, and reorder SMS rules per sender.

Validation on save rejects with clear messages the UI shows verbatim; the
regex check is the shared validator from app.rules.validation (the same one
the suggestion approval reuses). Account liveness is the route's job via
the ledger seam (app.ledger), not this service's.
"""

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import Rule
from app.rules.validation import validate_regex_with_hint

RULE_TYPES = ("outflow", "inflow")


class RuleError(ValueError):
    """A rule input refusal; the message is shown to the user as-is."""

    def __init__(self, message: str, hint: str | None = None):
        super().__init__(message)
        # An optional one-line fix hint the error box shows under the message.
        self.hint = hint


def create_rule(
    session: Session,
    *,
    sender: str,
    regex: str,
    account_id: str,
    rule_type: str,
    to_account_id: str = "",
) -> Rule:
    """Add a rule at the end of its sender's order."""
    sender = sender.strip()
    # Reject invalid input before it can reach the table.
    _validate_inputs(sender, regex, account_id, rule_type)
    _validate_transfer(account_id, to_account_id)
    rule = Rule(
        sender=sender,
        position=_next_position(session, sender),
        regex=regex,
        type=rule_type,
        securo_account_id=account_id,
        # A destination account makes the rule a transfer (#21).
        securo_to_account_id=to_account_id or None,
        is_transfer=bool(to_account_id),
    )
    # Flush so the row id exists and the order is written before the caller renders.
    session.add(rule)
    session.flush()
    return rule


def edit_rule(
    session: Session,
    rule_id: int,
    *,
    sender: str,
    regex: str,
    account_id: str,
    rule_type: str,
    to_account_id: str = "",
) -> Rule:
    """Update a rule's fields; its position within the sender stays put."""
    sender = sender.strip()
    _validate_inputs(sender, regex, account_id, rule_type)
    _validate_transfer(account_id, to_account_id)
    rule = session.get(Rule, rule_id)
    if rule is None:
        raise RuleError("Rule not found.")
    # Positions are unique per sender, so a sender change re-appends the rule
    # at the end of the new sender's order.
    if rule.sender != sender:
        rule.position = _next_position(session, sender)
    rule.sender = sender
    rule.regex = regex
    # The form edits Securo's accounts only; Sure's stay as they are.
    rule.securo_account_id = account_id
    rule.type = rule_type
    rule.securo_to_account_id = to_account_id or None
    rule.is_transfer = bool(to_account_id)
    session.flush()
    return rule


def _validate_transfer(account_id: str, to_account_id: str) -> None:
    """A transfer moves money between two different accounts."""
    if to_account_id and to_account_id == account_id:
        raise RuleError("A transfer needs a destination account other than the rule's account.")


def move_rule(session: Session, rule_id: int, direction: str) -> Rule:
    """Swap a rule with its sender-neighbour; at an edge it stays."""
    if direction not in ("up", "down"):
        raise RuleError(f"Direction must be 'up' or 'down', got '{direction}'.")
    rule = session.get(Rule, rule_id)
    if rule is None:
        raise RuleError("Rule not found.")
    # The neighbour is the closest rule of the same sender on that side.
    if direction == "up":
        comparison, order = Rule.position < rule.position, Rule.position.desc()
    else:
        comparison, order = Rule.position > rule.position, Rule.position.asc()
    neighbour = session.execute(
        select(Rule)
        .where(Rule.sender == rule.sender, comparison)
        .order_by(order)
        .limit(1)
    ).scalar_one_or_none()
    if neighbour is not None:
        # Three single-row steps through a free slot: the unique
        # (sender, position) index is checked per row, so any direct swap
        # fails whichever order the two rows are written in.
        free = _next_position(session, rule.sender)
        old_rule_pos = rule.position
        old_neighbour_pos = neighbour.position
        rule.position = free
        session.flush()
        neighbour.position = old_rule_pos
        session.flush()
        rule.position = old_neighbour_pos
        session.flush()
    session.flush()
    return rule


def _validate_inputs(sender: str, regex: str, account_id: str, rule_type: str) -> None:
    if not sender.strip():
        raise RuleError("Sender is required.")
    if not account_id:
        raise RuleError("Securo account is required.")
    if rule_type not in RULE_TYPES:
        raise RuleError(f"Type must be one of: {', '.join(RULE_TYPES)}.")
    message, hint = validate_regex_with_hint(regex)
    if message:
        raise RuleError(message, hint)


def _next_position(session: Session, sender: str) -> int:
    max_position = session.execute(
        select(func.max(Rule.position)).where(Rule.sender == sender)
    ).scalar_one()
    return (max_position or 0) + 1