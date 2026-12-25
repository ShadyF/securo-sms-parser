"""Settings page (#20): the effective configuration with secrets masked
server-side, the LLM provider status from config only, the Securo token
expiry decoded without verification, and the notification test through a
stubbed apprise. Synthetic env and obviously fake JWTs only; the repo is
public and no real token, SMS content, or ntfy server is ever involved.
"""

import base64
from datetime import datetime, timezone
import json
import time

import pytest
from fastapi.testclient import TestClient

import app.config as app_config
import app.db as app_db
import app.ledger as app_ledger
import app.sure.lists as sure_lists_module
import app.pipeline.notify as notify_module
import app.web.settings as settings_ui_module
from app.main import app

# The real reader, kept before the autouse fixture stubs it.
real_read_switch = settings_ui_module.read_switch
real_read_ledger_state = settings_ui_module.read_ledger_state
# The real ledger factories and key check, kept for the end-to-end test.
real_registry = dict(app_ledger._registry)
real_key_access = sure_lists_module.key_access

HTMX = {"hx-request": "true"}

# Synthetic environment: every value obviously fake, hosts example.internal.
ENV = {
    "DATABASE_URL": "postgresql+psycopg://securo:pg-synthetic-pass@db.example.internal:5432/securo",
    "REDIS_URL": "redis://redis.example.internal:6379/0",
    "INGEST_API_TOKEN": "ingest-synthetic-token",
    "SECURO_MCP_URL": "https://securo.example.internal/mcp",
    "SURE_API_URL": "https://sure.example.internal",
    "SURE_API_KEY": "sure-key-synthetic",
    "LLM_OPENROUTER_API_KEY": "or-key-synthetic",
    "LLM_OPENROUTER_MODEL": "example/model-large",
    "LLM_OPENROUTER_THINKING": "high",
    "LLM_OPENAI_BASE_URL": "https://llm.example.internal/v1",
    "LLM_OPENAI_API_KEY": "oa-key-synthetic",
    "LLM_OPENAI_MODEL": "example/model-small",
    "APPRISE_URLS": "ntfys://ntfy-token-synthetic@ntfy.example.internal/securo-sms",
    "PUBLIC_BASE_URL": "https://sms.example.internal",
}

SECRET_VALUES = [
    "pg-synthetic-pass",
    "ingest-synthetic-token",
    "or-key-synthetic",
    "oa-key-synthetic",
    "ntfy-token-synthetic",
    "sure-key-synthetic",
]


def fake_jwt(exp_offset_days=None, extra_claims=None):
    """An obviously synthetic JWT: alg none, fake signature, never verified."""
    header = base64.urlsafe_b64encode(
        json.dumps({"alg": "none", "typ": "JWT"}).encode()
    ).rstrip(b"=")
    claims = dict(extra_claims or {})
    if exp_offset_days is not None:
        claims["exp"] = int(time.time() + exp_offset_days * 86400)
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=")
    return ".".join([header.decode(), body.decode(), "fake-signature"])


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    # A clean, fully synthetic configuration; each test overrides what it needs.
    for name in [
        "DATABASE_URL", "REDIS_URL", "QUEUE", "INGEST_API_TOKEN",
        "SECURO_MCP_URL", "SECURO_MCP_TOKEN", "SURE_API_URL", "SURE_API_KEY",
        "LLM_OPENROUTER_API_KEY", "LLM_OPENROUTER_MODEL", "LLM_OPENROUTER_THINKING",
        "LLM_OPENAI_BASE_URL", "LLM_OPENAI_API_KEY", "LLM_OPENAI_MODEL",
        "LLM_OPENAI_THINKING",
        "APPRISE_URLS", "PUBLIC_BASE_URL",
    ]:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SECURO_MCP_TOKEN", fake_jwt(30))
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    # The synthetic DATABASE_URL points nowhere: the switch reads as on
    # unless a test opts into the real database.
    monkeypatch.setattr(settings_ui_module, "read_switch", lambda: True)
    # The same for the active ledger and rule counts: unknown, as with the
    # database down, unless a test opts into the real database.
    monkeypatch.setattr(settings_ui_module, "read_ledger_state", lambda: None)


