"""LLM suggestions from the active ledger (#43, spec §7, decision #29).

The LLM sees only the active ledger's account and category lists, and
approving a suggestion (or saving a playground rule) fills that ledger's
account while the other ledger stays "no account". A credential refusal
while reading those lists joins that ledger's auth episode. Both ledgers are
in-process stubs swapped into app.ledger's registry; a stub records every
list read, so a read of the wrong ledger shows up. Synthetic accounts,
categories and SMS only; the repo is public.
"""

import json

import pytest
from fastapi.testclient import TestClient

import app.config
import app.ledger
import app.main as main_module
import app.pipeline.jobs as jobs
import app.pipeline.notify
import app.sure.client
import app.web.inbox.routes as routes
from helpers import serve_stub
from stubs.stub_sure import SureStubState, make_sure_app
from app.models import LlmParse, Message, Rule, Suggestion
from app.pipeline import approval, auth_episode
from app.rules.admin import RuleError

PROVIDER = {"name": "stub", "base_url": "http://stub", "model": "m", "api_key": "k"}
SENDER = "SYNTH-BANK"
BODY = "Card 1234 charged 500.00 USD at CAFE on 15-06-26"
REGEX = (
    r"charged (?P<amount>[\d.]+) (?P<currency>\w{3}) at (?P<payee>.+) "
    r"on (?P<day>\d{2})-(?P<month>\d{2})-(?P<year>\d{2,4})"
)


class StubLedger:
    """One ledger's fixed lists; records which lists were read."""

    def __init__(self, name, label, prefix):
        self.name = name
        self.label = label
        self.account_list = [
            {"id": f"{prefix}-acct-1", "name": f"{label} Everyday"},
            {"id": f"{prefix}-acct-2", "name": f"{label} Savings"},
        ]
        self.category_list = [{"id": f"{prefix}-cat-1", "name": f"{label} Dining"}]
        self.reads = []
        self.lists_error = None
        self.available = True

    def accounts(self):
        self.reads.append("accounts")
        return (self.account_list, True) if self.available else ([], False)

    def categories(self):
        self.reads.append("categories")
        return self.category_list, True

    def reference_lists(self):
        self.reads.append("reference_lists")
        if self.lists_error is not None:
            raise self.lists_error
        return self.category_list, self.account_list

    def transfer_category_id(self, categories):
        return None

    def write(self, transaction, message_id, check_existing, claimed):
        raise AssertionError("suggestions never write")


@pytest.fixture
def ledgers(monkeypatch):
    """Both ledgers stubbed; no real endpoint is configured."""
    for name in ("SECURO_MCP_URL", "SECURO_MCP_TOKEN", "SURE_API_URL", "SURE_API_KEY"):
        monkeypatch.delenv(name, raising=False)

    # One stub per ledger key, the same instance for every lookup.
    stubs = {
        app.ledger.SECURO: StubLedger(app.ledger.SECURO, "Securo", "securo"),
        app.ledger.SURE: StubLedger(app.ledger.SURE, "Sure", "sure"),
    }
    for key, stub in stubs.items():
        monkeypatch.setitem(app.ledger._registry, key, lambda stub=stub: stub)

    # The suggestion notifications stay in-process.
    monkeypatch.setattr(app.pipeline.notify, "push", lambda *args, **kwargs: None)
    return stubs


def keys(monkeypatch, *, securo: bool, sure: bool):
    """Pretend these ledgers have their keys set."""
    monkeypatch.setattr(app.config, "securo_configured", lambda: securo)
    monkeypatch.setattr(app.config, "sure_configured", lambda: sure)


def answer(account: str) -> str:
    """A provider answer naming ``account`` from the prompt's list."""
    return json.dumps(
        {
            "verdict": "format_variation",
            "kind": "outflow",
            "amount": 500.0,
            "currency": "USD",
            "date": "2026-06-15",
            "payee": "CAFE",
            "category": None,
            "proposed_category": None,
            "account": account,
            "proposed_regex": REGEX,
        }
    )


