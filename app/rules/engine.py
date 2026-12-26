"""Rule engine: first match wins over the sender's ordered rules.

Named groups drive the mapping and mirror Securo's create shape
(propose_create_transaction): description, amount, currency, day/month/year,
payee. Amounts are captured as Decimal; a rule without date groups borrows
the receive date. The engine is pure: rules in, transaction out. Every
caller goes through evaluate(); find_transaction() is its transaction-only
view, and trial() tries one bare regex without a rule row.
"""

import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Optional, Sequence

import app.config as config
from app.models import Rule
from app.rules.validation import validate_regex_with_hint


@dataclass
class Transaction:
    """The parsed transaction plus one ledger's fields, as a write sends it."""

    # The rule's account in the ledger being written; None when the rule
    # has none there (a no-account refusal at write time).
    account_id: Optional[str]
    type: str  # outflow or inflow; the write job maps it to debit/credit
    date: str  # YYYY-MM-DD
    amount: Decimal
    currency: Optional[str]
    description: str
    payee: Optional[str]
    # This SMS's category in that ledger (#21); the category step fills it
    # after the match, so the engine always leaves it empty.
    category_id: Optional[str] = None
    # Where the category step found it (#44); None until that step runs.
    category_source: Optional[str] = None
    # A transfer rule's destination account (#21); None for a plain rule.
    to_account_id: Optional[str] = None
    # The id of the rule that produced it; None for transient preview rules.
    rule_id: Optional[int] = None


@dataclass
class Evaluation:
    """One rule-set result: the transaction, or the reason none was built."""

    transaction: Optional[Transaction]
    reason: str


def parse_amount(raw: Optional[str]) -> Optional[Decimal]:
    """The captured amount as a positive Decimal, or None when it is not money.

    Handles thousands separators (comma, dot, space, NBSP) and the decimal
    separator. Leading and trailing separators are noise and stripped first,
    so "150.00." stays 150.00. A dot is thousands only when it repeats
    (1.000.000) or a comma follows it as the decimal (1.234,56); a lone dot
    is decimal, so 12.50 stays 12.50. A comma alone groups thousands unless
    a 1-2 digit tail makes it decimal (1,234,56): EGP/USD SMS use comma
    grouping, so 1,234 reads as one thousand two hundred thirty-four.
    Amounts with more than two decimal places are None — Numeric(14,2) would
    round them silently, and skipping the rule sends the SMS to the Inbox.
    The sign is dropped: direction comes from the rule type, never the text.
    """
    if not raw:
        return None
    text = re.sub(r"[^\d.,\s-]", "", raw).strip()
    # Trailing and leading separators are not part of the number.
    text = text.strip(".,\u00a0 ").strip().lstrip("-")
    if not text:
        return None

    # Decide which separator is the decimal point, if any.
    seps = [c for c in text if c in ".,\u00a0 "]
    if seps:
        idx = max(text.rfind(c) for c in seps)
        head, tail = text[:idx], text[idx + 1 :]
        if "," in text and "." in text:
            # Both present: the later separator is the decimal point.
            decimal = True
        elif "." in text:
            # A lone dot is decimal; repeated dots group thousands.
            decimal = text.count(".") == 1
        elif "," in text:
            # A comma alone groups thousands unless a short tail follows.
            decimal = bool(re.fullmatch(r"\d{1,2}", tail))
        else:
            # Spaces only: they group thousands.
            decimal = False
        if decimal:
            text = re.sub(r"[.,\u00a0 ]", "", head) + "." + tail
        else:
            text = re.sub(r"[.,\u00a0 ]", "", text)

    try:
        amount = Decimal(text)
    except InvalidOperation:
        return None
    # A third decimal place exceeds Numeric(14,2); skip the rule instead of
    # letting Postgres round it.
    if -amount.as_tuple().exponent > 2:
        return None
    return amount


def _build_date(groups: dict, received_at: Optional[datetime]) -> Optional[str]:
    """The transaction date: in-body groups first, the receive date as fallback.

    Many bank SMS carry no date; the LLM prompt says to use the receive date,
    so a missing (or impossible) group falls back to received_at's local date.
    """
    day, month, year = groups.get("day"), groups.get("month"), groups.get("year")
    if day and month and year:
        try:
            # Two-digit years mean 2000+YY; four-digit years are used as-is.
            resolved_year = 2000 + int(year) if len(year) == 2 else int(year)
            return datetime(resolved_year, int(month), int(day)).strftime("%Y-%m-%d")
        except ValueError:
            # Impossible calendar date (e.g. 31 February): fall through to
            # the receive date rather than killing the transaction.
            pass
    if received_at is not None:
        # The receive date is the owner's local calendar day (#6).
        return received_at.astimezone(config.local_tz()).strftime("%Y-%m-%d")
    return None