class FakeLedger:
    """A ledger answering canned picker lists; no network at all."""

    def __init__(self, name, label, state):
        self.label = label
        self._name = name
        self._state = state

    def accounts(self):
        self._state["listed"].append(self._name)
        return self._state[self._name]["accounts"]

    def categories(self):
        self._state["listed"].append(self._name)
        return self._state[self._name]["categories"]


@pytest.fixture(autouse=True)
def ledgers(monkeypatch):
    """Both ledgers answer synthetic lists, and Sure's key is read_write.

    Tests edit the returned dict: lists[ledger][kind] = (items, available),
    and "key_access" for the Sure key's access. A ledger with its keys unset
    is never asked: the page checks the env first.
    """
    state = {
        "securo": {
            "accounts": ([{"id": "a1", "name": "Test Card"}, {"id": "a2", "name": "Test Wallet"}], True),
            "categories": ([{"id": "c1", "name": "Groceries"}], True),
        },
        "sure": {
            "accounts": ([{"id": "s1", "name": "Test Checking"}], True),
            "categories": ([{"id": "k1", "name": "Groceries"}, {"id": "k2", "name": "Rent"}], True),
        },
        "key_access": "read_write",
        "listed": [],
    }

    def factory(name, label):
        def build():
            return FakeLedger(name, label, state)

        return build

    monkeypatch.setitem(app_ledger._registry, "securo", factory("securo", "Securo"))
    monkeypatch.setitem(app_ledger._registry, "sure", factory("sure", "Sure"))
    monkeypatch.setattr(sure_lists_module, "key_access", lambda: state["key_access"])
    return state


# --- the apprise stub: records the send, answers with per-service results ---


class FakeService:
    """One NotifyResult stand-in: name, success, and a status name."""

    def __init__(self, name, ok, status="SUCCESS"):
        self.name = name
        self._ok = ok
        self.status = type("S", (), {"name": status})()

    def __bool__(self):
        return self._ok


class FakeLog:
    def __init__(self, level, message):
        self.level = level
        self.message = message


class FakeResult:
    def __init__(self, services, logs=()):
        self.results = tuple(services)
        self._logs = tuple(logs)

    def logs(self):
        return iter(self._logs)


@pytest.fixture
def apprise_stub(monkeypatch):
    """Stub apprise: records every send, answers the given result."""
    state = {"added": [], "notify": None, "result": None}

    class Recorder:
        def __init__(self, *args, **kwargs):
            pass

        def add(self, url):
            state["added"].append(url)

        def notify(self, **kwargs):
            state["notify"] = kwargs
            return state["result"]

    monkeypatch.setattr(notify_module, "Apprise", Recorder)
    state["result"] = FakeResult([FakeService("ntfy", True)])
    return state


# --- secrets never reach the browser ---


def test_secrets_are_masked_server_side(client_text, monkeypatch):
    token = fake_jwt(30)
    monkeypatch.setenv("SECURO_MCP_TOKEN", token)
    text = client_text("/settings")
    for secret in SECRET_VALUES + [token]:
        assert secret not in text, f"secret leaked: {secret}"
    assert "••••••••" in text


def test_url_without_scheme_is_fully_masked(client_text, monkeypatch):
    # Fail closed: a URL the server cannot parse never renders raw.
    monkeypatch.setenv("APPRISE_URLS", "not-a-url")
    text = client_text("/settings")
    assert "not-a-url" not in text
    assert "••••••••" in text


def test_url_keeps_host_and_user_and_masks_password(client_text):
    text = client_text("/settings")
    # The DATABASE_URL password is masked; scheme, user, host, port, path stay.
    assert "postgresql+psycopg://securo:" in text
    assert "db.example.internal:5432/securo" in text
    assert "pg-synthetic-pass" not in text
    # The apprise token (userinfo without a user) is masked, host and topic stay.
    assert "ntfy.example.internal/securo-sms" in text


def test_public_base_url_is_listed(client_text):
    text = client_text("/settings")
    assert "PUBLIC_BASE_URL" in text
    assert "https://sms.example.internal" in text


# --- LLM provider status comes from config only ---


