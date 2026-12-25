"""Approval service contract (#18): approve makes the rule live and re-runs;
reject records and is final. Pure service tests on transient-free rows; no
Securo endpoint is contacted. Since #21 rules carry no category: approval
hands the re-run messages to the parse job, which picks each SMS's category.

Synthetic senders and regexes only; the repo is public.
"""

import pytest

import app.pipeline.approval as approval
from app.models import LlmParse, Message, Rule, Suggestion, Write
from app.rules.admin import RuleError

SENDER = "ALERTS-BANK"
REGEX = r"charged (?P<amount>[\d.]+) (?P<currency>\w{3}) at (?P<payee>.+) on (?P<day>\d{2})-(?P<month>\d{2})-(?P<year>\d{2,4})"
BODY = "Card 1234 charged 500.00 USD at CAFE on 15-06-26"
NESTED = r"charged (?P<amount>(\d+,?)+)"


@pytest.fixture(autouse=True)
def _securo_active(monkeypatch):
    # Approval fills the active ledger's account: with only Securo's keys
    # set, Securo is the active ledger these tests approve for.
    monkeypatch.setenv("SECURO_MCP_URL", "http://stub/mcp")
    monkeypatch.setenv("SECURO_MCP_TOKEN", "t")
    monkeypatch.delenv("SURE_API_URL", raising=False)
    monkeypatch.delenv("SURE_API_KEY", raising=False)


def seed(
    session,
    *,
    sender=SENDER,
    body=BODY,
    regex=REGEX,
    suggested_category="",
    proposed_category=None,
    verdict="new",
    status="pending",
):
    """One message with its parse row and suggestion; returns the suggestion."""
    message = Message(sender=sender, body=body, status="suggestion")
    session.add(message)
    session.flush()
    parsed = {"proposed_regex": regex, "verdict": verdict}
    if proposed_category is not None:
        parsed["proposed_category"] = proposed_category
    parse = LlmParse(message_id=message.id, provider="openrouter", parsed=parsed)
    session.add(parse)
    session.flush()
    suggestion = Suggestion(
        parse_id=parse.id,
        proposed_regex=regex,
        suggested_account_id=None,
        suggested_type="outflow",
        suggested_category=suggested_category,
        verdict=verdict,
        status=status,
    )
    session.add(suggestion)
    session.commit()
    return suggestion, message


def approve(session, suggestion, **overrides):
    fields = dict(
        account_id="acct-1",
        regex=REGEX,
        rule_type="outflow",
    )
    fields.update(overrides)
    return approval.approve_suggestion(session, suggestion.id, **fields)


def test_approve_creates_the_rule_at_the_end_with_the_picks(db_session):
    suggestion, message = seed(db_session)
    db_session.add(Rule(sender=SENDER, position=1, regex=REGEX, type="outflow", securo_account_id="acct-1"))
    db_session.commit()

    result = approve(db_session, suggestion)

    rule = db_session.query(Rule).filter(Rule.sender == SENDER).order_by(Rule.position).all()[-1]
    assert (rule.regex, rule.type, rule.securo_account_id, rule.securo_to_account_id) == (
        REGEX,
        "outflow",
        "acct-1",
        None,
    )
    assert rule.position == 2  # appends at the end of the sender's order
    assert result["rerun"] == [message.id]
    assert result["rule_position"] == 2
    assert suggestion.status == "approved" and suggestion.decided_at is not None
    # The parse job writes it later; approval stores no write row (#21).
    assert message.status == "accepted"
    assert db_session.query(Write).count() == 0


def test_approve_reruns_matching_unparsed_and_closes_their_suggestions(db_session):
    suggestion, message = seed(db_session)

    # One unparsed message the new rule matches, with an open suggestion.
    match = Message(sender=SENDER, body=BODY.replace("CAFE", "KIOSK"), status="unparsed")
    db_session.add(match)
    db_session.flush()
    match_parse = LlmParse(message_id=match.id, parsed={})
    db_session.add(match_parse)
    db_session.flush()
    closed = Suggestion(
        parse_id=match_parse.id,
        proposed_regex=REGEX,
        suggested_type="outflow",
        status="pending",
    )
    # One unparsed message that does not match, and one suggestion from
    # another sender: both stay untouched.
    no_match = Message(sender=SENDER, body="unrelated alert", status="unparsed")
    other_sender = Message(sender="OTHER", body=BODY, status="suggestion")
    db_session.add_all([closed, no_match, other_sender])
    db_session.commit()

    result = approve(db_session, suggestion)

    assert sorted(result["rerun"]) == sorted([message.id, match.id])
    assert match.status == "accepted"
    assert closed.status == "superseded" and closed.decided_at is not None
    assert no_match.status == "unparsed"
    assert other_sender.status == "suggestion"


def test_approve_rejects_a_failing_regex_with_the_shared_validator(db_session):
    suggestion, _ = seed(db_session)

    with pytest.raises(RuleError) as exc:
        approve(db_session, suggestion, regex=NESTED)

    assert "Nested quantifiers" in str(exc.value)
    assert suggestion.status == "pending"
    assert db_session.query(Rule).count() == 0


def test_approve_requires_an_account(db_session):
    suggestion, _ = seed(db_session)

    with pytest.raises(RuleError) as exc:
        approve(db_session, suggestion, account_id="")

    assert "account" in str(exc.value).lower()


def test_approve_stores_a_transfer_destination(db_session):
    suggestion, _ = seed(db_session)

    approve(db_session, suggestion, to_account_id="acct-2")

    rule = db_session.query(Rule).one()
    assert rule.securo_to_account_id == "acct-2"
    assert rule.is_transfer is True


def test_approve_refuses_a_transfer_to_the_same_account(db_session):
    suggestion, _ = seed(db_session)

    with pytest.raises(RuleError):
        approve(db_session, suggestion, to_account_id="acct-1")

    assert db_session.query(Rule).count() == 0


def test_approve_is_a_noop_once_decided(db_session):
    suggestion, _ = seed(db_session, status="rejected")

    assert approve(db_session, suggestion) is None
    assert db_session.query(Rule).count() == 0


def test_reject_records_the_decision_and_is_final(db_session):
    suggestion, message = seed(db_session)

    approval.reject_suggestion(db_session, suggestion.id)

    assert suggestion.status == "rejected" and suggestion.decided_at is not None
    assert message.status == "rejected"

    # A second decision changes nothing.
    assert approval.reject_suggestion(db_session, suggestion.id) is None
    assert approval.approve_suggestion(
        db_session, suggestion.id, account_id="acct-1", regex=REGEX, rule_type="outflow"
    ) is None
