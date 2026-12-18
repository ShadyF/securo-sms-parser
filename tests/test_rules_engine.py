"""Rule engine contract: first match wins, named-group mapping, date window, FX fee.

Pure functions on transient rule rows — no database involved.
"""

from datetime import datetime, timezone

from app.rules_engine import find_transaction
from app.models import Rule

# Synthetic SMS shapes; the repo is public, never real bank text.
BODY = "Your card ending 1234 was charged for USD 500.00 at CAFE on 15-06-26"
REGEX = r"charged for (?P<currency>\w{3}) (?P<amount>[\d.]+) at (?P<payee_name>.+) on (?P<day>\d{2})-(?P<month>\d{2})-(?P<year>\d{2,4})"


def rule(position: int, regex: str = REGEX, **overrides) -> Rule:
    fields = dict(
        sender="ALERTS-BANK",
        position=position,
        regex=regex,
        type="outflow",
        account_id="acct-1",
    )
    fields.update(overrides)
    return Rule(**fields)


RECEIVED = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)


def test_first_match_wins_by_position():
    # Both rules match the body; the lower position must take it.
    second = rule(2, account_id="acct-2")
    first = rule(1)

    txn = find_transaction([second, first], BODY, RECEIVED)

    assert txn.account_id == "acct-1"
    assert txn.payee == "CAFE"
    assert txn.date == "2026-06-15"
    assert txn.currency == "USD"
    # Outflow is written as a negative amount.
    assert txn.amount == -500.0


def test_payee_group_alternative_is_mapped():
    # payee is an accepted alternative group name for the payee.
    regex = r"payment to (?P<payee>.+) of (?P<amount>[\d.]+) on (?P<day>\d{2})/(?P<month>\d{2})/(?P<year>\d{4})"
    txn = find_transaction([rule(1, regex=regex)], "payment to SHOP of 12.50 on 01/02/2024", RECEIVED)

    assert txn.payee == "SHOP"
    assert txn.date == "2024-02-01"


def test_inflow_is_positive():
    regex = r"received (?P<amount>[\d.]+) on (?P<day>\d{2})-(?P<month>\d{2})-(?P<year>\d{4})"
    txn = find_transaction([rule(1, regex=regex, type="inflow")], "received 75 on 03-04-2024", RECEIVED)

    assert txn.amount == 75.0


def test_two_digit_year_resolves_within_window():
    # Year 26 received in 2026 resolves to 2026; the window spans one year each side.
    txn = find_transaction([rule(1)], BODY, RECEIVED)
    assert txn.date == "2026-06-15"

    # A year just outside the receive year still resolves inside the window.
    january = datetime(2026, 1, 5, tzinfo=timezone.utc)
    txn = find_transaction([rule(1)], BODY.replace("15-06-26", "01-01-25"), january)
    assert txn.date == "2025-01-01"


def test_four_digit_year_used_as_is():
    txn = find_transaction([rule(1)], BODY.replace("15-06-26", "15-06-1999"), RECEIVED)

    assert txn.date == "1999-06-15"


def test_fx_fee_is_added_to_written_amount_and_notes_carry_original():
    # Mirrors the old proxy formula: amount * (1 + fx_fee_percent), factor semantics.
    txn = find_transaction([rule(1, fx_fee_percent=0.1)], BODY, RECEIVED)

    assert txn.amount == -550.0
    # Notes carry the original currency and amount, appended to any notes group.
    assert "500.00 USD" in txn.notes


def test_notes_group_is_kept_with_fx_suffix():
    regex = r"charged (?P<amount>[\d.]+) note (?P<notes>\w+) on (?P<day>\d{2})-(?P<month>\d{2})-(?P<year>\d{2}) fx (?P<currency>\w{3})"
    txn = find_transaction([rule(1, regex=regex, fx_fee_percent=0.05)], "charged 100 note TRIP on 01-01-26 fx EUR", RECEIVED)

    assert txn.amount == -105.0
    assert txn.notes == "TRIP - 100.00 EUR"


def test_rule_without_amount_group_is_skipped():
    # A regex that matches but extracts no amount does not produce a transaction.
    regex = r"charged for (?P<currency>\w{3})"
    txn = find_transaction([rule(1, regex=regex)], BODY, RECEIVED)

    assert txn is None


def test_rule_with_unbuildable_date_is_skipped_for_later_rules():
    # The first rule matches but has no date groups; the next usable rule wins.
    broken = rule(1, regex=r"charged for (?P<currency>\w{3}) (?P<amount>[\d.]+)")
    usable = rule(2)

    txn = find_transaction([broken, usable], BODY, RECEIVED)

    assert txn is not None
    assert txn.date == "2026-06-15"


def test_no_rules_no_transaction():
    assert find_transaction([], BODY, RECEIVED) is None