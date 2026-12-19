"""Notification events (#19): the five events fire through apprise with the
design's title, short reason, ntfy priority, and deep link. Payload rules:
sender, event, short reason, link — never SMS bodies or amounts. The push
seam is stubbed: no real ntfy is ever contacted."""

import pytest

import app.config
import app.pipeline.notify
from app.pipeline.notify import reason_class

BASE = "https://sms.example.lan"


@pytest.fixture
def pushed(monkeypatch):
    """Record every push: (title, body, priority, click)."""
    calls = []
    monkeypatch.setattr(
        app.pipeline.notify,
        "push",
        lambda title, body, priority, click: calls.append((title, body, priority, click)),
    )
    monkeypatch.setenv("PUBLIC_BASE_URL", BASE)
    return calls


def test_suggestion_waiting_is_high_with_deep_link(pushed):
    app.pipeline.notify.event_suggestion_waiting("55001", 11)
    assert pushed == [
        (
            "Suggestion waiting · 55001",
            "New SMS format. Review the proposed rule.",
            "high",
            f"{BASE}/?item=s11",
        )
    ]


def test_format_variation_is_normal_and_sends_only_itself(pushed):
    app.pipeline.notify.event_format_variation("38388", 12)
    assert pushed == [
        (
            "Format variation · 38388",
            "Known format, new wording. Review the proposed rule.",
            "default",
            f"{BASE}/?item=s12",
        )
    ]


def test_unparsed_sms_is_normal_and_links_to_the_message(pushed):
    app.pipeline.notify.event_unparsed("77120", 1088)
    assert pushed == [
        (
            "Unparsed SMS · 77120",
            "No rule matched and the LLM could not parse it.",
            "default",
            f"{BASE}/?item=u1088",
        )
    ]


def test_dead_letter_write_exhausted_is_high(pushed):
    app.pipeline.notify.event_dead_letter("55001", "w29", "Securo write", "timed out", exhausted=True)
    assert pushed == [
        (
            "Dead letter · 55001",
            "Securo write failed 4 of 4 times: timed out.",
            "high",
            f"{BASE}/?item=w29",
        )
    ]


def test_dead_letter_parse_exhausted_is_high(pushed):
    app.pipeline.notify.event_dead_letter("77120", "p14", "LLM parse", "HTTP 5xx", exhausted=True)
    assert pushed == [
        (
            "Dead letter · 77120",
            "LLM parse failed 4 of 4 times: HTTP 5xx.",
            "high",
            f"{BASE}/?item=p14",
        )
    ]


def test_dead_letter_that_never_ran_says_so(pushed):
    # No provider configured: one attempt, terminal. The fixed exhausted
    # wording would claim retries that never happened.
    app.pipeline.notify.event_dead_letter("77120", "p15", "LLM parse", "not configured", exhausted=False)
    assert pushed == [
        (
            "Dead letter · 77120",
            "LLM parse did not run: not configured.",
            "high",
            f"{BASE}/?item=p15",
        )
    ]


def test_token_expired_is_high_without_sender(pushed):
    app.pipeline.notify.event_token_expired()
    assert pushed == [
        (
            "Securo token expired",
            "Securo refused the MCP token. Writes stop until you rotate it.",
            "high",
            f"{BASE}/?item=token",
        )
    ]


def test_without_public_base_url_the_click_link_is_dropped(pushed, monkeypatch):
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
    app.pipeline.notify.event_token_expired()
    assert pushed[0][3] is None


@pytest.mark.parametrize(
    "error,expected",
    [
        ("propose_create_transaction: timed out", "timed out"),
        ("provider call timed out", "timed out"),
        ("provider HTTP 503", "HTTP 5xx"),
        ("list_accounts: HTTP 500", "HTTP 5xx"),
        ("provider transport error: [Errno -2] Name or service not known", "transport error"),
        ("propose_create_transaction: transport error: boom", "transport error"),
        ("propose_create_transaction: MCP auth failed (401), token expired", "MCP 401"),
        ("no LLM provider configured", "not configured"),
        ("list_accounts: HTTP 404", "other error"),
        ("answer JSON invalid: Expecting value", "other error"),
    ],
)
def test_reason_classes_are_fixed_types_never_raw_text(error, expected):
    assert reason_class(error) == expected


def test_push_without_apprise_urls_contacts_nothing(monkeypatch):
    constructed = []

    class Recorder:
        def __init__(self, *args, **kwargs):
            constructed.append(self)

        def add(self, url):
            pass

        def notify(self, **kwargs):
            pass

    monkeypatch.setattr(app.pipeline.notify, "Apprise", Recorder)
    monkeypatch.delenv("APPRISE_URLS", raising=False)
    app.pipeline.notify.push("t", "b", "high", None)
    assert constructed == []


def test_push_adds_every_target_at_the_requested_priority(monkeypatch):
    added = []

    class Recorder:
        def __init__(self, *args, **kwargs):
            pass

        def add(self, url):
            added.append(url)

        def notify(self, **kwargs):
            pass

    monkeypatch.setattr(app.pipeline.notify, "Apprise", Recorder)
    monkeypatch.setenv("APPRISE_URLS", "ntfy://ntfy.example.lan/securo-sms, ntfy://backup.example.lan/securo-sms")
    app.pipeline.notify.push("Title", "Body", "high", f"{BASE}/?item=token")
    assert added == [
        "ntfy://ntfy.example.lan/securo-sms?priority=high&click=https%3A%2F%2Fsms.example.lan%2F%3Fitem%3Dtoken",
        "ntfy://backup.example.lan/securo-sms?priority=high&click=https%3A%2F%2Fsms.example.lan%2F%3Fitem%3Dtoken",
    ]