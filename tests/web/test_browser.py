"""SMS list pages (#16, rebuilt by #41): ledger table, filters, row detail."""

from datetime import datetime, timezone

from fastapi.testclient import TestClient

from app.main import app


def seed_message(session, sender, body, status, received_at):
    from app.models import Message

    message = Message(
        sender=sender, body=body, status=status, received_at=received_at
    )
    session.add(message)
    session.flush()
    return message


def seed_written(session, sender, body, received_at):
    """A parsed SMS whose Securo write succeeded: the browser shows it as
    written (derived from the writes rows, ADR 0001)."""
    from app.models import Write

    message = seed_message(session, sender, body, "parsed", received_at)
    session.add(Write(message_id=message.id, ledger="securo", status="succeeded", attempts=1))
    session.flush()
    return message


def test_sms_page_lists_every_message_with_sender_time_status(db_session):
    client = TestClient(app)
    cib = seed_message(
        db_session, "ALERTS-BANK", "synthetic one", "parsed",
        datetime(2026, 12, 17, 9, 0, tzinfo=timezone.utc),
    )
    hsbc = seed_written(
        db_session, "RETAIL-BANK", "synthetic two",
        datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc),
    )
    db_session.commit()

    response = client.get("/sms")

    assert response.status_code == 200
    assert "ALERTS-BANK" in response.text
    assert "RETAIL-BANK" in response.text
    # Written is per ledger (ADR 0001): the Securo column says so.
    assert "Written" in response.text
    # Newest first.
    assert response.text.index(f'data-id="{hsbc.id}"') < response.text.index(f'data-id="{cib.id}"')
    # Receive time is shown.
    assert "18 Dec 10:00" in response.text


def seed_rule(session, sender, regex, position=1):
    from app.models import Rule

    rule = Rule(
        sender=sender,
        position=position,
        regex=regex,
        type="outflow",
        securo_account_id="acct-synthetic",
    )
    session.add(rule)
    session.flush()
    return rule


# Securo-shaped group set (ec8e7c6): description, amount, currency,
# day/month/year, payee.
RULE_REGEX = r"pay (?P<amount>[\d,.]+) (?P<description>.+?) on (?P<day>\d{2})/(?P<month>\d{2})/(?P<year>\d{2})"


def test_sms_detail_shows_both_sure_transfer_legs(db_session):
    from app.models import Write

    client = TestClient(app)
    message = seed_message(
        db_session, "ALERTS-BANK", "synthetic transfer", "parsed",
        datetime(2026, 12, 17, 9, 0, tzinfo=timezone.utc),
    )
    # A written Sure transfer: one write row holding both legs (#38).
    db_session.add(
        Write(
            message_id=message.id,
            ledger="sure",
            status="succeeded",
            attempts=1,
            to_account_id="sure-dest-1",
            ledger_transaction_id="SURE-LEG-OUT",
            ledger_transfer_leg_id="SURE-LEG-IN",
        )
    )
    db_session.commit()

    response = client.get(f"/sms/{message.id}")

    assert response.status_code == 200
    assert "2 legs written · confirm the transfer in Sure" in response.text
    assert "SURE-LEG-OUT" in response.text
    assert "SURE-LEG-IN" in response.text


def test_sms_detail_shows_no_legs_line_before_the_transfer_is_written(db_session):
    from app.models import Write

    client = TestClient(app)
    message = seed_message(
        db_session, "ALERTS-BANK", "synthetic transfer", "parsed",
        datetime(2026, 12, 17, 9, 0, tzinfo=timezone.utc),
    )
    # A Sure transfer still retrying: the legs line waits for both legs.
    db_session.add(
        Write(
            message_id=message.id, ledger="sure", status="pending", attempts=1,
            to_account_id="sure-dest-1", last_error="synthetic HTTP 500",
        )
    )
    db_session.commit()

    response = client.get(f"/sms/{message.id}")

    assert "2 legs written" not in response.text
    assert "synthetic HTTP 500" in response.text


def test_sms_detail_unknown_message_is_404(db_session):
    client = TestClient(app)

    assert client.get("/sms/999999").status_code == 404


def test_matched_rule_first_winner_and_stored_id_wins(db_session):
    from decimal import Decimal

    from app.web.sms_browser import matched_rule, stored_rule_id
    from app.models import Message, ParsedTransaction, Rule, Write

    regex = r"charged (?P<amount>[\d.]+) (?P<currency>\w{3}) at (?P<payee>.+) on (?P<day>\d{2})-(?P<month>\d{2})-(?P<year>\d{2,4})"
    first = Rule(sender="ALERTS-BANK", position=1, regex=regex,
                 type="outflow", securo_account_id="acct-1")
    second = Rule(sender="ALERTS-BANK", position=2, regex=regex,
                  type="outflow", securo_account_id="acct-2")
    db_session.add_all([first, second])
    message = Message(
        sender="ALERTS-BANK",
        body="Card 1234 charged 500.00 USD at CAFE on 15-06-26",
        status="parsed",
        received_at=datetime(2026, 12, 17, 9, 0, tzinfo=timezone.utc),
    )
    db_session.add(message)
    db_session.commit()

    # Both rules match: first-match-wins names the first (#5).
    assert matched_rule(db_session, message).id == first.id

    # A stored rule id (on the parsed transaction) answers as-is; the recompute never runs (#8).
    db_session.add(ParsedTransaction(
        message_id=message.id, rule_id=second.id, type="outflow",
        date="2026-06-15", amount=Decimal("500.00"), currency="USD",
        description="CAFE", payee="CAFE",
    ))
    write = Write(message_id=message.id, ledger="securo", status="succeeded")
    db_session.add(write)
    db_session.commit()
    assert matched_rule(db_session, message, stored_rule_id(write)).id == second.id
