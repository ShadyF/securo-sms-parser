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

    def __init__(self, message: str, hint: str | None = None, field: str = "regex"):
        super().__init__(message)
        # An optional one-line fix hint the error box shows under the message.
        self.hint = hint
        # The form part at fault, "regex" or "accounts", so the editor marks it.
        self.field = field


# The owner-facing ledger names the refusals quote, by ledger key
# (app.ledger.LEDGERS); spelled out so the service needs no ledger import.
LEDGER_LABELS = {"securo": "Securo", "sure": "Sure"}


def create_rule(
    session: Session,
    *,
    sender: str,
    regex: str,
    rule_type: str,
    account_id: str = "",
    to_account_id: str = "",
    accounts: dict[str, tuple[str, str]] | None = None,
    is_transfer: bool | None = None,
) -> Rule:
    """Add a rule at the end of its sender's order.

    ``accounts`` maps a ledger key to its (account, destination) picks; a
    ledger left out gets no account. Callers that edit Securo only pass
    ``account_id`` / ``to_account_id`` instead, and a destination then makes
    the rule a transfer (#21).
    """
    sender = sender.strip()
    accounts, is_transfer = _picks(accounts, account_id, to_account_id, is_transfer)

    # Reject invalid input before it can reach the table.
    _validate_inputs(sender, regex, rule_type)
    _validate_accounts(accounts, is_transfer)

    # Build the row with every ledger's picks; ledgers left out stay empty.
    rule = Rule(
        sender=sender,
        position=_next_position(session, sender),
        regex=regex,
        type=rule_type,
    )
    _apply_accounts(rule, accounts, is_transfer)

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
    rule_type: str,
    accounts: dict[str, tuple[str, str]],
    is_transfer: bool,
) -> Rule:
    """Update a rule's fields; its position within the sender stays put.

    Only the ledgers in ``accounts`` change; a ledger left out keeps its
    stored picks, so a form that cannot show a ledger never clears it.
    """
    sender = sender.strip()

    # Reject invalid input before touching the stored row.
    _validate_inputs(sender, regex, rule_type)
    _validate_accounts(accounts, is_transfer)
    rule = session.get(Rule, rule_id)
    if rule is None:
        raise RuleError("Rule not found.")

    # A ledger left out keeps its picks, but the transfer flag is the whole
    # rule's: turning a plain rule into a transfer would leave such a ledger
    # with an account and no destination, so no account at all (GLOSSARY:
    # Transfer rule), with no picker to fix it.
    if is_transfer:
        for name in LEDGER_LABELS.keys() - accounts.keys():
            if getattr(rule, f"{name}_account_id") and not getattr(rule, f"{name}_to_account_id"):
                label = LEDGER_LABELS[name]
                raise RuleError(
                    f"{label} has an account but no destination, and no key set to pick one. "
                    f"Untick Transfer, or set {label}'s key first.",
                    field="accounts",
                )

    # Positions are unique per sender, so a sender change re-appends the rule
    # at the end of the new sender's order.
    if rule.sender != sender:
        rule.position = _next_position(session, sender)
    rule.sender = sender
    rule.regex = regex
    rule.type = rule_type

    # Write the edited ledgers' picks and the transfer flag together.
    _apply_accounts(rule, accounts, is_transfer)
    session.flush()
    return rule


def _picks(
    accounts: dict[str, tuple[str, str]] | None,
    account_id: str,
    to_account_id: str,
    is_transfer: bool | None,
) -> tuple[dict[str, tuple[str, str]], bool]:
    """The per-ledger picks and transfer flag from either calling style."""
    # The Securo-only style: the destination alone says "transfer".
    if accounts is None:
        accounts = {"securo": (account_id, to_account_id)}
    if is_transfer is None:
        is_transfer = any(dest for _account, dest in accounts.values())
    return accounts, is_transfer


def _validate_accounts(accounts: dict[str, tuple[str, str]], is_transfer: bool) -> None:
    """Each ledger's picks make sense, and at least one ledger has an account.

    Every account is optional on its own (#24), but a rule with no account
    anywhere could never be written (#26). A transfer needs both accounts
    for a ledger, or neither, and they must differ.
    """
    # Walk every edited ledger; remember whether any of them can be written.
    usable = False
    for name, (account, destination) in accounts.items():
        label = LEDGER_LABELS[name]

        # A plain rule needs only the account; its destination is ignored.
        if not is_transfer:
            usable = usable or bool(account)
            continue

        # A transfer half filled in for a ledger would silently have no
        # account there (GLOSSARY: Transfer rule): refuse it instead.
        if bool(account) != bool(destination):
            raise RuleError(
                f"A transfer needs both a {label} account and a {label} destination, "
                f"or neither.",
                field="accounts",
            )
        if account and account == destination:
            raise RuleError(
                f"A transfer needs a {label} destination other than the {label} account.",
                field="accounts",
            )
        usable = usable or bool(account)

    # The "no account" option everywhere must not add up to an unwritable rule.
    if not usable:
        raise RuleError(
            "Pick an account for at least one ledger."
            if not is_transfer
            else "Pick an account and a destination for at least one ledger.",
            field="accounts",
        )


def _apply_accounts(rule: Rule, accounts: dict[str, tuple[str, str]], is_transfer: bool) -> None:
    """Store the picks; a plain rule keeps no destination in the edited ledgers."""
    rule.is_transfer = is_transfer

    # Each edited ledger's account, and its destination only for a transfer.
    for name, (account, destination) in accounts.items():
        setattr(rule, f"{name}_account_id", account or None)
        setattr(rule, f"{name}_to_account_id", (destination or None) if is_transfer else None)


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


def _validate_inputs(sender: str, regex: str, rule_type: str) -> None:
    if not sender.strip():
        raise RuleError("Sender is required.")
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