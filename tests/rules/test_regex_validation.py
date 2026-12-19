"""Regex validation on save: the one validator the rule manager (#14) and the
suggestion approval (#17/#18) reuse. Pure function, no database involved."""

from app.rules.validation import validate_regex, validate_regex_with_hint

# Synthetic SMS shapes; the repo is public, never real bank text.
# Group names mirror the Securo-shaped set the engine reads (engine.py).
VALID = r"charged for (?P<currency>\w{3}) (?P<amount>[\d.]+) at (?P<payee>.+)"


def test_valid_rule_regex_passes():
    assert validate_regex(VALID) is None


def test_invalid_regex_is_rejected_with_clear_error():
    error = validate_regex(r"(unclosed")

    assert error is not None
    assert "invalid" in error.lower()


def test_oversized_regex_is_rejected_with_clear_error():
    error = validate_regex("a" * 501)

    assert error is not None
    assert "500" in error


def test_nested_quantifier_is_rejected():
    # (a+)+ is the classic catastrophic-backtracking shape.
    error = validate_regex(r"(a+)+b")

    assert error is not None
    assert "nested quantifier" in error.lower()


def test_nested_quantifier_carries_fix_hint():
    _, hint = validate_regex_with_hint(r"(a+)+b")

    assert hint is not None
    assert "repeat" in hint


def test_quantifier_on_group_without_inner_quantifier_passes():
    # The cap tests need the mapping groups too: a pattern without them is
    # refused by the group check, not by the cap.
    assert validate_regex(r"(?P<description>d)(?P<amount>a)(ab)+") is None
    assert validate_regex(r"(?P<description>d)(?P<amount>a)(a|b){2,3}") is None


def test_quantifier_characters_inside_class_or_escaped_are_literals():
    assert validate_regex(r"(?P<description>d)(?P<amount>a)([a+])+") is None
    assert validate_regex(r"(?P<description>d)(?P<amount>a)(\*)+") is None


def test_group_prefix_question_mark_is_not_a_quantifier():
    # (?i:...) and (?:...) are group prefixes, so a following quantifier is fine.
    assert validate_regex(r"(?P<description>d)(?P<amount>a)(?i:ab)+") is None
    assert validate_regex(r"(?P<description>d)(?P<amount>a)(?:ab)+") is None


def test_regex_without_the_mapping_groups_is_refused():
    # The engine mapping needs an amount and a description-or-payee source;
    # a regex without them can never produce a transaction.
    error = validate_regex(r"(?P<description>d) charged")
    assert error is not None
    assert "amount" in error
    error = validate_regex(r"(?P<amount>1) charged")
    assert error is not None
    assert "description" in error


def test_too_many_capture_groups_is_rejected():
    # 13 nested-free capture groups; the cap is 12.
    regex = "(a)" * 13

    error = validate_regex(regex)

    assert error is not None
    assert "12" in error