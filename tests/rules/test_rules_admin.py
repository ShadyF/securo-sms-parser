"""Rule manager service contract: ordered create, edit, reorder per sender.

Validation on save is the contract the UI shows: clear messages, nothing
stored when the input is refused. Synthetic sender and regex only; the repo
is public, never real bank text.
"""

import pytest

from app.rules import admin as rules_admin
from app.models import Rule

SENDER = "ALERTS-BANK"
# Group names mirror the Securo-shaped set the engine reads (engine.py).
REGEX = r"charged (?P<amount>[\d.]+) at (?P<payee>.+)"


def create(session, sender=SENDER, regex=REGEX, **overrides):
    fields = dict(sender=sender, regex=regex, account_id="acct-1", rule_type="outflow")
    fields.update(overrides)
    return rules_admin.create_rule(session, **fields)


def ordered(session, sender=SENDER):
    return (
        session.query(Rule)
        .filter(Rule.sender == sender)
        .order_by(Rule.position)
        .all()
    )


def test_new_rules_append_to_sender_order(db_session):
    first = create(db_session)
    second = create(db_session)
    db_session.commit()

    assert [r.id for r in ordered(db_session)] == [first.id, second.id]
    assert (first.position, second.position) == (1, 2)


def test_senders_are_ordered_independently(db_session):
    alpha = create(db_session, sender="ALPHA")
    beta = create(db_session, sender="BETA")
    db_session.commit()

    assert (alpha.position, beta.position) == (1, 1)


def test_invalid_regex_is_rejected_with_clear_error(db_session):
    with pytest.raises(rules_admin.RuleError) as exc:
        create(db_session, regex=r"(unclosed")

    assert "invalid" in str(exc.value).lower()
    assert ordered(db_session) == []


def test_regex_without_required_groups_is_rejected(db_session):
    # The engine needs an amount and a description-or-payee source; a regex
    # missing them can never produce a transaction, so save refuses it.
    with pytest.raises(rules_admin.RuleError) as exc:
        create(db_session, regex=r"charged (?P<currency>\w{3}) at (?P<place>.+)")

    assert "amount" in str(exc.value).lower()
    assert ordered(db_session) == []

    # A payee-only regex (no description group) is fine: the engine falls back.
    assert create(db_session, regex=REGEX).id is not None


def test_unknown_type_is_rejected(db_session):
    with pytest.raises(rules_admin.RuleError):
        create(db_session, rule_type="transfer")


def test_empty_sender_is_rejected(db_session):
    with pytest.raises(rules_admin.RuleError):
        create(db_session, sender="   ")


def test_edit_updates_fields_and_keeps_position(db_session):
    rule = create(db_session)
    db_session.commit()

    edited = rules_admin.edit_rule(
        db_session,
        rule.id,
        sender=SENDER,
        regex=REGEX,
        account_id="acct-2",
        rule_type="inflow",
    )
    db_session.commit()

    assert (edited.securo_account_id, edited.type) == ("acct-2", "inflow")
    assert edited.position == rule.position


def test_edit_rejects_invalid_regex_and_keeps_rule(db_session):
    rule = create(db_session)
    db_session.commit()

    with pytest.raises(rules_admin.RuleError):
        rules_admin.edit_rule(
            db_session,
            rule.id,
            sender=SENDER,
            regex=r"(unclosed",
            account_id="acct-1",
            rule_type="outflow",
        )

    db_session.refresh(rule)
    assert rule.regex == REGEX


def test_move_rule_swaps_with_neighbour(db_session):
    first = create(db_session)
    second = create(db_session)
    third = create(db_session)
    db_session.commit()

    rules_admin.move_rule(db_session, second.id, "up")
    db_session.commit()
    assert [r.id for r in ordered(db_session)] == [second.id, first.id, third.id]

    rules_admin.move_rule(db_session, second.id, "down")
    db_session.commit()
    assert [r.id for r in ordered(db_session)] == [first.id, second.id, third.id]


def test_move_at_edge_is_a_noop(db_session):
    first = create(db_session)
    db_session.commit()

    rules_admin.move_rule(db_session, first.id, "up")
    db_session.commit()

    assert first.position == 1
    assert ordered(db_session) == [first]


def test_edit_sender_change_appends_to_new_sender(db_session):
    moved = create(db_session, sender="ALPHA")
    existing = create(db_session, sender="BETA")
    db_session.commit()

    rules_admin.edit_rule(
        db_session,
        moved.id,
        sender="BETA",
        regex=REGEX,
        account_id="acct-1",
        rule_type="outflow",
    )
    db_session.commit()

    assert [r.id for r in ordered(db_session, "BETA")] == [existing.id, moved.id]


def test_transfer_destination_is_stored_and_clears_when_dropped(db_session):
    # The transfer destination (#21) stores on create and clears on edit.
    rule = create(db_session, to_account_id="acct-2")
    db_session.commit()
    assert rule.securo_to_account_id == "acct-2"
    assert rule.is_transfer is True

    rules_admin.edit_rule(
        db_session,
        rule.id,
        sender=SENDER,
        regex=REGEX,
        account_id="acct-1",
        rule_type="outflow",
    )
    db_session.commit()

    assert rule.securo_to_account_id is None
    assert rule.is_transfer is False


def test_transfer_to_the_same_account_is_refused(db_session):
    with pytest.raises(rules_admin.RuleError):
        create(db_session, to_account_id="acct-1")