@pytest.fixture
def prompts(monkeypatch):
    """Capture each prompt the parse job sends; answer from ``replies``."""
    sent = []
    replies = []
    monkeypatch.setattr(jobs.config, "llm_providers", lambda: [PROVIDER])

    def chat(provider, messages):
        sent.append(messages[-1]["content"])
        return replies.pop(0) if replies else answer("")

    monkeypatch.setattr(jobs.llm, "chat", chat)
    return sent, replies


def unmatched(session) -> int:
    """An accepted SMS no rule matches, bound for the LLM fallback."""
    message = Message(sender=SENDER, body=BODY, status="accepted")
    session.add(message)
    session.commit()
    return message.id


# The LLM sees only the active ledger's account list.


def test_sure_active_prompt_carries_only_sure_lists(db_session, ledgers, prompts, monkeypatch):
    # Both keys set and Sure stored as the active ledger.
    keys(monkeypatch, securo=True, sure=True)
    db_session.add(app.models.AppSetting(key=app.ledger.ACTIVE_LEDGER_KEY, value="sure"))
    db_session.commit()
    sent, replies = prompts
    replies.append(answer("Sure Savings"))

    jobs.parse_message(unmatched(db_session))

    # The prompt names Sure's lists and nothing from Securo's.
    [prompt] = sent
    assert "Sure accounts: Sure Everyday, Sure Savings" in prompt
    assert "Sure categories: Sure Dining" in prompt
    assert "Securo" not in prompt
    assert ledgers[app.ledger.SECURO].reads == []

    # The suggestion proposes the Sure account the LLM named.
    suggestion = db_session.query(Suggestion).one()
    assert suggestion.suggested_account_id == "sure-acct-2"


def test_securo_active_prompt_never_reads_sure(db_session, ledgers, prompts, monkeypatch):
    # Both keys set and nothing stored: Securo is the active ledger.
    keys(monkeypatch, securo=True, sure=True)
    sent, replies = prompts
    replies.append(answer("Securo Everyday"))

    jobs.parse_message(unmatched(db_session))

    # Securo's lists only; Sure is never read.
    [prompt] = sent
    assert "Securo accounts: Securo Everyday, Securo Savings" in prompt
    assert "Sure" not in prompt
    assert ledgers[app.ledger.SURE].reads == []
    assert db_session.query(Suggestion).one().suggested_account_id == "securo-acct-1"


def test_other_ledger_account_name_is_not_suggested(db_session, ledgers, prompts, monkeypatch):
    # An answer naming the inactive ledger's account maps to no id.
    keys(monkeypatch, securo=False, sure=True)
    _sent, replies = prompts
    replies.append(answer("Securo Everyday"))

    jobs.parse_message(unmatched(db_session))

    assert db_session.query(Suggestion).one().suggested_account_id is None


# Approving fills the active ledger's account; the other stays "no account".


def seed_suggestion(session, account=None) -> int:
    """One pending suggestion with its message and parse row."""
    message = Message(sender=SENDER, body=BODY, status="suggestion")
    session.add(message)
    session.flush()
    parse = LlmParse(message_id=message.id, provider="stub", parsed={"proposed_regex": REGEX})
    session.add(parse)
    session.flush()
    suggestion = Suggestion(
        parse_id=parse.id,
        proposed_regex=REGEX,
        suggested_account_id=account,
        suggested_type="outflow",
        suggested_category="",
        verdict="format_variation",
        status="pending",
    )
    session.add(suggestion)
    session.commit()
    return suggestion.id


def test_approval_on_sure_only_install_fills_sure(db_session, ledgers, monkeypatch):
    keys(monkeypatch, securo=False, sure=True)
    suggestion_id = seed_suggestion(db_session, "sure-acct-1")

    # Approve with no ledger pinned: the active one (Sure) takes the pick.
    result = approval.approve_suggestion(
        db_session, suggestion_id, account_id="sure-acct-1", regex=REGEX, rule_type="outflow"
    )

    # Only Sure's account is filled; Securo stays "no account".
    rule = db_session.query(Rule).one()
    assert (rule.sure_account_id, rule.sure_to_account_id) == ("sure-acct-1", None)
    assert (rule.securo_account_id, rule.securo_to_account_id) == (None, None)
    assert rule.is_transfer is False
    assert result["ledger"] == "sure"


