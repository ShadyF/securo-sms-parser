"""Rule engine: first match wins over the sender's ordered rules.

Named groups drive the mapping and mirror Securo's create shape
(propose_create_transaction): description, amount, currency, day/month/year,
payee. Amounts are written exactly as captured in the SMS. The engine is
pure: rules in, transaction out.
"""

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Optional, Sequence


@dataclass
class Transaction:
    """The parsed transaction shape handed to the write job."""

    account_id: str
    type: str  # outflow or inflow; the write job maps it to debit/credit
    date: str  # YYYY-MM-DD
    amount: float  # as captured in the SMS
    currency: Optional[str]
    description: str
    payee: Optional[str]
    # The rule's optional Securo category id; sent on every create (#18).
    category_id: Optional[str] = None


def _build_date(groups: dict) -> Optional[str]:
    day, month, year = groups.get("day"), groups.get("month"), groups.get("year")
    if not (day and month and year):
        return None
    try:
        # Two-digit years mean 2000+YY; four-digit years are used as-is.
        resolved_year = 2000 + int(year) if len(year) == 2 else int(year)
        built = datetime(resolved_year, int(month), int(day))
    except ValueError:
        # Impossible calendar date (e.g. 31 February): the rule cannot produce
        # a transaction, so the next rule gets a chance.
        return None
    return built.strftime("%Y-%m-%d")


def find_transaction(rules: Sequence, body: str) -> Optional[Transaction]:
    """First match wins; rules are considered in position order.

    A rule that matches but cannot yield a transaction (no amount, unbuildable
    date, no description source) is skipped and the next rule is tried.
    """
    for rule in sorted(rules, key=lambda item: item.position):
        match = re.search(rule.regex, body, re.IGNORECASE)
        if match is None:
            continue
        groups = match.groupdict()

        amount_raw = groups.get("amount")
        if not amount_raw:
            continue
        date = _build_date(groups)
        if date is None:
            continue

        payee = groups.get("payee")
        # Securo requires a description; the payee is the fallback label.
        description = groups.get("description") or payee
        if not description:
            continue

        return Transaction(
            account_id=rule.account_id,
            type=rule.type,
            date=date,
            amount=float(amount_raw.replace(",", "")),
            currency=groups.get("currency"),
            description=description,
            payee=payee,
            category_id=rule.category_id,
        )
    return None