def test_all_configured_shows_active_first_and_badge(client_text):
    text = client_text("/settings")
    assert "OpenRouter active · 2 of 2 configured" in text
    assert "All variables set" in text
    assert text.count("Configured · not used") == 1
    assert "Handles every LLM parse" in text
    assert "Used only if OpenRouter is not configured" in text
    # Thinking rows: OpenRouter set, OpenAI unset but optional, never missing.
    assert "LLM_OPENROUTER_THINKING" in text
    assert "LLM_OPENAI_THINKING" in text
    assert "optional" in text
    # The fixed OpenRouter base URL row.
    assert "https://openrouter.ai/api/v1" in text
    assert "fixed in code" in text


def test_settings_page_and_llm_providers_read_one_spec(client_text, monkeypatch):
    """The page and the worker share config.LLM_PROVIDERS: every spec entry
    renders a card in order with its variables, and the first configured
    provider is both the active card and llm_providers()[0]."""
    text = client_text("/settings")
    positions = []
    for spec in app_config.LLM_PROVIDERS:
        assert spec["label"] in text
        positions.append(text.index(spec["label"]))
        for var in (spec["base_url_var"], spec["key_var"], spec["model_var"], spec["thinking_var"]):
            if var:
                assert var in text
    assert positions == sorted(positions)

    # The fixture configures both: chain order equals spec order and the
    # first card is the active one.
    assert [p["name"] for p in app_config.llm_providers()] == [
        spec["name"] for spec in app_config.LLM_PROVIDERS
    ]
    cards = settings_ui_module.build_view()["providers"]
    assert cards[0]["state"] == "active"
    assert cards[0]["label"] == app_config.LLM_PROVIDERS[0]["label"]

    # Drop the first position: the active card and llm_providers() move
    # together to the second.
    for name in ("LLM_OPENROUTER_API_KEY", "LLM_OPENROUTER_MODEL"):
        monkeypatch.delenv(name)
    assert [p["name"] for p in app_config.llm_providers()] == ["openai"]
    cards = settings_ui_module.build_view()["providers"]
    assert [c["state"] for c in cards] == ["off", "active"]


def test_partial_providers_name_what_is_missing(client_text, monkeypatch):
    monkeypatch.delenv("LLM_OPENROUTER_API_KEY")
    monkeypatch.delenv("LLM_OPENROUTER_MODEL")
    text = client_text("/settings")
    # OpenAI-compatible is the first configured: it is active.
    assert "OpenAI-compatible active · 1 of 2" in text
    assert "Skipped: both variables are missing" in text
    assert "1 provider not configured" in text


def test_one_missing_variable_is_named(client_text, monkeypatch):
    monkeypatch.delenv("LLM_OPENROUTER_API_KEY")
    text = client_text("/settings")
    assert "Skipped: LLM_OPENROUTER_API_KEY is missing" in text


def test_no_provider_warns_and_stops_the_pipeline_copy(client_text, monkeypatch):
    for name in [
        "LLM_OPENROUTER_API_KEY", "LLM_OPENROUTER_MODEL",
        "LLM_OPENAI_BASE_URL", "LLM_OPENAI_API_KEY", "LLM_OPENAI_MODEL",
    ]:
        monkeypatch.delenv(name)
    monkeypatch.delenv("APPRISE_URLS")
    text = client_text("/settings")
    assert "No LLM provider is configured." in text
    assert "no suggestion, no retry" in text
    assert "None configured" in text
    assert "APPRISE_URLS not set" in text
    assert "Notifications are off." in text
    assert "2 problems" in text
    assert "No LLM provider · notifications off" in text
    # The test button is off and says why.
    assert "disabled" in text
    assert "A test needs at least one apprise target." in text


def test_settings_is_the_active_rail_item(client_text):
    text = client_text("/settings")
    assert 'href="/settings" class="on"' in text
    assert 'aria-current="page"' in text


# --- Securo token expiry, decoded server-side without verification ---


def test_token_expiry_shown_when_fresh(client_text, monkeypatch):
    monkeypatch.setenv("SECURO_MCP_TOKEN", fake_jwt(31))
    text = client_text("/settings")
    assert "expires" in text and "in 30 days" in text
    # Far from expiry: no amber warning.
    assert "class=\"why amb\"" not in text.split('id="ledgers"')[1].split("</section>")[0]


