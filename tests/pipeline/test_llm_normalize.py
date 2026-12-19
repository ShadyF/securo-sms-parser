"""LLM answer normalization: the pure function the job and the playground share.

Table-driven cases pin the kind/verdict whitelists, the refund sign flip, and
the name-to-id mapping against Securo's live lists; no provider, no database.
"""

import math

from app.pipeline.llm import normalize_answer, rule_type_for

# Synthetic; the repo is public, never real account names, ids, or SMS text.
ACCOUNTS = [
    {"id": "acct-1", "name": "Everyday Card"},
    {"id": "acct-2", "name": "Savings"},
]
CATEGORIES = [{"id": "cat-1", "name": "Groceries"}]

BASE = {
    "verdict": "new",
    "kind": "outflow",
    "amount": 42.5,
    "currency": "AED",
    "category": "Groceries",
    "account": "Everyday Card",
    "proposed_regex": r"pay (?P<amount>[\d.]+)",
}


def answer(**over):
    """One contract-shaped answer; the case overrides what it tests."""
    payload = dict(BASE)
    payload.update(over)
    return payload


def test_answer_maps_names_to_live_ids():
    fields = normalize_answer(answer(), ACCOUNTS, CATEGORIES)

    assert fields["kind"] == "outflow"
    assert fields["verdict"] == "new"
    assert fields["account_id"] == "acct-1"
    assert fields["category"] == "Groceries"
    assert fields["category_id"] == "cat-1"
    assert fields["proposed_regex"] == BASE["proposed_regex"]
    assert fields["amount"] == 42.5


def test_refund_flips_a_positive_amount():
    # The write is money in: a positive refund answer cannot stay positive (#15).
    fields = normalize_answer(answer(kind="refund", amount=30.0), ACCOUNTS, CATEGORIES)

    assert fields["amount"] == -30.0
    assert fields["kind"] == "refund"


def test_refund_keeps_a_negative_or_junk_amount():
    kept = normalize_answer(answer(kind="refund", amount=-5.0), ACCOUNTS, CATEGORIES)
    junk = normalize_answer(answer(kind="refund", amount="free"), ACCOUNTS, CATEGORIES)
    missing = normalize_answer(answer(kind="refund", amount=None), ACCOUNTS, CATEGORIES)

    assert kept["amount"] == -5.0
    assert junk["amount"] == "free"
    assert missing["amount"] is None


def test_unknown_kind_and_verdict_are_none():
    fields = normalize_answer(answer(kind="transfer", verdict="weird"), ACCOUNTS, CATEGORIES)

    assert fields["kind"] is None
    assert fields["verdict"] is None


def test_unmatched_names_map_to_no_id():
    fields = normalize_answer(
        answer(account="Not in list", category="Not a category"), ACCOUNTS, CATEGORIES
    )

    assert fields["account_id"] is None
    assert fields["category"] == ""
    # One empty value for both ids: None means no id.
    assert fields["category_id"] is None


def test_refund_amount_nan_and_infinity_do_not_raise():
    # NaN and Infinity would raise on a comparison; the finiteness guard
    # comes first and the amount passes through unchanged (#Oracle 1).
    nan_fields = normalize_answer(
        answer(kind="refund", amount=float("nan")), ACCOUNTS, CATEGORIES
    )
    inf_fields = normalize_answer(
        answer(kind="refund", amount=float("inf")), ACCOUNTS, CATEGORIES
    )

    assert math.isnan(nan_fields["amount"])
    assert inf_fields["amount"] == float("inf")


def test_missing_regex_is_empty():
    fields = normalize_answer(answer(proposed_regex=None), ACCOUNTS, CATEGORIES)

    assert fields["proposed_regex"] == ""


def test_rule_type_for_is_one_mapping():
    # A refund is money in; a declined notice is not a rule (#17/#18 decisions).
    assert rule_type_for("outflow") == "outflow"
    assert rule_type_for("inflow") == "inflow"
    assert rule_type_for("refund") == "inflow"
    assert rule_type_for("declined") == "outflow"
    assert rule_type_for(None) == "outflow"