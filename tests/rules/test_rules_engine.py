"""Rule engine contract: first match wins, named-group mapping, year rule.

Amounts are written exactly as captured (issue #11 decision); two-digit
years mean 2000+YY. Pure functions on transient rule rows — no database.
"""

from datetime import datetime, timezone
from decimal import Decimal

from app.models import Rule
from app.rules.engine import evaluate, find_transaction, parse_amount, trial

# Synthetic SMS shapes; the repo is public, never real bank text.
BODY = "Your card ending 1234 was charged for USD 500.00 at CAFE on 15-06-26"
REGEX = r"charged for (?P<currency>\w{3}) (?P<amount>[\d.]+) at (?P<payee>.+) on (?P<day>\d{2})-(?P<month>\d{2})-(?P<year>\d{2,4})"
# The cap rejects this shape before any match runs.
NESTED = r"pay (?P<amount>(\d+,?)+\.\d{2})"


def rule(position: int, regex: str = REGEX, **overrides) -> Rule:
    fields = dict(
        sender="ALERTS-BANK",
        position=position,
        regex=regex,
        type="outflow",
        securo_account_id="acct-1",
    )
    fields.update(overrides)
    return Rule(**fields)


RECEIVED = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)


def test_first_match_wins_by_position():
    # Both rules match the body; the lower position must take it.
    second = rule(2, securo_account_id="acct-2")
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


def test_transfer_destination_rides_on_the_transaction():
    # A transfer rule's destination reaches the write path (#21); the engine
    # never sets a category, the category step does.
    txn = find_transaction([rule(1, securo_to_account_id="acct-2", is_transfer=True)], BODY)
    assert txn.to_account_id == "acct-2"
    assert txn.category_id is None
    assert find_transaction([rule(1)], BODY).to_account_id is None


# --- parse_amount: one helper, Decimal out, None on junk ---


def test_parse_amount_plain_point_decimal():
    assert parse_amount("500.00") == Decimal("500.00")
    assert parse_amount("12") == Decimal("12")


def test_parse_amount_comma_thousands():
    # 1,234.56 reads as a US-style thousands comma.
    assert parse_amount("1,234.56") == Decimal("1234.56")
    assert parse_amount("1,234") == Decimal("1234")


def test_parse_amount_european_comma_decimal():
    # 1.234,56 reads as a European-style thousands dot with a comma decimal.
    assert parse_amount("1.234,56") == Decimal("1234.56")
    assert parse_amount("1,234,56") == Decimal("1234.56")


def test_parse_amount_space_grouping():
    # 1 234,56: spaces group thousands; NBSP counts the same.
    assert parse_amount("1 234,56") == Decimal("1234.56")
    assert parse_amount("1\u00a0234,56") == Decimal("1234.56")
    assert parse_amount("1 234.56") == Decimal("1234.56")


def test_parse_amount_strips_currency_letters():
    # A capture that carries a currency code or letters parses the digits.
    assert parse_amount("EGP 12") == Decimal("12")
    assert parse_amount("USD 500.00") == Decimal("500.00")
    # Direction comes from the rule type, never the text (#12).
    assert parse_amount("-42.00") == Decimal("42.00")


def test_parse_amount_trailing_separator_is_noise():
    # A trailing dot or comma is not a decimal point (#1).
    assert parse_amount("150.00.") == Decimal("150.00")
    assert parse_amount("150.00,") == Decimal("150.00")


def test_parse_amount_lone_dot_is_decimal_then_rejected():
    # One dot before three digits is a decimal point, not thousands (#2);
    # three decimals exceed Numeric(14,2), so the rule is skipped.
    assert parse_amount("0.075") is None
    assert parse_amount("KWD 1.250") is None


def test_parse_amount_repeated_dots_are_thousands():
    assert parse_amount("1.000.000") == Decimal("1000000")


def test_parse_amount_negative_is_stored_positive():
    assert parse_amount("-150.00") == Decimal("150.00")


def test_parse_amount_junk_is_none():
    assert parse_amount("free") is None
    assert parse_amount("") is None
    assert parse_amount(None) is None


# --- date groups missing: the receive date is the transaction date ---