def test_approval_fills_securo_and_leaves_sure_blank(db_session, ledgers, monkeypatch):
    # Both keys set and nothing stored: Securo is the active ledger.
    keys(monkeypatch, securo=True, sure=True)
    suggestion_id = seed_suggestion(db_session)

    # A transfer pick fills both Securo columns.
    approval.approve_suggestion(
        db_session,
        suggestion_id,
        account_id="securo-acct-1",
        to_account_id="securo-acct-2",
        regex=REGEX,
        rule_type="outflow",
    )

    # Sure stays "no account" on both columns.
    rule = db_session.query(Rule).one()
    assert (rule.securo_account_id, rule.securo_to_account_id) == ("securo-acct-1", "securo-acct-2")
    assert (rule.sure_account_id, rule.sure_to_account_id) == (None, None)
    assert rule.is_transfer is True


def test_approval_without_account_names_the_active_ledger(db_session, ledgers, monkeypatch):
    keys(monkeypatch, securo=False, sure=True)
    suggestion_id = seed_suggestion(db_session)

    # The refusal names the ledger whose account is missing.
    with pytest.raises(RuleError, match="Pick a Sure account"):
        approval.approve_suggestion(
            db_session, suggestion_id, account_id="", regex=REGEX, rule_type="outflow"
        )


@pytest.fixture
def client(db_session, monkeypatch):
    # The re-run parse jobs are recorded instead of queued in Redis.
    monkeypatch.setattr(routes.jobs, "enqueue_parse", lambda message_id: None)
    return TestClient(main_module.app)


def test_review_pane_offers_the_active_ledger(client, db_session, ledgers, monkeypatch):
    keys(monkeypatch, securo=False, sure=True)
    suggestion_id = seed_suggestion(db_session, "sure-acct-2")

    body = client.get(f"/suggestions/{suggestion_id}").text

    # The picker lists Sure's accounts with the suggestion preselected, and
    # the form carries the ledger it lists.
    assert "Sure account" in body
    assert "Approving writes this to Sure" in body
    assert 'value="sure-acct-2" selected' in body
    assert "securo-acct-1" not in body
    assert '<input type="hidden" name="ledger" value="sure">' in body
    assert 'Other ledgers stay "no account"' in body


def test_review_pane_blanks_a_pick_from_the_other_ledger(client, db_session, ledgers, monkeypatch):
    # Suggested while Securo was active; Sure is active now.
    keys(monkeypatch, securo=False, sure=True)
    suggestion_id = seed_suggestion(db_session, "securo-acct-1")

    body = client.get(f"/suggestions/{suggestion_id}").text

    # The foreign id is not in Sure's list, so nothing is preselected.
    assert "Pick a Sure account" in body
    assert "selected>Sure" not in body


def test_approve_route_saves_the_active_ledger_account(client, db_session, ledgers, monkeypatch):
    keys(monkeypatch, securo=False, sure=True)
    suggestion_id = seed_suggestion(db_session, "sure-acct-1")

    response = client.post(
        f"/suggestions/{suggestion_id}/approve",
        data={"regex": REGEX, "rule_type": "outflow", "account_id": "sure-acct-1", "ledger": "sure"},
        headers={"HX-Request": "true"},
    )

    # The outcome names Sure's delivery, and the rule has Sure's account only.
    assert response.status_code == 200
    assert "Sure delivery" in response.text
    db_session.expire_all()
    rule = db_session.query(Rule).one()
    assert (rule.sure_account_id, rule.securo_account_id) == ("sure-acct-1", None)


def test_approve_route_refuses_the_other_ledgers_account(client, db_session, ledgers, monkeypatch):
    keys(monkeypatch, securo=False, sure=True)
    suggestion_id = seed_suggestion(db_session)

    # A Securo id posted while Sure's list is live is a stale pick.
    response = client.post(
        f"/suggestions/{suggestion_id}/approve",
        data={"regex": REGEX, "rule_type": "outflow", "account_id": "securo-acct-1"},
        headers={"HX-Request": "true"},
    )

    assert response.status_code == 422
    assert "Sure account is required." in response.text
    assert db_session.query(Rule).count() == 0


