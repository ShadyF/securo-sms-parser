"""Rule-manager UI routes: list, editor, reorder, and the validation-error swap.

Route-level tests in the TestClient pattern the other UI suites use; both
ledgers' account lists are stubbed so no Securo or Sure endpoint is contacted.
"""

import re

import pytest
from fastapi.testclient import TestClient

import app.ledger
import app.main as main_module
import app.web.rules_page
import app.securo.lists
import app.sure.lists
from app.db import db_session
from app.models import AppSetting, Rule
from app.rules.admin import create_rule

# Synthetic; the repo is public, never real account names or ids.
ACCOUNTS = [
    {"id": "acct-1", "name": "Everyday Card", "currency": "EGP"},
    {"id": "acct-2", "name": "Savings", "currency": "EGP"},
]
CATEGORIES = [{"id": "cat-1", "name": "Groceries"}]
SURE_ACCOUNTS = [
    {"id": "sure-acct-1", "name": "Bank A Current"},
    {"id": "sure-acct-2", "name": "Cash pot"},
]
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
    # Sure starts unset; tests that need it call _with_sure.
    monkeypatch.delenv("SURE_API_URL", raising=False)
    monkeypatch.delenv("SURE_API_KEY", raising=False)
    monkeypatch.setattr(app.sure.lists, "accounts", lambda: (SURE_ACCOUNTS, True))


def _with_sure(monkeypatch):
    monkeypatch.setenv("SURE_API_URL", "http://sure.example.test")
    monkeypatch.setenv("SURE_API_KEY", "sure-key-synthetic")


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
        data={"sender": "38388", "regex": NESTED, "securo_account_id": "acct-1", "rule_type": "outflow"},
    )
    assert resp.status_code == 422
    assert "Nested quantifiers" in resp.text


def test_dead_account_id_is_rejected(client):
    # The picker list is live; an id not in it must not save.
    resp = client.post(
        "/rules",
        data={"sender": "38388", "regex": VALID, "securo_account_id": "acct-99", "rule_type": "outflow"},
    )
    assert resp.status_code == 422


def test_editor_has_transfer_and_no_category(client):
    body = client.get(f"/rules/{_first_rule_id()}/edit").text
    assert 'name="category_id"' not in body
    assert 'name="is_transfer"' in body
    assert 'name="securo_to_account_id"' in body