def test_missing_date_groups_use_the_receive_date():
    # The regex has no day/month/year groups: the receive date stands in.
    regex = r"charged for (?P<currency>\w{3}) (?P<amount>[\d.]+) at (?P<payee>.+)"
    txn = find_transaction(
        [rule(1, regex=regex)], "charged for USD 12.00 at CAFE", received_at=RECEIVED
    )
    assert txn.date == "2026-06-15"


def test_unbuildable_in_body_date_falls_back_to_receive_date():
    # 31 February cannot build; the receive date stands in instead.
    txn = find_transaction(
        [rule(1)], BODY.replace("15-06", "31-02"), received_at=RECEIVED
    )
    assert txn.date == "2026-06-15"


def test_receive_date_is_the_local_calendar_day(monkeypatch):
    # 23:30 UTC is already the next day in Cairo (UTC+3 in June, DST) (#6).
    monkeypatch.setenv("LOCAL_TZ", "Africa/Cairo")
    regex = r"charged for (?P<currency>\w{3}) (?P<amount>[\d.]+) at (?P<payee>.+)"
    received = datetime(2026, 6, 15, 23, 30, tzinfo=timezone.utc)
    txn = find_transaction(
        [rule(1, regex=regex)],
        "charged for USD 12.00 at CAFE",
        received_at=received,
    )
    assert txn.date == "2026-06-16"


def test_receive_date_defaults_to_utc(monkeypatch):
    # Without LOCAL_TZ the receive date is the UTC calendar day.
    monkeypatch.delenv("LOCAL_TZ", raising=False)
    regex = r"charged for (?P<currency>\w{3}) (?P<amount>[\d.]+) at (?P<payee>.+)"
    received = datetime(2026, 6, 15, 23, 30, tzinfo=timezone.utc)
    txn = find_transaction(
        [rule(1, regex=regex)],
        "charged for USD 12.00 at CAFE",
        received_at=received,
    )
    assert txn.date == "2026-06-15"


def test_no_receive_date_and_no_date_groups_skips_the_rule():
    # A rule that cannot build any date and no receive time to borrow: the
    # next rule gets a chance.
    broken = rule(1, regex=r"charged for (?P<currency>\w{3}) (?P<amount>[\d.]+) at (?P<payee>.+)")
    usable = rule(2)
    txn = find_transaction([broken, usable], BODY, received_at=None)
    assert txn is not None
    assert txn.date == "2026-06-15"


# --- evaluate: the shared engine entry point with reasons ---


def test_evaluate_reports_match_and_skip_reasons():
    # The engine returns a reason alongside every outcome; playground and UI
    # read these instead of re-deriving "does the rule match".
    result = evaluate(
        [rule(1, regex=r"charged for (?P<currency>\w{3}) (?P<amount>[\d.]+)")],
        BODY,
        received_at=RECEIVED,
    )
    assert result.reason == "no description or payee"

    result = evaluate(
        [rule(1, regex=r"charged for (?P<currency>\w{3}) (?P<amount>\w+) at (?P<payee>.+)")],
        "charged for USD free at CAFE",
    )
    assert result.reason == "unparseable amount free"

    result = evaluate([], BODY)
    assert result.transaction is None
    assert result.reason == "no rule matched"


# --- trial: one regex tried as if it were a rule, cap first ---


def test_trial_returns_the_transaction_the_regex_would_write():
    result = trial(REGEX, "inflow", "acct-2", BODY, received_at=RECEIVED,
                   to_account_id="acct-3")

    assert result.reason == ""
    txn = result.transaction
    assert txn.type == "inflow"
    assert txn.account_id == "acct-2"
    assert txn.to_account_id == "acct-3"
    assert txn.date == "2026-06-15"
    # A trial is transient: no rule row backs it.
    assert txn.rule_id is None


def test_trial_reports_the_skip_reason_without_a_second_run():
    # The regex matches but the amount capture is not money: the reason comes
    # from the same pass that ran the match.
    result = trial(
        r"charged for (?P<currency>\w{3}) (?P<amount>\w+) at (?P<payee>.+)",
        "outflow", "acct-1", "charged for USD free at CAFE",
    )

    assert result.transaction is None
    assert result.reason == "unparseable amount free"


def test_trial_cap_runs_before_the_regex_touches_the_body():
    # The complexity cap rejects the nested-quantifier shape before any
    # match runs, the same validator every save uses.
    result = trial(NESTED, "outflow", "acct-1", BODY)

    assert result.transaction is None
    assert "Nested quantifiers" in result.reason