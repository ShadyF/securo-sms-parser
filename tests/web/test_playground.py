"""Regex playground routes (#17): propose, live test, save-as-rule.

Route-level tests in the TestClient pattern the other UI suites use; the LLM
and Securo endpoints are stubbed, so no real provider is ever contacted.
Synthetic SMS bodies only; the repo is public.
"""

import json

import pytest
from fastapi.testclient import TestClient

import app.main as main_module
import app.web.rules_page
import app.securo.lists
from app.db import db_session
from app.models import LlmParse, Message, Rule, Suggestion
from app.rules.admin import create_rule
from helpers import serve_stub
from stubs.stub_llm import StubLlmState, make_stub_llm_app

# Synthetic; the repo is public, never real account names, ids, or SMS text.
ACCOUNTS = [
    {"id": "acct-1", "name": "Everyday Card", "currency": "EGP"},
    {"id": "acct-2", "name": "Savings", "currency": "EGP"},
]
CATEGORIES = [{"id": "cat-1", "name": "Groceries"}, {"id": "cat-2", "name": "Transport"}]

BODY = "Payment of AED 42.50 to CAFE on 2026-12-01 received"
REGEX = (
    r"Payment of (?P<currency>[A-Z]{3}) (?P<amount>[\d.]+) to (?P<payee>.+?)"
    r" on (?P<year>\d{4})-(?P<month>\d{2})-(?P<day>\d{2}) received"
)
# The textarea renders the regex HTML-escaped.
REGEX_HTML = REGEX.replace("<", "&lt;").replace(">", "&gt;")
NESTED = r"pay (?P<amount>(\d+,?)+\.\d{2})"
DATELESS = r"Payment of (?P<currency>\w{3}) (?P<amount>[\d.]+) to (?P<payee>.+)"


