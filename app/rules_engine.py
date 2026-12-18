"""Rule engine: first match wins over the sender's ordered rules.

Named groups per spec #11 drive the mapping: currency, amount, day/month/year,
payee_name/payee, notes. The engine is pure: rules in, transaction out.
"""

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Optional, Sequence

# The spec names the two-digit-year mechanism but not the window size. One year
# each side of the receive year covers real bank alerts (same-day messages plus
# the year-boundary edge). Window size is flagged in the #13 report.
YEAR_WINDOW = 1


@dataclass
class Transaction:
    """The parsed transaction shape handed to the write job."""

    account_id: str
    type: str
    date: str  # YYYY-MM-DD
    amount: float  # signed; FX fee already added
    currency: Optional[str]
    payee: Optional[str]
    notes: Optional[str]


def _resolve_year(group: str, received_at: datetime) -> int:
    """Two-digit years resolve to the nearest year within the window."""
    candidates = range(received_at.year - YEAR_WINDOW, received_at.year + YEAR_WINDOW + 1)
    if len(group) == 4:
        return int(group)
    two_digit = int(group)
    for candidate in candidates:
        if candidate % 100 == two_digit:
            return candidate
    # No exact match in the window: nearest candidate by two-digit distance.
    return min(candidates, key=lambda year: abs(year % 100 - two_digit))


def _build_date(groups: dict, received_at: datetime) -> Optional[str]:
    day, month, year = groups.get("day"), groups.get("month"), groups.get("year")
    if not (day and month and year):
        return None
    try:
        built = datetime(_resolve_year(year, received_at), int(month), int(day))
    except ValueError:
        # Impossible calendar date (e.g. 31 February): the rule cannot produce
        # a transaction, so the next rule gets a chance.
        return None
    return built.strftime("%Y-%m-%d")


def find_transaction(
    rules: Sequence, body: str, received_at: datetime
) -> Optional[Transaction]:
    """First match wins; rules are considered in position order.

    A rule that matches but cannot yield a transaction (no amount group,
    unbuildable date) is skipped and the next rule is tried.
    """
    for rule in sorted(rules, key=lambda item: item.position):
        match = re.search(rule.regex, body, re.IGNORECASE)
        if match is None:
            continue
        groups = match.groupdict()

        amount_raw = groups.get("amount")
        if not amount_raw:
            continue
        date = _build_date(groups, received_at)
        if date is None:
            continue

        amount = float(amount_raw.replace(",", ""))
        # FX fee mirrors the old proxy formula: amount * (1 + factor). The old
        # proxy treats fx_fee_percent as a factor (0.1 = 10%) despite the name.
        # The fee is added to the written amount; account_currency is
        # informational only, so the fee applies whenever it is set.
        fee = float(rule.fx_fee_percent) if rule.fx_fee_percent is not None else 0.0
        written = amount * (1 + fee)
        signed = -written if rule.type == "outflow" else written

        currency = groups.get("currency")
        notes = groups.get("notes")
        if currency and rule.fx_fee_percent is not None:
            # Securo's FX convention: notes carry the original amount+currency.
            suffix = f"{amount:.2f} {currency}"
            notes = f"{notes} - {suffix}" if notes else suffix

        payee = groups.get("payee_name") or groups.get("payee")
        return Transaction(
            account_id=rule.account_id,
            type=rule.type,
            date=date,
            amount=signed,
            currency=currency,
            payee=payee,
            notes=notes,
        )
    return None