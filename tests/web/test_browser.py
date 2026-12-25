"""SMS browser pages (issue #16): list, detail, filters."""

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
    assert "parsed" in response.text
    assert "written" in response.text
    # Newest first.
    assert response.text.index(f'data-id="{hsbc.id}"') < response.text.index(f'data-id="{cib.id}"')
    # Receive time is shown.
    assert "18 Dec 10:00" in response.text


def test_sms_page_filters_by_sender_and_status(db_session):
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

    by_sender = client.get("/sms", params={"sender": "ALERTS-BANK"})
    assert by_sender.status_code == 200
    # Rows carry data-id markers; the filtered-out row is absent.
    assert f'data-id="{cib.id}"' in by_sender.text
    assert f'data-id="{hsbc.id}"' not in by_sender.text

    by_status = client.get("/sms", params={"status": "written"})
    assert by_status.status_code == 200
    assert f'data-id="{hsbc.id}"' in by_status.text
    assert f'data-id="{cib.id}"' not in by_status.text

    # "parsed" is the parsed stage minus the SMS a ledger already wrote.
    parsed = client.get("/sms", params={"status": "parsed"})
    assert parsed.status_code == 200
    assert f'data-id="{cib.id}"' in parsed.text
    assert f'data-id="{hsbc.id}"' not in parsed.text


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


def test_sms_detail_shows_parse_result_and_securo_delivery(db_session):
    from app.models import Write

    client = TestClient(app)
    seed_rule(db_session, "ALERTS-BANK", RULE_REGEX)
    message = seed_message(
        db_session, "ALERTS-BANK", "pay 120.00 to CAFETERIA on 17/12/26", "parsed",
        datetime(2026, 12, 17, 9, 0, tzinfo=timezone.utc),
    )
    db_session.add(
        Write(
            message_id=message.id,
            ledger="securo",
            ledger_transaction_id="SX-4471",
            status="succeeded",
            attempts=1,
        )
    )
    db_session.commit()

    response = client.get(f"/sms/{message.id}")

    assert response.status_code == 200
    # The message body, with captured groups highlighted.
    assert (
        'pay <mark class="m1">120.00</mark> <mark class="m2">to CAFETERIA</mark> '
        'on <mark class="m3">17</mark>/<mark class="m4">12</mark>/<mark class="m5">26</mark>'
        in response.text
    )
    # The matched rule, shown verbatim (HTML-escaped).
    assert "(?P&lt;amount&gt;" in response.text
    # Named groups are coloured in the regex and echoed in the legend.
    assert 'class="rg' in response.text
    assert '<li><i style="background:var(--rg1)"></i>amount' in response.text
    # The body carries the same colours as the legend on captured spans.
    assert '<mark class="m1">120.00</mark>' in response.text
    # The copy button carries the raw body, URL-encoded, for the clipboard.
    assert 'data-copy-body="pay%20120.00%20to%20CAFETERIA%20on%2017/12/26"' in response.text
    assert 'aria-label="Copy original SMS"' in response.text
    # The theme toggle lives in the shell.
    assert 'id="theme-toggle"' in response.text
    # The Securo transaction id and delivery status.
    assert "SX-4471" in response.text
    assert "succeeded" in response.text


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


def test_sms_page_defaults_detail_to_newest_message(db_session):
    client = TestClient(app)
    seed_rule(db_session, "ALERTS-BANK", RULE_REGEX)
    seed_message(
        db_session, "ALERTS-BANK", "pay 50.00 to BAKER on 16/12/26", "parsed",
        datetime(2026, 12, 16, 8, 0, tzinfo=timezone.utc),
    )
    newest = seed_message(
        db_session, "ALERTS-BANK", "pay 75.25 to GROCER on 17/12/26", "parsed",
        datetime(2026, 12, 17, 9, 0, tzinfo=timezone.utc),
    )
    db_session.commit()

    response = client.get("/sms")

    assert response.status_code == 200
    assert '<mark class="m1">75.25</mark>' in response.text
    assert f'data-id="{newest.id}"' in response.text


def test_detail_shows_llm_parse_when_no_rule_matches(db_session):
    from app.models import LlmParse

    client = TestClient(app)
    seed_rule(db_session, "UNRELATED", RULE_REGEX)
    parsed = seed_message(
        db_session, "ALERTS-BANK", "pay 10.00 to CAFE on 17/12/26", "unparsed",
        datetime(2026, 12, 17, 9, 0, tzinfo=timezone.utc),
    )
    failed = seed_message(
        db_session, "ALERTS-BANK", "pay 20.00 to TEA on 16/12/26", "unparsed",
        datetime(2026, 12, 16, 9, 0, tzinfo=timezone.utc),
    )
    db_session.add_all([
        LlmParse(message_id=parsed.id, provider="gpt", verdict="new"),
        LlmParse(message_id=failed.id, provider="gpt", verdict=None,
                 attempts=4, last_error="timeout"),
    ])
    db_session.commit()

    ok = client.get(f"/sms/{parsed.id}")
    assert "Parsed by LLM (gpt): new" in ok.text
    bad = client.get(f"/sms/{failed.id}")
    # The row is not dead (status unset): the worker is still retrying.
    assert "The worker is retrying the LLM parse." in bad.text


def test_sms_detail_unknown_message_is_404(db_session):
    client = TestClient(app)

    assert client.get("/sms/999999").status_code == 404


def test_dead_write_reads_dead_with_error_tone(db_session):
    from app.models import Write

    client = TestClient(app)
    seed_rule(db_session, "ALERTS-BANK", RULE_REGEX)
    message = seed_message(
        db_session, "ALERTS-BANK", "pay 88.00 to FUEL on 15/12/26", "parsed",
        datetime(2026, 12, 15, 9, 0, tzinfo=timezone.utc),
    )
    db_session.add(
        Write(
            message_id=message.id,
            ledger="securo",
            ledger_transaction_id="SX-4473",
            status="dead",
            attempts=3,
            last_error="Securo 502",
        )
    )
    db_session.commit()

    page = client.get("/sms")
    assert 'class="s bad"' in page.text
    assert '<b class="bad">dead</b>' in page.text

    detail = client.get(f"/sms/{message.id}")
    assert 'class="badge bad"' in detail.text
    assert ">dead</span>" in detail.text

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
