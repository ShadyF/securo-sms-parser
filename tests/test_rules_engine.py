"""Rule engine contract: first match wins, named-group mapping, year rule.

Amounts are written exactly as captured (issue #11 decision); two-digit
years mean 2000+YY. Pure functions on transient rule rows — no database.
"""

from datetime import datetime, timezone

from app.models import Rule
from app.rules_engine import find_transaction

# Synthetic SMS shapes; the repo is public, never real bank text.
BODY = "Your card ending 1234 was charged for USD 500.00 at CAFE on 15-06-26"
REGEX = r"charged for (?P<currency>\w{3}) (?P<amount>[\d.]+) at (?P<payee>.+) on (?P<day>\d{2})-(?P<month>\d{2})-(?P<year>\d{2,4})"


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

    txn = find_transaction([second, first], BODY)

    assert txn.account_id == "acct-1"
    assert txn.payee == "CAFE"
    # No description group: the payee is the fallback label.
    assert txn.description == "CAFE"
    assert txn.date == "2026-06-15"
    assert txn.currency == "USD"
    # The amount is written exactly as captured.
    assert txn.amount == 500.0


def test_description_group_is_mapped():
    regex = r"(?P<description>purchase at (?P<payee>.+)) of (?P<amount>[\d.]+) on (?P<day>\d{2})/(?P<month>\d{2})/(?P<year>\d{4})"
    txn = find_transaction([rule(1, regex=regex)], "purchase at SHOP of 12.50 on 01/02/2024")

    assert txn.description == "purchase at SHOP"
    assert txn.payee == "SHOP"
    assert txn.date == "2024-02-01"


def test_two_digit_year_means_2000_plus():
    # "26" means 2026 regardless of the receive date.
    txn = find_transaction([rule(1)], BODY)
    assert txn.date == "2026-06-15"

    # "25" means 2025 even when received in 2026.
    txn = find_transaction([rule(1)], BODY.replace("15-06-26", "01-01-25"))
    assert txn.date == "2025-01-01"


def test_four_digit_year_used_as_is():
    txn = find_transaction([rule(1)], BODY.replace("15-06-26", "15-06-1999"))

    assert txn.date == "1999-06-15"


def test_currency_is_carried_without_fee():
    # The currency rides along exactly as captured; no fee is applied.
    txn = find_transaction([rule(1)], BODY)

    assert txn.amount == 500.0
    assert txn.currency == "USD"


def test_rule_without_amount_group_is_skipped():
    # A regex that matches but extracts no amount does not produce a transaction.
    regex = r"charged for (?P<currency>\w{3})"
    txn = find_transaction([rule(1, regex=regex)], BODY)

    assert txn is None


def test_rule_without_description_source_is_skipped():
    # No description and no payee: Securo requires a description, so the
    # rule cannot produce a transaction.
    regex = r"charged (?P<amount>[\d.]+) on (?P<day>\d{2})-(?P<month>\d{2})-(?P<year>\d{2})"
    txn = find_transaction([rule(1, regex=regex)], "charged 500 on 15-06-26")

    assert txn is None


def test_rule_with_unbuildable_date_is_skipped_for_later_rules():
    # The first rule matches but has no date groups; the next usable rule wins.
    broken = rule(1, regex=r"charged for (?P<currency>\w{3}) (?P<amount>[\d.]+) at (?P<payee>.+)")
    usable = rule(2)

    txn = find_transaction([broken, usable], BODY)

    assert txn is not None
    assert txn.date == "2026-06-15"


def test_no_rules_no_transaction():
    assert find_transaction([], BODY) is None


def test_category_id_rides_on_the_transaction():
    # The rule's optional Securo category reaches the write path (#18).
    txn = find_transaction([rule(1, category_id="cat-1")], BODY)
    assert txn.category_id == "cat-1"
    # A rule without a category writes without one.
    assert find_transaction([rule(1)], BODY).category_id is None