def test_playground_save_fills_the_active_ledger(client, db_session, ledgers, monkeypatch):
    keys(monkeypatch, securo=False, sure=True)

    # The save answers with an HTMX redirect to the sender's rules.
    response = client.post(
        "/rules/playground/save",
        data={
            "sender": SENDER,
            "body": BODY,
            "regex": REGEX,
            "account_id": "sure-acct-1",
            "rule_type": "outflow",
        },
        follow_redirects=False,
    )

    assert response.status_code == 200
    assert response.headers["HX-Redirect"] == f"/rules?sender={SENDER}"
    # Only Sure's account is filled.
    rule = db_session.query(Rule).one()
    assert (rule.sure_account_id, rule.securo_account_id) == ("sure-acct-1", None)


def test_playground_save_section_lists_the_active_ledger(client, db_session, ledgers, monkeypatch):
    keys(monkeypatch, securo=False, sure=True)

    body = client.get("/rules/playground").text

    # The save section lists Sure's accounts only.
    assert "Sure account" in body
    assert "sure-acct-1" in body
    assert "securo-acct-1" not in body


def test_ask_again_sends_only_the_active_ledger_lists(client, db_session, ledgers, prompts, monkeypatch):
    # Sure-only install; the LLM answers with the default reply.
    keys(monkeypatch, securo=False, sure=True)
    suggestion_id = seed_suggestion(db_session)
    sent, _replies = prompts

    response = client.post(
        f"/suggestions/{suggestion_id}/ask-again",
        data={"regex": REGEX, "rule_type": "outflow"},
        headers={"HX-Request": "true"},
    )

    # The re-ask carries Sure's lists and nothing from Securo.
    assert response.status_code == 200
    [prompt] = sent
    assert "Sure accounts: Sure Everyday, Sure Savings" in prompt
    assert "Securo" not in prompt
    assert ledgers[app.ledger.SECURO].reads == []


def test_playground_propose_sends_only_the_active_ledger_lists(client, ledgers, prompts, monkeypatch):
    # Sure-only install; the LLM names a Sure account.
    keys(monkeypatch, securo=False, sure=True)
    sent, replies = prompts
    replies.append(answer("Sure Savings"))

    response = client.post("/rules/playground/propose", data={"sender": SENDER, "body": BODY})

    # Sure's lists only, and the named Sure account is preselected.
    assert response.status_code == 200
    [prompt] = sent
    assert "Sure accounts: Sure Everyday, Sure Savings" in prompt
    assert "Securo" not in prompt
    assert 'value="sure-acct-2" selected' in response.text


def test_approval_pinned_ledger_wins_over_the_active_one(db_session, ledgers, monkeypatch):
    # Sure is active, but the caller pins the ledger its form showed.
    keys(monkeypatch, securo=True, sure=True)
    db_session.add(app.models.AppSetting(key=app.ledger.ACTIVE_LEDGER_KEY, value="sure"))
    db_session.commit()
    suggestion_id = seed_suggestion(db_session)

    # The approval pins Securo explicitly.
    approval.approve_suggestion(
        db_session,
        suggestion_id,
        account_id="securo-acct-1",
        regex=REGEX,
        rule_type="outflow",
        ledger_name=app.ledger.SECURO,
    )

    # The pinned ledger gets the account; the active one stays blank.
    rule = db_session.query(Rule).one()
    assert (rule.securo_account_id, rule.sure_account_id) == ("securo-acct-1", None)


def test_approve_route_refuses_after_a_ledger_switch(client, db_session, ledgers, monkeypatch):
    # The pane listed Securo; Sure became active before the owner approved.
    keys(monkeypatch, securo=False, sure=True)
    suggestion_id = seed_suggestion(db_session)

    response = client.post(
        f"/suggestions/{suggestion_id}/approve",
        data={"regex": REGEX, "rule_type": "outflow", "account_id": "sure-acct-1", "ledger": "securo"},
        headers={"HX-Request": "true"},
    )

    # The pane re-renders with Sure's list and the reason; nothing saves.
    assert response.status_code == 422
    assert "The active ledger changed to Sure. Pick a Sure account." in response.text
    assert '<input type="hidden" name="ledger" value="sure">' in response.text
    assert db_session.query(Rule).count() == 0