def test_token_expiry_amber_under_14_days(client_text, monkeypatch):
    monkeypatch.setenv("SECURO_MCP_TOKEN", fake_jwt(6))
    text = client_text("/settings")
    section = text.split('id="ledgers"')[1].split("</section>")[0]
    assert "in 5 days" in section
    assert "why amb" in section
    # The index row reflects the amber warning too.
    assert "Securo token expires in 5 days" in text


def test_token_expiry_handles_non_jwt_and_missing_exp(client_text, monkeypatch):
    monkeypatch.setenv("SECURO_MCP_TOKEN", "not-a-jwt")
    text = client_text("/settings")
    assert "expires" not in text.split('id="ledgers"')[1].split("</section>")[0]
    monkeypatch.setenv("SECURO_MCP_TOKEN", fake_jwt(extra_claims={"sub": "x"}))
    text = client_text("/settings")
    assert "set · JWT" in text
    assert "expires" not in text.split('id="ledgers"')[1].split("</section>")[0]


def test_expired_token_reads_expired(client_text, monkeypatch):
    monkeypatch.setenv("SECURO_MCP_TOKEN", fake_jwt(-2))
    text = client_text("/settings")
    section = text.split('id="ledgers"')[1].split("</section>")[0]
    assert "expired 2 days ago" in section


# --- the Ledgers table (variant C) ---


def ledger_row(text, name):
    # One table row of the Ledgers section, by its data-ledger key.
    section = text.split('id="ledgers"')[1].split("</section>")[0]
    return section.split(f'data-ledger="{name}"')[1].split("</tr>")[0]


def test_ledgers_table_shows_keys_and_list_sizes(client_text):
    text = client_text("/settings")
    securo, sure = ledger_row(text, "securo"), ledger_row(text, "sure")

    assert "URL + token" in securo and "2 accounts · 1 category" in securo
    assert "URL + key" in sure and "1 account · 2 categories" in sure
    assert "read-only" not in sure
    # The Ledgers row replaces the Securo MCP row in the index.
    assert "Securo and Sure keys set" in text
    assert "Securo MCP" not in text
    assert "set · read_write" in text


def test_read_only_sure_key_is_flagged(client_text, ledgers):
    ledgers["key_access"] = "read_only"
    text = client_text("/settings")

    assert "read-only key" in ledger_row(text, "sure")
    assert "The Sure key is read-only." in text
    assert "set · read-only" in text
    assert "Sure key is read-only" in text.split("</ul>")[0]  # the index row
    assert "1 problem" in text


def test_unknown_sure_scope_is_not_flagged(client_text, ledgers):
    ledgers["key_access"] = None
    text = client_text("/settings")

    section = text.split('id="ledgers"')[1].split("</section>")[0]
    assert "read-only" not in section
    assert "set · scope unknown" in section


def test_refused_sure_key_is_flagged(client_text, ledgers):
    ledgers["key_access"] = "refused"
    text = client_text("/settings")

    assert "key refused" in ledger_row(text, "sure")
    assert "Sure refused the key." in text
    assert "set · refused by Sure" in text
    assert "Sure refused the key" in text.split("</ul>")[0]  # the index row
    assert "1 problem" in text


def test_read_only_key_flagged_against_the_stub_sure_server(client_text, monkeypatch):
    """End to end: the real Sure client reads the stub's lists and usage."""
    from helpers import serve_stub
    from stubs.stub_sure import SureStubState, make_sure_app

    # The real Sure ledger and key check, against a stub with a read key.
    for name, factory in real_registry.items():
        monkeypatch.setitem(app_ledger._registry, name, factory)
    monkeypatch.setattr(sure_lists_module, "key_access", real_key_access)
    state = SureStubState(key="sure-key-synthetic")
    state.scopes = ["read"]
    state.accounts = [{"id": f"s{n}", "name": f"Test Account {n}"} for n in range(120)]
    state.categories = [{"id": "k1", "name": "Groceries"}]
    thread, server, port = serve_stub(make_sure_app(state))
    try:
        monkeypatch.setenv("SURE_API_URL", f"http://127.0.0.1:{port}")
        monkeypatch.setenv("SECURO_MCP_URL", "")
        text = client_text("/settings")
    finally:
        server.should_exit = True
        thread.join(timeout=5)

    sure = ledger_row(text, "sure")
    assert "read-only key" in sure
    assert "120 accounts · 1 category" in sure
    assert "The Sure key is read-only." in text


