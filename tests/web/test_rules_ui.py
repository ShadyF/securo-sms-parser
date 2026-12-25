"""Rule-manager UI routes: list, editor, reorder, and the validation-error swap.

Route-level tests in the TestClient pattern the other UI suites use; the account
picker is stubbed so no Securo endpoint is contacted.
"""

import pytest
from fastapi.testclient import TestClient

import app.main as main_module
import app.web.rules_page
import app.securo.lists
from app.db import db_session
from app.models import Rule
from app.rules.admin import create_rule

# Synthetic; the repo is public, never real account names or ids.
ACCOUNTS = [
    {"id": "acct-1", "name": "Everyday Card", "currency": "EGP"},
    {"id": "acct-2", "name": "Savings", "currency": "EGP"},
]
CATEGORIES = [{"id": "cat-1", "name": "Groceries"}]
VALID = r"pay (?P<amount>[\d.]+) to (?P<description>.+)"
NESTED = r"pay (?P<amount>(\d+,?)+\.\d{2})"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("SECURO_MCP_URL", "http://stub/mcp")
    monkeypatch.setenv("SECURO_MCP_TOKEN", "t")
    monkeypatch.setattr(
        app.securo.lists,
        "get_list",
        lambda tool, mcp, now=None: ACCOUNTS if tool == "list_accounts" else CATEGORIES,
    )


@pytest.fixture
def client(db_session):
    # Seed two rules for one sender so the list and reorder have something to show.
    create_rule(db_session, sender="38388", regex=VALID, account_id="acct-1", rule_type="outflow")
    create_rule(db_session, sender="38388", regex=r"x (?P<amount>\d+) (?P<payee>\w+)", account_id="acct-1", rule_type="inflow")
    db_session.commit()
    return TestClient(main_module.app)


def _first_rule_id():
    with db_session() as session:
        return session.query(Rule).filter(Rule.sender == "38388").order_by(Rule.position).first().id


def test_list_shows_senders_and_rules(client):
    body = client.get("/rules").text
    assert "38388" in body
    assert "Everyday Card" in body


def test_sms_nav_keeps_active_state(client):
    # The shared rail must mark /sms active there too (regression guard).
    body = client.get("/sms").text
    assert 'href="/sms" class="on"' in body


def test_sender_select_moves_the_highlight(client):
    # An HTMX select swaps only the detail pane, so the sender list must come
    # back out of band with the picked row marked (regression guard).
    body = client.get("/rules?sender=38388", headers={"hx-request": "true"}).text
    assert 'id="pane-list" aria-label="Senders" hx-swap-oob="true"' in body
    assert '<li class="sel">\n      <a class="srow" href="/rules?sender=38388"' in body


def test_edit_form_opens(client):
    body = client.get(f"/rules/{_first_rule_id()}/edit").text
    assert "Editing" in body


def test_invalid_regex_returns_422_with_message(client):
    resp = client.post(
        "/rules",
        data={"sender": "38388", "regex": NESTED, "account_id": "acct-1", "rule_type": "outflow"},
    )
    assert resp.status_code == 422
    assert "Nested quantifiers" in resp.text


def test_dead_account_id_is_rejected(client):
    # The picker list is live; an id not in it must not save.
    resp = client.post(
        "/rules",
        data={"sender": "38388", "regex": VALID, "account_id": "acct-99", "rule_type": "outflow"},
    )
    assert resp.status_code == 422


def test_editor_has_transfer_and_no_category(client):
    body = client.get(f"/rules/{_first_rule_id()}/edit").text
    assert 'name="category_id"' not in body
    assert 'name="is_transfer"' in body
    assert 'name="to_account_id"' in body


def test_save_stores_a_transfer_rule(client):
    resp = client.post(
        "/rules",
        data={
            "sender": "38388",
            "regex": VALID,
            "account_id": "acct-1",
            "rule_type": "outflow",
            "to_account_id": "acct-2",
        },
    )
    assert resp.status_code == 200
    with db_session() as session:
        last = (
            session.query(Rule)
            .filter(Rule.sender == "38388")
            .order_by(Rule.position)
            .all()[-1]
        )
        assert last.securo_to_account_id == "acct-2"
        assert last.is_transfer is True
    assert "Transfer → " in resp.text


def test_transfer_to_the_same_account_is_refused(client):
    resp = client.post(
        "/rules",
        data={
            "sender": "38388",
            "regex": VALID,
            "account_id": "acct-1",
            "rule_type": "outflow",
            "to_account_id": "acct-1",
        },
    )
    assert resp.status_code == 422


def test_stale_destination_account_is_rejected(client):
    resp = client.post(
        "/rules",
        data={
            "sender": "38388",
            "regex": VALID,
            "account_id": "acct-1",
            "rule_type": "outflow",
            "to_account_id": "acct-99",
        },
    )
    assert resp.status_code == 422
    assert "Destination account" in resp.text