def test_save_stores_a_transfer_rule(client):
    resp = client.post(
        "/rules",
        data={
            "sender": "38388",
            "regex": VALID,
            "securo_account_id": "acct-1",
            "rule_type": "outflow",
            "is_transfer": "1",
            "securo_to_account_id": "acct-2",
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
    assert "Everyday Card → Savings" in resp.text


def test_transfer_to_the_same_account_is_refused(client):
    resp = client.post(
        "/rules",
        data={
            "sender": "38388",
            "regex": VALID,
            "securo_account_id": "acct-1",
            "rule_type": "outflow",
            "is_transfer": "1",
            "securo_to_account_id": "acct-1",
        },
    )
    assert resp.status_code == 422


def test_stale_destination_account_is_rejected(client):
    resp = client.post(
        "/rules",
        data={
            "sender": "38388",
            "regex": VALID,
            "securo_account_id": "acct-1",
            "rule_type": "outflow",
            "is_transfer": "1",
            "securo_to_account_id": "acct-99",
        },
    )
    assert resp.status_code == 422
    assert "The Securo destination is no longer in Securo&#39;s list" in resp.text


# Ledger grid (#36): one row per ledger, active first; Account, Destination
# and Effect columns; "no account" everywhere; a refused all-empty save.


def _order(body: str) -> list[str]:
    """The ledger keys of the grid's picker rows, in page order."""
    rows = [f'<tr data-ledger="{key}">' for key in ("securo", "sure")]
    found = sorted((body.index(row), key) for row, key in zip(rows, ("securo", "sure")) if row in body)
    return [key for _index, key in found]


def _set_active(name: str) -> None:
    with db_session() as session:
        session.merge(AppSetting(key=app.ledger.ACTIVE_LEDGER_KEY, value=name))
        session.commit()


def _post(client, **fields):
    data = {"sender": "38388", "regex": VALID, "rule_type": "outflow"}
    data.update(fields)
    return client.post("/rules", data=data)


def _last_rule():
    with db_session() as session:
        rule = (
            session.query(Rule).filter(Rule.sender == "38388").order_by(Rule.position).all()[-1]
        )
        session.expunge(rule)
        return rule


def test_grid_lists_the_active_ledger_first(client, monkeypatch):
    _with_sure(monkeypatch)
    body = client.get("/rules/new?sender=38388").text
    assert _order(body) == ["securo", "sure"]
    assert '<th scope="row">Securo <em class="rg-tag">active</em></th>' in body

    # Making Sure active moves its row to the top.
    _set_active("sure")
    body = client.get("/rules/new?sender=38388").text
    assert _order(body) == ["sure", "securo"]
    assert '<th scope="row">Sure <em class="rg-tag">active</em></th>' in body


def test_grid_columns_and_transfer_toggle(client, monkeypatch):
    _with_sure(monkeypatch)
    body = client.get("/rules/new?sender=38388").text
    assert "<th>Account</th>" in body
    assert '<th class="rg-x">Destination</th>' in body
    assert "<th>Effect</th>" in body
    # A plain rule hides Destination: the grid lacks "xfer" and the
    # destination selects are disabled, so the form sends none.
    assert '<div class="rg"' in body and '<div class="rg xfer"' not in body
    assert re.search(r'<select[^>]*name="sure_to_account_id"[^>]*\sdisabled>', body)
    assert 'onchange="ruleGrid(this)"' in body


def test_transfer_rule_opens_with_destination_shown(client, monkeypatch):
    _with_sure(monkeypatch)
    resp = _post(
        client, is_transfer="1",
        securo_account_id="acct-1", securo_to_account_id="acct-2",
    )
    assert resp.status_code == 200
    body = client.get(f"/rules/{_last_rule().id}/edit").text
    assert '<div class="rg xfer"' in body
    select = re.search(r'<select[^>]*name="securo_to_account_id"[^>]*>', body).group(0)
    assert "disabled" not in select


def test_every_picker_has_a_no_account_option(client, monkeypatch):
    _with_sure(monkeypatch)
    body = client.get("/rules/new?sender=38388").text
    # Account and destination for each of the two ledgers.
    assert body.count('<option value="">no account</option>') == 4


def test_save_with_every_account_empty_is_refused(client, monkeypatch):
    _with_sure(monkeypatch)
    before = len(client.get("/rules?sender=38388").text)
    resp = _post(client, securo_account_id="", sure_account_id="")
    assert resp.status_code == 422
    assert "Pick an account for at least one ledger." in resp.text
    # The grid, not the regex, is marked as the field at fault.
    assert '<div class="rg bad"' in resp.text
    assert 'textarea class="inp bad"' not in resp.text
    assert len(client.get("/rules?sender=38388").text) == before


def test_empty_active_account_saves_when_the_other_ledger_has_one(client, monkeypatch):
    # Both accounts are optional on their own (#24 owner decision).
    _with_sure(monkeypatch)
    resp = _post(client, securo_account_id="", sure_account_id="sure-acct-1")
    assert resp.status_code == 200
    rule = _last_rule()
    assert (rule.securo_account_id, rule.sure_account_id) == (None, "sure-acct-1")


def test_unset_ledger_shows_one_muted_row_naming_env_vars(client):
    body = client.get("/rules/new?sender=38388").text
    assert '<tr class="rg-nokey">' in body
    assert "No key set · add SURE_API_URL and SURE_API_KEY to pick an account" in body
    assert 'name="sure_account_id"' not in body


def test_sure_destination_hints_at_manual_accounts(client, monkeypatch):
    _with_sure(monkeypatch)
    body = client.get("/rules/new?sender=38388").text
    assert "Use a manual account: a bank-synced one also imports the inflow and doubles it." in body


def test_effect_column_says_what_happens_per_ledger(client, monkeypatch):
    _with_sure(monkeypatch)
    _post(client, securo_account_id="acct-1", sure_account_id="")
    body = client.get(f"/rules/{_last_rule().id}/edit").text
    securo = body[body.index('<tr data-ledger="securo">'):]
    sure = body[body.index('<tr data-ledger="sure">'):]
    assert ">Written automatically for new SMS</td>" in securo.split("</tr>")[0]
    assert "No account: writes refused" in sure.split("</tr>")[0]

    # With Sure active, Securo's account serves manual and bulk writes only.
    _set_active("sure")
    body = client.get(f"/rules/{_last_rule().id}/edit").text
    securo = body[body.index('<tr data-ledger="securo">'):].split("</tr>")[0]
    assert ">Manual and bulk writes only</td>" in securo


def test_closed_row_has_one_line_per_ledger(client, monkeypatch):
    _with_sure(monkeypatch)
    _post(client, securo_account_id="acct-1", sure_account_id="")
    body = client.get("/rules?sender=38388").text
    assert "<b>Securo</b> Everyday Card" in body
    assert '<b>Sure</b> <i class="none">no account</i>' in body


def test_closed_row_names_both_transfer_destinations(client, monkeypatch):
    _with_sure(monkeypatch)
    resp = _post(
        client, is_transfer="1",
        securo_account_id="acct-1", securo_to_account_id="acct-2",
        sure_account_id="sure-acct-1", sure_to_account_id="sure-acct-2",
    )
    assert "<b>Securo</b> Everyday Card → Savings" in resp.text
    assert "<b>Sure</b> Bank A Current → Cash pot" in resp.text


def test_closed_row_skips_an_unset_ledger(client):
    body = client.get("/rules?sender=38388").text
    assert "<b>Securo</b> Everyday Card" in body
    assert "<b>Sure</b>" not in body


def test_sure_only_transfer_rule_stays_a_transfer(client, monkeypatch):
    # Gap (a): the transfer flag is the checkbox, not Securo's destination.
    _with_sure(monkeypatch)
    resp = _post(
        client, is_transfer="1",
        sure_account_id="sure-acct-1", sure_to_account_id="sure-acct-2",
    )
    assert resp.status_code == 200
    rule = _last_rule()
    assert rule.is_transfer is True
    assert (rule.securo_account_id, rule.securo_to_account_id) == (None, None)
    assert rule.accounts_for("sure") == ("sure-acct-1", "sure-acct-2")


def test_half_filled_transfer_is_refused(client, monkeypatch):
    _with_sure(monkeypatch)
    resp = _post(
        client, is_transfer="1",
        securo_account_id="acct-1", securo_to_account_id="acct-2",
        sure_account_id="sure-acct-1",
    )
    assert resp.status_code == 422
    assert "A transfer needs both a Sure account and a Sure destination, or neither." in resp.text


def test_unticked_transfer_drops_destinations(client, monkeypatch):
    _with_sure(monkeypatch)
    _post(
        client, is_transfer="1",
        securo_account_id="acct-1", securo_to_account_id="acct-2",
    )
    rule_id = _last_rule().id
    resp = client.post(
        f"/rules/{rule_id}",
        data={"sender": "38388", "regex": VALID, "rule_type": "outflow", "securo_account_id": "acct-1"},
    )
    assert resp.status_code == 200
    rule = _last_rule()
    assert (rule.is_transfer, rule.securo_to_account_id) == (False, None)


def test_stale_sure_pick_is_refused(client, monkeypatch):
    # Gap (b): Sure picks go through ledger.refuses_pick like Securo's.
    _with_sure(monkeypatch)
    resp = _post(client, securo_account_id="acct-1", sure_account_id="sure-acct-99")
    assert resp.status_code == 422
    assert "The Sure account is no longer in Sure&#39;s list. Pick another." in resp.text


def test_disabled_sure_account_shows_and_counts_as_stale(client, monkeypatch, db_session):
    # Gap (c): Sure's list omits disabled accounts, so a rule pointing at one
    # shows the raw id as "not in Sure's list" and a save refuses it.
    _with_sure(monkeypatch)
    rule = create_rule(
        db_session, sender="38388", regex=VALID, rule_type="outflow",
        accounts={"securo": ("acct-1", ""), "sure": ("sure-acct-disabled", "")},
    )
    db_session.commit()
    body = client.get(f"/rules/{rule.id}/edit").text
    assert '<option value="sure-acct-disabled" selected>sure-acct-disabled · not in Sure\'s list</option>' in body
    resp = client.post(
        f"/rules/{rule.id}",
        data={
            "sender": "38388", "regex": VALID, "rule_type": "outflow",
            "securo_account_id": "acct-1", "sure_account_id": "sure-acct-disabled",
        },
    )
    assert resp.status_code == 422
    assert "The Sure account is no longer in Sure&#39;s list." in resp.text


def test_edit_without_a_sure_key_keeps_sure_picks(client, db_session):
    # A ledger with no key has no pickers, so a save leaves its picks alone.
    rule = create_rule(
        db_session, sender="38388", regex=VALID, rule_type="outflow",
        accounts={"securo": ("acct-1", ""), "sure": ("sure-acct-1", "")},
    )
    db_session.commit()
    resp = client.post(
        f"/rules/{rule.id}",
        data={"sender": "38388", "regex": VALID, "rule_type": "inflow", "securo_account_id": "acct-2"},
    )
    assert resp.status_code == 200
    rule = _last_rule()
    assert (rule.securo_account_id, rule.sure_account_id, rule.type) == ("acct-2", "sure-acct-1", "inflow")


def test_unloadable_list_keeps_the_saved_pick(client, monkeypatch, db_session):
    # A configured ledger whose list cannot be read sends the saved pick back.
    _with_sure(monkeypatch)
    monkeypatch.setattr(app.sure.lists, "accounts", lambda: ([], False))
    rule = create_rule(
        db_session, sender="38388", regex=VALID, rule_type="outflow",
        accounts={"securo": ("acct-1", ""), "sure": ("sure-acct-1", "")},
    )
    db_session.commit()
    body = client.get(f"/rules/{rule.id}/edit").text
    assert '<input type="hidden" name="sure_account_id" value="sure-acct-1">' in body
    assert "Sure accounts could not be loaded; the saved pick stays." in body


def test_no_ledger_key_refuses_the_save(client, monkeypatch):
    monkeypatch.delenv("SECURO_MCP_URL")
    resp = _post(client, securo_account_id="acct-1")
    assert resp.status_code == 422
    assert "No ledger has a key set" in resp.text
    assert "SECURO_MCP_URL and SECURO_MCP_TOKEN" in resp.text


def test_stale_sure_destination_is_refused(client, monkeypatch):
    _with_sure(monkeypatch)
    resp = _post(
        client, is_transfer="1",
        sure_account_id="sure-acct-1", sure_to_account_id="sure-acct-99",
    )
    assert resp.status_code == 422
    assert "The Sure destination is no longer in Sure&#39;s list. Pick another." in resp.text


def test_grid_error_marks_the_selects(client, monkeypatch):
    _with_sure(monkeypatch)
    resp = _post(client, securo_account_id="", sure_account_id="")
    assert re.search(r'name="securo_account_id"[^>]*aria-invalid="true" aria-describedby="rule-error"', resp.text)


def test_transfer_refused_when_an_unset_ledger_would_lose_its_account(client, db_session):
    # Sure has no key here, so its stored plain account has no destination
    # picker: ticking Transfer would leave Sure with no account.
    rule = create_rule(
        db_session, sender="38388", regex=VALID, rule_type="outflow",
        accounts={"securo": ("acct-1", ""), "sure": ("sure-acct-1", "")},
    )
    db_session.commit()
    resp = client.post(
        f"/rules/{rule.id}",
        data={
            "sender": "38388", "regex": VALID, "rule_type": "outflow", "is_transfer": "1",
            "securo_account_id": "acct-1", "securo_to_account_id": "acct-2",
        },
    )
    assert resp.status_code == 422
    assert "Sure has an account but no destination" in resp.text
    assert _last_rule().is_transfer is False


def test_rule_url_opens_that_rules_editor(client):
    # The per-rule URL (spec §6) opens the sender list with that editor open.
    with db_session() as session:
        second = session.query(Rule).filter(Rule.sender == "38388", Rule.position == 2).one().id

    body = client.get(f"/rules?sender=38388&rule={second}").text

    assert 'id="rule-form"' in body
    assert f'hx-post="/rules/{second}"' in body
    assert "Editing <b>rule 2 of 2</b> for 38388" in body
    assert body.count('<li class="open">') == 1


def test_rule_url_follows_the_rules_own_sender(client):
    # A stale or missing sender in the link still opens the rule's own list.
    first = _first_rule_id()

    body = client.get(f"/rules?sender=OTHER&rule={first}").text

    assert f'hx-post="/rules/{first}"' in body
    assert "Editing <b>rule 1 of 2</b> for 38388" in body


def test_rule_url_for_a_gone_rule_shows_the_list(client):
    body = client.get("/rules?sender=38388&rule=999999").text

    assert 'id="rule-form"' not in body
    assert "Everyday Card" in body


def test_rule_url_with_a_bad_id_is_404(client):
    assert client.get("/rules?sender=38388&rule=abc").status_code == 404
