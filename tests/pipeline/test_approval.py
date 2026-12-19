"""Approval service contract (#18): approve makes the rule live and re-runs;
reject records and is final. Pure service tests on transient-free rows; the
Securo category creation runs against a fake client, never the real endpoint.

Synthetic senders, regexes, and category names only; the repo is public.
"""

import pytest

import app.pipeline.approval as approval
from app.models import LlmParse, Message, Rule, Suggestion, Write
from app.rules.admin import RuleError
from app.securo.mcp import McpError

SENDER = "ALERTS-BANK"
REGEX = r"charged (?P<amount>[\d.]+) (?P<currency>\w{3}) at (?P<payee>.+) on (?P<day>\d{2})-(?P<month>\d{2})-(?P<year>\d{2,4})"
BODY = "Card 1234 charged 500.00 USD at CAFE on 15-06-26"
NESTED = r"charged (?P<amount>(\d+,?)+)"


class FakeClient:
    """Records call_tool arguments; answers from a per-name result queue.

    A queued Exception is raised, so tests can script MCP failures.
    """

    def __init__(self, results: dict[str, list]):
        self.results = {name: list(items) for name, items in results.items()}
        self.calls: list[tuple[str, dict]] = []

    def call_tool(self, name: str, arguments: dict) -> dict:
        self.calls.append((name, arguments))
        answer = self.results[name].pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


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
        category_id="",
        create_category=False,
    )
    fields.update(overrides)
    return approval.approve_suggestion(session, suggestion.id, **fields)


def test_approve_creates_the_rule_at_the_end_with_the_picks(db_session):
    suggestion, message = seed(db_session)
    db_session.add(Rule(sender=SENDER, position=1, regex=REGEX, type="outflow", account_id="acct-1"))
    db_session.commit()

    result = approve(db_session, suggestion, category_id="cat-1")

    rule = db_session.query(Rule).filter(Rule.sender == SENDER).order_by(Rule.position).all()[-1]
    assert (rule.regex, rule.type, rule.account_id, rule.category_id) == (
        REGEX,
        "outflow",
        "acct-1",
        "cat-1",
    )
    assert rule.position == 2  # appends at the end of the sender's order
    assert result["rerun"] == [message.id]
    assert result["rule_position"] == 2
    assert suggestion.status == "approved" and suggestion.decided_at is not None
    assert message.status == "parsed"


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
    assert match.status == "parsed"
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


def test_approve_creates_the_proposed_category_on_confirm(db_session):
    suggestion, _ = seed(db_session, suggested_category="", proposed_category="Returns")
    client = FakeClient({"propose_create_category": [{"id": "cat-9", "name": "Returns"}]})

    approve(db_session, suggestion, create_category=True, client=client)

    assert client.calls == [
        ("propose_create_category", {"name": "Returns", "apply": True})
    ]
    rule = db_session.query(Rule).one()
    assert rule.category_id == "cat-9"
    # The stored write carries the resolved category, not the empty pick the
    # evaluation started with (#4 repair).
    write = db_session.query(Write).one()
    assert write.txn_category_id == "cat-9"


def test_approve_adopts_an_existing_category_on_a_duplicate_race(db_session):
    suggestion, _ = seed(db_session, suggested_category="", proposed_category="Returns")
    client = FakeClient(
        {
            "propose_create_category": [McpError("dup", {"error": "duplicate_category_name"})],
            "list_categories": [{"items": [{"id": "cat-1", "name": "returns"}]}],
        }
    )
    # The fake raises the queued McpError instance.
    approve(db_session, suggestion, create_category=True, client=client)

    rule = db_session.query(Rule).one()
    assert rule.category_id == "cat-1"


def test_approve_resolves_the_category_choice(db_session):
    suggestion, _ = seed(db_session, suggested_category="", proposed_category="Returns")

    # Neither pick nor confirm: the owner must resolve it.
    with pytest.raises(RuleError):
        approve(db_session, suggestion)
    # Both at once is a contradiction.
    with pytest.raises(RuleError):
        approve(db_session, suggestion, category_id="cat-1", create_category=True)


def test_approve_without_a_proposed_new_category_needs_no_choice(db_session):
    suggestion, _ = seed(db_session, suggested_category="Groceries")

    approve(db_session, suggestion, category_id="cat-1")

    assert db_session.query(Rule).one().category_id == "cat-1"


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

def test_approve_refused_regex_creates_no_category(db_session):
    # The category is created only once the regex is proven: a regex that
    # yields no transaction for the SMS must not leave an orphan in Securo
    # (#Oracle 3). The call log stays empty.
    suggestion, _ = seed(db_session, suggested_category="", proposed_category="Returns")
    client = FakeClient({"propose_create_category": [{"id": "cat-9", "name": "Returns"}]})

    with pytest.raises(RuleError):
        approve(
            db_session, suggestion,
            regex=r"invoiced (?P<amount>[\d.]+)",
            create_category=True, client=client,
        )

    assert client.calls == []
    assert db_session.query(Rule).count() == 0