def test_unavailable_lists_are_amber_not_zero(client_text, ledgers):
    ledgers["sure"]["accounts"] = ([], False)
    text = client_text("/settings")

    assert "lists unavailable" in ledger_row(text, "sure")
    assert "Sure lists unavailable" in text


@pytest.mark.parametrize(
    "unset, keyed",
    [
        (("SURE_API_URL", "SURE_API_KEY"), "securo"),
        (("SECURO_MCP_URL", "SECURO_MCP_TOKEN"), "sure"),
    ],
)
def test_one_ledger_unset_is_not_a_problem(client_text, ledgers, monkeypatch, unset, keyed):
    for name in unset:
        monkeypatch.delenv(name)
    text = client_text("/settings")
    other = "sure" if keyed == "securo" else "securo"

    # The unset ledger reads "not set" and is never asked for its lists.
    assert "not set" in ledger_row(text, other)
    assert "—" in ledger_row(text, other)
    assert "problem" not in text.split('class="meta"')[1].split("</div>")[0]
    assert other not in ledgers["listed"] and keyed in ledgers["listed"]
    assert "key set · " in text and "not configured" in text


def test_no_ledger_at_all_is_a_problem(client_text, monkeypatch):
    for name in ("SECURO_MCP_URL", "SECURO_MCP_TOKEN", "SURE_API_URL", "SURE_API_KEY"):
        monkeypatch.delenv(name)
    text = client_text("/settings")

    assert "No ledger key set" in text
    assert "no ledger key set" in text


def test_a_half_set_ledger_names_its_missing_variable(client_text, monkeypatch):
    monkeypatch.delenv("SURE_API_KEY")
    text = client_text("/settings")

    assert "SURE_API_KEY not set" in ledger_row(text, "sure")
    assert "SURE_API_KEY missing" in text


# --- the notification test ---


def test_notify_test_sends_normal_priority_10s_timeout_and_deep_link(
    client, apprise_stub
):
    response = client.post("/settings/notify-test", headers=HTMX)
    assert response.status_code == 200
    call = apprise_stub["notify"]
    assert call["title"] == "Test from Securo SMS"
    assert call["body"] == "Settings test from the Securo SMS parser."
    assert call["timeout"] == 10
    assert "priority=default" in apprise_stub["added"][0]
    assert "click=https%3A%2F%2Fsms.example.internal%2Fsettings" in apprise_stub["added"][0]
    assert "Sent." in response.text
    assert "1 target" in response.text
    assert 'role="status"' in response.text


def test_notify_test_reports_apprise_failure_with_reason(client, apprise_stub):
    apprise_stub["result"] = FakeResult(
        [FakeService("ntfy", False, status="FAILURE")],
        logs=[FakeLog("WARNING", "HTTP 403 Forbidden")],
    )
    response = client.post("/settings/notify-test", headers=HTMX)
    assert response.status_code == 200
    assert "Not sent." in response.text
    assert "1 of 1 targets" in response.text
    assert "ntfy: HTTP 403 Forbidden" in response.text
    assert 'role="alert"' in response.text


def test_notify_test_without_targets_says_so(client, monkeypatch):
    monkeypatch.delenv("APPRISE_URLS")
    response = client.post("/settings/notify-test", headers=HTMX)
    assert response.status_code == 200
    assert "No apprise target is configured." in response.text
    assert 'role="alert"' in response.text


