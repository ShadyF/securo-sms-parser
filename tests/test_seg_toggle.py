"""The Inflow/Outflow segmented toggle (regression: stuck highlight).

The highlight used to come only from the `on` class Jinja renders, so clicking
a label checked the radio but nothing moved the highlight (owner report:
"the inflow / outflow button isn't working"). Two seams pin the fix: the
stylesheet must drive the .seg highlight from the checked radio, and each
page's server-rendered fragment must mark the checked radio from the stored
or suggested type.
"""

from pathlib import Path
import re

import pytest
from fastapi.testclient import TestClient

import app.main as main_module
import app.rules_ui
import app.suggestions_ui
from app.db import db_session
from app.models import LlmParse, Message, Suggestion
from app.rules_admin import create_rule

# Synthetic; the repo is public, never real account names or ids.
ACCOUNTS = [{"id": "acct-1", "name": "Everyday Card"}]
CATEGORIES = [{"id": "cat-1", "name": "Groceries"}]
REGEX = r"pay (?P<amount>[\d.]+) to (?P<description>.+)"
SENDER = "38388"
BODY = "pay 12.00 to CAFE on 15-06-26"

CSS_PATH = Path(__file__).resolve().parents[1] / "app" / "static" / "app.css"
SEG_RE = re.compile(r'<div class="seg".*?</div>', re.S)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("SECURO_MCP_URL", "http://stub/mcp")
    monkeypatch.setenv("SECURO_MCP_TOKEN", "t")
    monkeypatch.setattr(app.rules_ui, "get_accounts", lambda client, now=None: ACCOUNTS)
    monkeypatch.setattr(app.rules_ui, "get_categories", lambda client, now=None: CATEGORIES)
    monkeypatch.setattr(app.suggestions_ui, "_accounts", lambda: (ACCOUNTS, True))
    monkeypatch.setattr(app.suggestions_ui, "_categories", lambda: (CATEGORIES, True))


def test_seg_highlight_follows_the_checked_radio():
    # A click checks the radio but never re-renders, so the highlight has to
    # key off input:checked; a render-time class alone left it stuck.
    css = CSS_PATH.read_text()
    assert ".seg label:has(input:checked)" in css
    # The render-time class rule is gone with it: a stale class kept the old
    # label lit after a click.
    assert ".seg label.on" not in css


def test_rules_editor_marks_the_stored_type_checked(db_session):
    rule = create_rule(
        db_session, sender=SENDER, regex=REGEX, account_id="acct-1", rule_type="inflow"
    )
    db_session.commit()
    body = TestClient(main_module.app).get(f"/rules/{rule.id}/edit").text
    seg = SEG_RE.search(body).group(0)
    assert 'value="inflow" checked' in seg
    assert 'value="outflow" checked' not in seg
    # The highlight must come from :has(input:checked), not a rendered class:
    # a stale class would keep the old label lit after a click.
    assert "<label class=" not in seg


def test_suggestion_detail_marks_the_suggested_type_checked(db_session):
    message = Message(sender=SENDER, body=BODY, status="suggestion")
    db_session.add(message)
    db_session.flush()
    parse = LlmParse(message_id=message.id, provider="stub", parsed={"proposed_regex": REGEX})
    db_session.add(parse)
    db_session.flush()
    suggestion = Suggestion(
        parse_id=parse.id,
        proposed_regex=REGEX,
        suggested_account_id="acct-1",
        suggested_type="inflow",
        verdict="new",
        status="pending",
    )
    db_session.add(suggestion)
    db_session.commit()
    body = TestClient(main_module.app).get(f"/suggestions/{suggestion.id}").text
    seg = SEG_RE.search(body).group(0)
    assert 'value="inflow" checked' in seg
    assert 'value="outflow" checked' not in seg
    assert "<label class=" not in seg


def test_playground_save_error_keeps_the_picked_type(db_session):
    # A rejected save re-renders sections 2-4 from the submitted type; the
    # checked radio — and with it the :has highlight — must follow the pick.
    body = TestClient(main_module.app).post(
        "/rules/playground/save",
        data={
            "sender": SENDER,
            "body": BODY,
            "regex": REGEX,
            "account_id": "",
            "rule_type": "inflow",
        },
    ).text
    seg = SEG_RE.search(body).group(0)
    assert 'value="inflow" checked' in seg
    assert "<label class=" not in seg