def _answer(**over):
    payload = {
        "verdict": "new",
        "kind": "outflow",
        "amount": 42.5,
        "currency": "AED",
        "date": "2026-12-01",
        "payee": "CAFE",
        "category": "Groceries",
        "proposed_category": None,
        "account": "Everyday Card",
        "proposed_regex": REGEX,
    }
    payload.update(over)
    return json.dumps(payload)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("SECURO_MCP_URL", "http://stub/mcp")
    monkeypatch.setenv("SECURO_MCP_TOKEN", "t")
    monkeypatch.setattr(
        app.securo.lists,
        "get_list",
        lambda tool, mcp, now=None: ACCOUNTS if tool == "list_accounts" else CATEGORIES,
    )
    # No LLM provider configured unless a test starts the stub.
    for name in (
        "LLM_OPENROUTER_API_KEY",
        "LLM_OPENROUTER_MODEL",
        "LLM_OPENAI_BASE_URL",
        "LLM_OPENAI_API_KEY",
        "LLM_OPENAI_MODEL",
        "LLM_OPENROUTER_THINKING",
        "LLM_OPENAI_THINKING",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def stub_llm(monkeypatch):
    """Stub OpenAI-compatible provider; the only LLM provider configured."""
    state = StubLlmState()
    thread, server, port = serve_stub(make_stub_llm_app(state))
    monkeypatch.setenv("LLM_OPENAI_BASE_URL", f"http://127.0.0.1:{port}/v1")
    monkeypatch.setenv("LLM_OPENAI_API_KEY", "synthetic-stub-key")
    monkeypatch.setenv("LLM_OPENAI_MODEL", "stub-model")
    yield state
    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture
def client(db_session):
    return TestClient(main_module.app)


def _seed_rules(session, sender="ALERTS-BANK", count=2):
    for i in range(count):
        create_rule(
            session,
            sender=sender,
            regex=REGEX if i == 0 else r"x (?P<amount>[\d.]+) at (?P<payee>\w+)",
            account_id="acct-1",
            rule_type="outflow",
        )
    session.commit()


# --- Page render ------------------------------------------------------------


def test_playground_page_renders_empty_state(client):
    body = client.get("/rules/playground").text
    assert "Regex playground" in body
    # Empty-state bar and disabled save.
    assert "Paste an SMS to start" in body
    assert "No LLM provider" in body
    # The pinned row sits in the list pane above the sender list.
    assert 'class="pin"' in body
    assert "/rules/playground" in body


def test_playground_badge_names_first_provider(client, stub_llm):
    body = client.get("/rules/playground").text
    assert "LLM · openai" in body


def test_playground_prefills_sender_and_body(client):
    body = client.get(
        "/rules/playground", params={"sender": "ALERTS-BANK", "body": BODY}
    ).text
    assert 'value="ALERTS-BANK"' in body
    assert BODY in body


def test_playground_without_provider_disables_propose(client):
    body = client.get("/rules/playground").text
    assert "Unavailable: no LLM provider is configured." in body
    # The setup notice names the environment variables to set.
    assert "LLM_OPENROUTER_API_KEY" in body


def test_rules_list_pane_links_playground(client, db_session):
    _seed_rules(db_session, count=1)
    body = client.get("/rules").text
    assert 'href="/rules/playground"' in body


# --- Propose ----------------------------------------------------------------


def test_propose_returns_regex_and_preselects(client, db_session, stub_llm):
    _seed_rules(db_session, count=2)
    stub_llm.responses = [_answer()]
    resp = client.post(
        "/rules/playground/propose", data={"sender": "ALERTS-BANK", "body": BODY}
    )
    assert resp.status_code == 200
    body = resp.text
    # The proposed regex arrives in the textarea; the prompt saw the SMS and
    # the sender's existing rules.
    assert REGEX_HTML in body
    assert BODY in json.dumps(stub_llm.calls[0])
    assert "2 rules ALERTS-BANK already has" in body
    # The LLM's account and kind preselect the save fields.
    assert 'value="acct-1" selected' in body
    assert 'value="outflow" checked' in body or ('value="outflow"' in body and "checked" in body)
    # Rules carry no category (#21): the save section has no category field.
    assert 'name="category_id"' not in body
    # The proposal is kept client-side for "Reset to proposal".
    assert REGEX_HTML in body


def test_propose_stores_nothing(client, db_session, stub_llm):
    stub_llm.responses = [_answer()]
    client.post("/rules/playground/propose", data={"sender": "ALERTS-BANK", "body": BODY})
    # Decision: nothing is stored before save — no message, parse, or suggestion.
    assert db_session.query(Message).all() == []
    assert db_session.query(LlmParse).all() == []
    assert db_session.query(Suggestion).all() == []


def test_propose_refund_preselects_inflow(client, stub_llm):
    stub_llm.responses = [_answer(kind="refund")]
    body = client.post(
        "/rules/playground/propose", data={"sender": "ALERTS-BANK", "body": BODY}
    ).text
    # Decision: a refund answer becomes an inflow rule (credit, positive amount).
    assert 'value="inflow" checked' in body


def test_propose_declined_blocks_save_with_reason(client, stub_llm):
    stub_llm.responses = [_answer(kind="declined")]
    body = client.post(
        "/rules/playground/propose", data={"sender": "ALERTS-BANK", "body": BODY}
    ).text
    # Decision: a declined answer cannot become a rule; the UI says why.
    assert "declined-transaction notice" in body
    assert 'name="llm_kind" value="declined"' in body


def test_propose_response_carries_hidden_proposal(client, stub_llm):
    # The stored proposal round-trips with every propose so "Propose again"
    # and the reset button keep working after an error.
    stub_llm.responses = [_answer()]
    body = client.post(
        "/rules/playground/propose", data={"sender": "ALERTS-BANK", "body": BODY}
    ).text
    assert f'<input type="hidden" name="proposal" value="{REGEX_HTML}">' in body


def test_test_response_swaps_regex_header(client, stub_llm):
    # Editing marks the badge "Edited" out of band while typing keeps focus.
    stub_llm.responses = [_answer()]
    client.post("/rules/playground/propose", data={"sender": "ALERTS-BANK", "body": BODY})
    body = client.post(
        "/rules/playground/test",
        data={
            "sender": "ALERTS-BANK",
            "body": BODY,
            "regex": REGEX + "z",
            "proposal": REGEX,
        },
    ).text
    assert 'id="pg-regex-head"' in body
    assert "Edited" in body


def test_propose_non_string_regex_is_refused(client, stub_llm):
    # A malformed LLM answer must not 500 the request.
    stub_llm.responses = [_answer(proposed_regex=42)]
    resp = client.post(
        "/rules/playground/propose", data={"sender": "ALERTS-BANK", "body": BODY}
    )
    assert resp.status_code == 422
    assert "no proposed_regex" in resp.text


def test_suggested_hint_only_on_real_match(client, stub_llm):
    # "Suggested by the LLM" is honest only when the name matched a live id.
    stub_llm.responses = [_answer(account="Not in list", category="Not a category")]
    body = client.post(
        "/rules/playground/propose", data={"sender": "ALERTS-BANK", "body": BODY}
    ).text
    assert "Suggested by the LLM" not in body


def test_propose_llm_error_keeps_regex(client, stub_llm):
    stub_llm.responses = ["not json at all"]
    resp = client.post(
        "/rules/playground/propose",
        data={"sender": "ALERTS-BANK", "body": BODY, "regex": "keep-me"},
    )
    assert resp.status_code == 422
    body = resp.text
    assert "Try again, or write the regex by hand." in body
    # The regex field keeps what it had.
    assert "keep-me" in body


def test_propose_without_provider_is_refused(client):
    resp = client.post(
        "/rules/playground/propose", data={"sender": "ALERTS-BANK", "body": BODY}
    )
    assert resp.status_code == 422
    assert "no llm provider" in resp.text.lower()

# --- Live test --------------------------------------------------------------


def test_test_endpoint_highlights_matches_and_groups(client):
    resp = client.post(
        "/rules/playground/test",
        data={"sender": "ALERTS-BANK", "body": BODY, "regex": REGEX},
    )
    assert resp.status_code == 200
    body = resp.text
    assert "Matches · 6 groups" in body
    assert '<mark class="m1">AED</mark>' in body
    assert "<b>CAFE</b>" in body
    # The groups line under the regex updates out of band.
    assert 'hx-swap-oob="true"' in body


def test_matching_regex_without_account_asks_for_the_account(client):
    # The bar names the real blocker, and picking an account re-runs the test
    # so Save can turn on (regression guard).
    body = client.post(
        "/rules/playground/test",
        data={"sender": "OTHER-BANK", "body": BODY, "regex": REGEX},
    ).text
    assert "pick a Securo account to save" in body
    assert "does not match" not in body
    page = client.get("/rules/playground").text
    assert "change from:#pg-account" in page


def test_test_endpoint_no_match(client):
    body = client.post(
        "/rules/playground/test",
        data={"sender": "ALERTS-BANK", "body": BODY,
              "regex": r"xyzzy (?P<amount>\d+) (?P<payee>\w+)"},
    ).text
    assert "No match" in body


def test_test_endpoint_accepts_a_receive_time(client):
    # A regex without date groups falls back to the receive time; the field
    # lets the owner set it, and the default is "now".
    page = client.get("/rules/playground").text
    assert 'name="received"' in page
    assert 'type="datetime-local"' in page

    no_date = r"charged for (?P<currency>\w{3}) (?P<amount>[\d.]+) at (?P<payee>.+)"
    body = client.post(
        "/rules/playground/test",
        data={
            "sender": "ALERTS-BANK",
            "body": "charged for USD 12.00 at CAFE",
            "regex": no_date,
            "received": "2026-06-15T12:00",
        },
    ).text
    assert "Matches" in body


def test_test_endpoint_cap_runs_before_the_test(client):
    # Decision: the complexity cap runs before every live test; a failing
    # regex is never run against the SMS.
    body = client.post(
        "/rules/playground/test",
        data={"sender": "ALERTS-BANK", "body": BODY, "regex": NESTED},
    ).text
    assert "Not run" in body
    assert "Nested quantifiers" not in body or "complexity cap" in body


def test_save_gate_cap_runs_before_matching(monkeypatch):
    # The bar's save gate computes a match on every render; the cap must run
    # first there too, so a pathological regex is never executed.
    import app.web.playground as pg

    def boom(*args, **kwargs):
        raise AssertionError("a capped regex was executed")

    monkeypatch.setattr(pg.re, "search", boom)
    assert pg._save_ok(BODY, NESTED, "", "acct-1", None) is False


def test_test_endpoint_empty_regex_shows_help(client):
    body = client.post(
        "/rules/playground/test",
        data={"sender": "ALERTS-BANK", "body": BODY, "regex": ""},
    ).text
    assert "Paste an SMS and add a regex" in body


def test_test_endpoint_keeps_save_gate_state(client, db_session):
    # The bar swaps with the live test; the picked account rides along in the
    # form so save stays enabled after an edit.
    _seed_rules(db_session, count=1)
    body = client.post(
        "/rules/playground/test",
        data={
            "sender": "ALERTS-BANK", "body": BODY, "regex": REGEX,
            "account_id": "acct-1",
        },
    ).text
    assert 'form="pg-form" disabled' not in body


def test_shadow_warning_names_the_earlier_rule(client, db_session):
    # Decision: when an earlier rule of the sender already matches the SMS,
    # warn and name that rule, as a visible amber block near the live test.
    _seed_rules(db_session, count=1)
    body = client.post(
        "/rules/playground/test",
        data={"sender": "ALERTS-BANK", "body": BODY, "regex": REGEX},
    ).text
    assert "already matches this SMS" in body
    assert "Rule 1" in body
    assert 'class="verr warn"' in body


def test_empty_page_offers_account_placeholder_and_regex_heading(client):
    # No silent account default: the design's placeholder is the first option
    # until the LLM suggests one or the user picks. The regex section keeps
    # its heading next to the proposal badge.
    body = client.get("/rules/playground").text
    assert ">Choose an account</option>" in body
    assert '<div class="sec-h" id="pg-regex-head">\n  <h3>Regex</h3>' in body


# --- Save -------------------------------------------------------------------


def test_save_blocked_without_account(client, db_session):
    # The placeholder is not a pick: save stays refused until an account id
    # reaches the route.
    _seed_rules(db_session, count=1)
    resp = client.post(
        "/rules/playground/save",
        data={"sender": "ALERTS-BANK", "body": BODY, "regex": REGEX,
              "rule_type": "outflow"},
    )
    assert resp.status_code == 422
    assert "Securo account is required." in resp.text


def test_save_appends_rule_at_end_and_redirects(client, db_session):
    _seed_rules(db_session, count=2)
    resp = client.post(
        "/rules/playground/save",
        data={
            "sender": "ALERTS-BANK",
            "body": BODY,
            "regex": REGEX,
            "account_id": "acct-2",
            "rule_type": "inflow",
            "to_account_id": "acct-1",
        },
    )
    assert resp.status_code == 200
    assert "/rules?sender=ALERTS-BANK" in resp.headers.get("HX-Redirect", "")
    rules = (
        db_session.query(Rule)
        .filter(Rule.sender == "ALERTS-BANK")
        .order_by(Rule.position)
        .all()
    )
    assert len(rules) == 3
    # Decision: new rules append at the end of the sender's list.
    assert rules[-1].regex == REGEX
    assert rules[-1].securo_account_id == "acct-2"
    assert rules[-1].type == "inflow"
    assert rules[-1].securo_to_account_id == "acct-1"
    assert rules[-1].is_transfer is True


def test_save_blocked_until_regex_matches(client, db_session):
    # Decision: save is blocked until the regex matches the pasted SMS.
    resp = client.post(
        "/rules/playground/save",
        data={
            "sender": "ALERTS-BANK",
            "body": BODY,
            "regex": r"xyzzy (?P<amount>\d+) (?P<payee>\w+)",
            "account_id": "acct-1",
            "rule_type": "outflow",
        },
    )
    assert resp.status_code == 422
    assert "does not produce a transaction" in resp.text
    assert db_session.query(Rule).all() == []


def test_save_blocked_without_sms_text(client):
    resp = client.post(
        "/rules/playground/save",
        data={
            "sender": "ALERTS-BANK",
            "body": "",
            "regex": REGEX,
            "account_id": "acct-1",
            "rule_type": "outflow",
        },
    )
    assert resp.status_code == 422
    # The designed error block, not FastAPI's raw validation JSON.
    assert "Paste an SMS to start." in resp.text


def test_save_blocked_without_sender_reports_the_block(client):
    # Empty sender must reach the route: the block names it (design state 5).
    resp = client.post(
        "/rules/playground/save",
        data={
            "sender": "",
            "body": BODY,
            "regex": REGEX,
            "account_id": "acct-1",
            "rule_type": "outflow",
        },
    )
    assert resp.status_code == 422
    assert "Sender is required." in resp.text


def test_save_blocked_for_declined_answer(client, db_session):
    # Decision: a declined answer cannot become a rule.
    resp = client.post(
        "/rules/playground/save",
        data={
            "sender": "ALERTS-BANK",
            "body": BODY,
            "regex": REGEX,
            "account_id": "acct-1",
            "rule_type": "outflow",
            "llm_kind": "declined",
        },
    )
    assert resp.status_code == 422
    assert "declined" in resp.text.lower()
    assert db_session.query(Rule).all() == []


def test_save_dead_account_rejected(client):
    resp = client.post(
        "/rules/playground/save",
        data={
            "sender": "ALERTS-BANK",
            "body": BODY,
            "regex": REGEX,
            "account_id": "acct-99",
            "rule_type": "outflow",
        },
    )
    assert resp.status_code == 422


def test_save_cap_rejects_nested_quantifiers_that_match(client):
    # The cap runs on save too, even for a regex that matches the SMS.
    resp = client.post(
        "/rules/playground/save",
        data={
            "sender": "ALERTS-BANK",
            "body": "pay 42.50 now",
            "regex": NESTED,
            "account_id": "acct-1",
            "rule_type": "outflow",
        },
    )
    assert resp.status_code == 422
    assert "Nested quantifiers" in resp.text


# --- SMS browser entry point ---------------------------------------------------


def test_sms_detail_offers_playground_for_unparsed(client, db_session):
    from datetime import datetime, timezone

    message = Message(
        sender="ALERTS-BANK", body=BODY, status="unparsed",
        received_at=datetime(2026, 12, 17, 9, 0, tzinfo=timezone.utc),
    )
    db_session.add(message)
    db_session.commit()
    body = client.get(f"/sms?sms={message.id}").text
    assert "Open in playground" in body
    assert "/rules/playground?sender=ALERTS-BANK" in body
    # The link carries the SMS text so the playground opens prefilled.
    assert "body=" in body


def test_sms_detail_hides_playground_for_parsed(client, db_session):
    from datetime import datetime, timezone

    _seed_rules(db_session, count=1)
    message = Message(
        sender="ALERTS-BANK", body=BODY, status="parsed",
        received_at=datetime(2026, 12, 17, 9, 0, tzinfo=timezone.utc),
    )
    db_session.add(message)
    db_session.commit()
    body = client.get(f"/sms?sms={message.id}").text
    assert "Open in playground" not in body


def test_dateless_regex_uses_the_received_time(client, db_session):
    # A regex without date groups falls back to the receive date (#3): the
    # live test reports a match, and save opens on the same verdict.
    resp = client.post(
        "/rules/playground/test",
        data={"sender": "ALERTS-BANK", "body": BODY, "regex": DATELESS,
              "received": "2026-12-01T10:00"},
    )
    assert "Matches" in resp.text
    resp = client.post(
        "/rules/playground/save",
        data={"sender": "ALERTS-BANK", "body": BODY, "regex": DATELESS,
              "account_id": "acct-1", "rule_type": "outflow",
              "received": "2026-12-01T10:00"},
    )
    assert resp.status_code == 200


def test_empty_received_field_defaults_to_now(client, db_session):
    # An empty Received field means "now" in the local timezone (#7): a
    # dateless regex still matches.
    resp = client.post(
        "/rules/playground/test",
        data={"sender": "ALERTS-BANK", "body": BODY, "regex": DATELESS},
    )
    assert "Matches" in resp.text


def test_unreadable_received_field_stands_in_for_now(client, db_session):
    # An unreadable date falls back to now, as an empty field does (#Oracle 9):
    # a dateless regex still matches instead of silently reporting nomatch.
    resp = client.post(
        "/rules/playground/test",
        data={"sender": "ALERTS-BANK", "body": BODY, "regex": DATELESS,
              "received": "not-a-date"},
    )
    assert "Matches" in resp.text