def test_notify_test_without_js_redirects_to_the_page(client, apprise_stub):
    response = client.post("/settings/notify-test", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/settings?test=sent")
    # The page then shows the result in place.
    page = client.get("/settings?test=sent").text
    assert "Sent." in page
    assert "test sent" in page  # the index row records it


def test_notify_test_failure_redirect_carries_the_reason(client, apprise_stub):
    apprise_stub["result"] = FakeResult(
        [FakeService("ntfy", False, status="FAILURE")],
        logs=[FakeLog("WARNING", "HTTP 403 Forbidden")],
    )
    response = client.post("/settings/notify-test", follow_redirects=False)
    assert response.status_code == 303
    assert "test=failed" in response.headers["location"]
    page = client.get(response.headers["location"]).text
    assert "Not sent." in page
    assert "HTTP 403 Forbidden" in page


# --- the rest of the page ---


def test_storage_and_queue_rows(client_text):
    text = client_text("/settings")
    assert "DATABASE_URL" in text and "REDIS_URL" in text
    assert "Postgres, Redis, queue default" in text
    assert "POST /sms-transaction" in text
    assert "fixed path" in text


def test_apprise_target_count(client_text, monkeypatch):
    monkeypatch.setenv(
        "APPRISE_URLS",
        "ntfys://t1@ntfy.example.internal/securo-sms, ntfys://t2@ntfy.example.internal/securo-sms",
    )
    text = client_text("/settings")
    assert "2 apprise targets" in text
    assert "2 targets" in text


def test_missing_ingest_token_is_reported(client_text, monkeypatch):
    monkeypatch.delenv("INGEST_API_TOKEN")
    text = client_text("/settings")
    assert "INGEST_API_TOKEN not set" in text
    assert "1 problem" in text


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture
def client_text(client):
    def get(url):
        response = client.get(url)
        assert response.status_code == 200
        return response.text

    return get


# --- the LLM categorization switch (#21 follow-up) ---


def test_categorization_switch_turns_off_and_on(client, db_session, database_url, monkeypatch):
    # The switch lives in the database: point the app back at the real one,
    # on a fresh engine, and read the switch for real.
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setattr(app_db, "_engine", None)
    monkeypatch.setattr(app_db, "_session_factory", None)
    monkeypatch.setattr(settings_ui_module, "read_switch", real_read_switch)
    page = client.get("/settings").text
    assert "Categorization on" in page  # on by default

    # An unticked checkbox posts nothing: the switch turns off.
    resp = client.post("/settings/categorize", data={}, follow_redirects=False)
    assert resp.status_code == 303
    page = client.get("/settings").text
    assert "Categorization off" in page
    assert "No categories are set" in page
    assert 'name="llm" value="on" checked' not in page

    client.post("/settings/categorize", data={"llm": "on"})
    assert "Categorization on" in client.get("/settings").text


# --- the active-ledger switch (#37) ---


@pytest.fixture
def real_db(db_session, database_url, monkeypatch):
    """The app back on the real database, with the ledger state read for real."""
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setattr(app_db, "_engine", None)
    monkeypatch.setattr(app_db, "_session_factory", None)
    monkeypatch.setattr(settings_ui_module, "read_ledger_state", real_read_ledger_state)
    return db_session


def _rule(session, rule_id, sender, securo=None, sure=None):
    from app.models import Rule

    session.add(
        Rule(
            id=rule_id, sender=sender, position=1, regex="synthetic", type="outflow",
            securo_account_id=securo, sure_account_id=sure,
        )
    )
    session.commit()


def _ledger_row(page, name):
    # The table row of one ledger, up to the end of that row.
    start = page.index(f'data-ledger="{name}"')
    return page[start : page.index("</tr>", start)]


def _stored_active(session):
    from app.models import AppSetting

    session.expire_all()
    row = session.get(AppSetting, "active_ledger")
    return row.value if row else None


def test_both_keys_show_active_badge_and_make_active(client_text, real_db):
    _rule(real_db, 1, "ALERTS-BANK", securo="a1", sure="s1")

    page = client_text("/settings")

    # Securo is the default active ledger; Sure offers the switch.
    assert "Rules with an account" in page and "New SMS" in page
    assert "Active</span>" in _ledger_row(page, "securo")
    assert "Make active" not in _ledger_row(page, "securo")
    assert 'action="/settings/active-ledger"' in _ledger_row(page, "sure")
    assert 'value="sure"' in _ledger_row(page, "sure")
    assert "1 of 1" in _ledger_row(page, "sure")


def test_switch_with_every_rule_covered_switches_at_once(client, client_text, real_db):
    _rule(real_db, 1, "ALERTS-BANK", securo="a1", sure="s1")

    resp = client.post("/settings/active-ledger", data={"ledger": "sure"}, follow_redirects=False)

    assert resp.status_code == 303
    assert resp.headers["location"] == "/settings#ledgers"
    assert _stored_active(real_db) == "sure"
    page = client_text("/settings")
    assert "Active</span>" in _ledger_row(page, "sure")
    assert "Make active" in _ledger_row(page, "securo")


def test_switch_warns_and_lists_rules_without_an_account(client, client_text, real_db):
    _rule(real_db, 7, "ALERTS-BANK", securo="a1", sure=None)
    _rule(real_db, 8, "OTHER-BANK", securo="a2", sure="s1")

    # The first click does not switch: it asks for the warning.
    resp = client.post("/settings/active-ledger", data={"ledger": "sure"}, follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/settings?switch=sure#ledgers"
    assert _stored_active(real_db) is None

    # The warning names the rule with no Sure account and links to it.
    page = client_text("/settings?switch=sure")
    assert "1 rule has no Sure account." in page
    assert "/rules?sender=ALERTS-BANK&amp;rule=7" in page
    assert "Rule #7 · ALERTS-BANK" in page
    assert "Rule #8" not in page
    assert 'name="confirm" value="yes"' in page
    assert "1 of 2" in _ledger_row(page, "sure")
    assert "1 of 2 rules have no Sure account" in page

    # Confirming switches anyway.
    client.post("/settings/active-ledger", data={"ledger": "sure", "confirm": "yes"})
    assert _stored_active(real_db) == "sure"
    assert "rule has no Sure account." not in client_text("/settings?switch=sure")


def test_one_key_locks_the_active_ledger(client, client_text, real_db, monkeypatch):
    monkeypatch.delenv("SURE_API_URL")
    monkeypatch.delenv("SURE_API_KEY")

    page = client_text("/settings")

    # Securo is the only key: a locked badge and no switch anywhere.
    assert "Active · only key" in _ledger_row(page, "securo")
    assert "needs a key" in _ledger_row(page, "sure")
    assert 'action="/settings/active-ledger"' not in page

    # A forged switch to the unset ledger stores nothing.
    resp = client.post(
        "/settings/active-ledger", data={"ledger": "sure", "confirm": "yes"}, follow_redirects=False
    )
    assert resp.status_code == 303
    assert _stored_active(real_db) is None


def test_only_sure_key_makes_sure_active_and_locked(client_text, real_db, monkeypatch):
    monkeypatch.delenv("SECURO_MCP_URL")
    monkeypatch.delenv("SECURO_MCP_TOKEN")

    page = client_text("/settings")

    assert "Active · only key" in _ledger_row(page, "sure")
    assert "needs a key" in _ledger_row(page, "securo")


def test_unknown_ledger_is_ignored(client, real_db):
    resp = client.post(
        "/settings/active-ledger", data={"ledger": "elsewhere", "confirm": "yes"},
        follow_redirects=False,
    )

    assert resp.status_code == 303
    assert _stored_active(real_db) is None


def test_database_down_hides_the_switch(client_text):
    page = client_text("/settings")

    # With both keys set the stored choice is unknown: no ledger claims
    # Active, and no switch is offered.
    for name in ("securo", "sure"):
        assert "Active</span>" not in _ledger_row(page, name)
        assert "unknown · database down" in _ledger_row(page, name)
    assert 'action="/settings/active-ledger"' not in page


def test_database_down_still_shows_the_one_key_lock(client_text, monkeypatch):
    monkeypatch.delenv("SURE_API_URL")
    monkeypatch.delenv("SURE_API_KEY")

    page = client_text("/settings")

    # One key decides the active ledger without the database.
    assert "Active · only key" in _ledger_row(page, "securo")


def test_categorization_note_limits_transfers_to_securo(client_text):
    page = client_text("/settings")

    assert "The Transfers category applies to Securo only" in page
    assert "Sure transfers never take a category" in page