def test_approve_route_refuses_when_the_list_cannot_load(client, db_session, ledgers, monkeypatch):
    # Sure's list cannot be read, so no pick can be checked against it.
    keys(monkeypatch, securo=False, sure=True)
    ledgers[app.ledger.SURE].available = False
    suggestion_id = seed_suggestion(db_session, "securo-acct-1")

    # The pane says why Approve is locked.
    body = client.get(f"/suggestions/{suggestion_id}").text
    assert "Sure accounts could not be loaded." in body

    # A forged post with a foreign id is still refused.
    response = client.post(
        f"/suggestions/{suggestion_id}/approve",
        data={"regex": REGEX, "rule_type": "outflow", "account_id": "securo-acct-1", "ledger": "sure"},
        headers={"HX-Request": "true"},
    )
    assert response.status_code == 422
    assert db_session.query(Rule).count() == 0


def test_playground_save_refuses_after_a_ledger_switch(client, db_session, ledgers, monkeypatch):
    # The page listed Securo; Sure is active at save time.
    keys(monkeypatch, securo=False, sure=True)

    response = client.post(
        "/rules/playground/save",
        data={
            "sender": SENDER,
            "body": BODY,
            "regex": REGEX,
            "account_id": "sure-acct-1",
            "rule_type": "outflow",
            "ledger": "securo",
        },
        follow_redirects=False,
    )

    assert response.status_code == 422
    assert "The active ledger changed to Sure." in response.text
    assert db_session.query(Rule).count() == 0


# A 401/403 while fetching the active ledger's lists joins its auth episode.


@pytest.fixture
def sure_server(monkeypatch):
    """The real Sure ledger against the stub Sure server; Sure is active."""
    state = SureStubState(key="sure-key-synthetic")
    thread, server, port = serve_stub(make_sure_app(state))
    monkeypatch.setenv("SURE_API_URL", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("SURE_API_KEY", state.key)
    monkeypatch.delenv("SECURO_MCP_URL", raising=False)
    monkeypatch.delenv("SECURO_MCP_TOKEN", raising=False)
    monkeypatch.setattr(app.sure.client, "SURE_TIMEOUT", 2.0)
    yield state
    server.should_exit = True
    thread.join(timeout=5)


@pytest.mark.parametrize("status", [401, 403])
def test_sure_list_refusal_joins_the_sure_auth_episode(
    db_session, sure_server, prompts, monkeypatch, status
):
    # Every notification is kept, so the episode's one event shows.
    pushed = []
    monkeypatch.setattr(
        app.pipeline.notify, "push", lambda title, body, priority, click: pushed.append(title)
    )
    sure_server.refuse_status = status
    first, second = unmatched(db_session), unmatched(db_session)

    jobs.parse_message(first)
    jobs.parse_message(second)

    # Both parses stop at once and wait on Sure's episode, not Securo's.
    db_session.expire_all()
    parses = db_session.query(LlmParse).order_by(LlmParse.id).all()
    assert [(p.status, p.error_kind, p.ledger) for p in parses] == [("dead", "auth", "sure")] * 2
    assert auth_episode.started(app.ledger.SURE) is not None
    assert auth_episode.started(app.ledger.SECURO) is None
    _writes, waiting = auth_episode.waiters(db_session, app.ledger.SURE)
    assert {p.message_id for p in waiting} == {first, second}
    assert auth_episode.waiters(db_session, app.ledger.SECURO) == ([], [])

    # The LLM is never asked, and the episode notifies once.
    assert prompts[0] == []
    assert len(pushed) == 1


def test_playground_save_refuses_when_the_list_cannot_load(client, db_session, ledgers, monkeypatch):
    # Sure's list cannot be read, so the pick cannot be checked.
    keys(monkeypatch, securo=False, sure=True)
    ledgers[app.ledger.SURE].available = False

    response = client.post(
        "/rules/playground/save",
        data={
            "sender": SENDER,
            "body": BODY,
            "regex": REGEX,
            "account_id": "securo-acct-1",
            "rule_type": "outflow",
            "ledger": "sure",
        },
        follow_redirects=False,
    )

    # The refusal names the reason, and nothing saves.
    assert response.status_code == 422
    assert "Sure accounts could not be loaded." in response.text
    assert db_session.query(Rule).count() == 0