# The ledger whose accounts a transaction carries unless the caller names
# one; app.ledger.SECURO holds the same key (that module imports this one).
DEFAULT_LEDGER = "securo"


def _evaluate_rules(
    rules: Sequence, body: str, received_at: Optional[datetime], ledger: str = DEFAULT_LEDGER
) -> Evaluation:
    """First match wins; rules are considered in position order.

    A rule that matches but cannot yield a transaction (no amount, unbuildable
    date, no description source) is skipped and the next rule is tried. The
    reason the first matching rule produced is computed in the same pass that
    ran the match — nothing executes twice.
    """
    skip = ""
    for rule in sorted(rules, key=lambda item: item.position):
        match = re.search(rule.regex, body, re.IGNORECASE)
        if match is None:
            continue
        groups = match.groupdict()
        amount = parse_amount(groups.get("amount"))
        date = _build_date(groups, received_at) if amount is not None else None
        payee = groups.get("payee")
        # Securo requires a description; the payee is the fallback label.
        description = (groups.get("description") or payee) if date is not None else None

        if amount is not None and date is not None and description:
            # The match never depends on accounts: a rule with no account
            # for this ledger still parses, and the write refuses it later.
            account_id, to_account_id = rule.accounts_for(ledger)
            return Evaluation(
                Transaction(
                    account_id=account_id,
                    type=rule.type,
                    date=date,
                    amount=amount,
                    currency=groups.get("currency"),
                    description=description,
                    payee=payee,
                    to_account_id=to_account_id,
                    rule_id=rule.id,
                ),
                "",
            )

        # The first rule that matched but produced nothing sets the report:
        # its skip reason is what the caller hears when no rule writes.
        if not skip:
            skip = _skip_reason(amount, date, description, groups.get("amount"))

    if skip:
        return Evaluation(None, skip)
    return Evaluation(None, "no rule matched")


def _skip_reason(
    amount: Optional[Decimal],
    date: Optional[str],
    description: Optional[str],
    raw_amount: Optional[str],
) -> str:
    """Why the first matching rule produced no transaction: a fixed class.

    The values arrive from the pass that ran the match; this never re-runs
    the regex or the amount parse.
    """
    if amount is None:
        return f"unparseable amount {raw_amount or ''}"
    if date is None:
        return "no date in the SMS and no receive date"
    return "no description or payee"


def evaluate(
    rules: Sequence,
    body: str,
    received_at: Optional[datetime] = None,
    ledger: str = DEFAULT_LEDGER,
) -> Evaluation:
    """The engine entry point: the transaction the rules produce, or a reason.

    received_at is the SMS receive time; rules without date groups fall back
    to its local date. The transaction carries the rule's accounts in
    ``ledger``. Every caller (playground, approval, Inbox preview,
    browser, jobs) goes through here — there is one definition of "the rule
    matches".
    """
    return _evaluate_rules(rules, body, received_at, ledger)


def find_transaction(
    rules: Sequence,
    body: str,
    received_at: Optional[datetime] = None,
    ledger: str = DEFAULT_LEDGER,
) -> Optional[Transaction]:
    """The transaction-only view of evaluate(); None when no rule produces one."""
    return evaluate(rules, body, received_at, ledger).transaction


def trial(
    regex: str,
    rule_type: str,
    account_id: str,
    body: str,
    received_at: Optional[datetime] = None,
    to_account_id: str = "",
) -> Evaluation:
    """One regex tried as if it were a rule: cap first, then the engine.

    Callers that only ask "does this regex produce a transaction for this
    SMS?" use this instead of building a transient rule row. The complexity
    cap runs before the regex touches the body — the same validator every
    save uses — so a failing regex never executes.
    """
    error, _hint = validate_regex_with_hint(regex)
    if error is not None:
        return Evaluation(None, error)
    # The transient rule never reaches a session; it only feeds _evaluate_rules.
    rule = Rule(
        sender="",
        position=0,
        regex=regex,
        type=rule_type,
        securo_account_id=account_id,
        securo_to_account_id=to_account_id or None,
        is_transfer=bool(to_account_id),
    )
    return _evaluate_rules([rule], body, received_at)