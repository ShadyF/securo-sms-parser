"""Either ledger may be unconfigured: the app starts and serves its pages
with any combination of Securo and Sure keys, and an unset ledger is never
called. Synthetic env only; configured ledgers point at a closed loopback
port, so no real ledger is ever contacted.
"""

import pytest
from fastapi.testclient import TestClient

import app.config as app_config
import app.ledger as app_ledger
import app.web.settings as settings_ui_module
from app.main import app

# A closed loopback port: a configured ledger fails fast, never hangs.
CLOSED = "http://127.0.0.1:9"

SECURO_ENV = {"SECURO_MCP_URL": f"{CLOSED}/mcp", "SECURO_MCP_TOKEN": "securo-token-synthetic"}
SURE_ENV = {"SURE_API_URL": CLOSED, "SURE_API_KEY": "sure-key-synthetic"}

COMBINATIONS = [
    pytest.param((), id="neither"),
    pytest.param(("securo",), id="securo-only"),
    pytest.param(("sure",), id="sure-only"),
    pytest.param(("securo", "sure"), id="both"),
]


@pytest.fixture
def keyed(monkeypatch, request):
    """Set the env for the ledgers named by the test's parameter only."""
    names = request.param
    for env in (SECURO_ENV, SURE_ENV):
        for var in env:
            monkeypatch.delenv(var, raising=False)
    for name in names:
        for var, value in (SECURO_ENV if name == "securo" else SURE_ENV).items():
            monkeypatch.setenv(var, value)
    # The settings switch needs a database; this test is about the ledgers.
    monkeypatch.setattr(settings_ui_module, "read_switch", lambda: True)
    return names


@pytest.mark.parametrize("keyed", COMBINATIONS, indirect=True)
def test_app_starts_and_serves_with_any_combination(keyed):
    client = TestClient(app)

    assert client.get("/health").json() == {"status": "ok"}
    assert client.get("/settings").status_code == 200


@pytest.mark.parametrize("keyed", COMBINATIONS, indirect=True)
def test_configured_matches_the_env(keyed):
    assert app_config.securo_configured() is ("securo" in keyed)
    assert app_config.sure_configured() is ("sure" in keyed)
    assert [n for n in app_ledger.LEDGERS if app_ledger.configured(n)] == list(keyed)


@pytest.mark.parametrize("keyed", COMBINATIONS, indirect=True)
def test_every_ledger_answers_its_lists_without_raising(keyed):
    # A configured ledger behind a closed port and an unset ledger both read
    # as unavailable; neither raises into a page.
    for name in app_ledger.LEDGERS:
        target = app_ledger.get(name)
        assert target.accounts() == ([], False)
        assert target.categories() == ([], False)


@pytest.mark.parametrize("keyed", COMBINATIONS, indirect=True)
def test_rules_page_renders_with_any_combination(keyed, db_session, database_url, monkeypatch):
    # The rules page reads the account pickers through the seam.
    monkeypatch.setenv("DATABASE_URL", database_url)

    assert TestClient(app).get("/rules").status_code == 200
