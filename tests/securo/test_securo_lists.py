"""Securo picker lists: one cached module serving accounts and categories.

The cache, the stale-while-error fallback, the malformed-list check, and the
stale-pick guard are tested through the shared interface; a fake client
records the calls, so no Securo endpoint is ever contacted.
"""

import time

import pytest

import app.securo.lists
from app.securo.lists import CACHE_SECONDS, get_list, stale_pick
from app.securo.mcp import McpError

# Synthetic; the repo is public, never real account names or ids.
ACCOUNTS = [{"id": "acct-1", "name": "Everyday Card", "currency": "EGP"}]
CATEGORIES = [{"id": "cat-1", "name": "Groceries"}]


class FakeClient:
    """Records call_tool arguments; answers from a queued result list.

    A queued Exception is raised, so tests can script Securo failures.
    """

    def __init__(self, results: list):
        self.results = list(results)
        self.calls: list[tuple[str, dict]] = []

    def call_tool(self, name: str, arguments: dict) -> dict:
        self.calls.append((name, arguments))
        answer = self.results.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.fixture(autouse=True)
def fresh_cache(monkeypatch):
    """The cache is module state: one empty entry per test."""
    monkeypatch.setattr(app.securo.lists, "_cache", {})


def test_lists_are_fetched_via_mcp(fresh_cache):
    client = FakeClient([{"items": ACCOUNTS}, {"items": CATEGORIES}])

    assert get_list("list_accounts", client) == ACCOUNTS
    assert get_list("list_categories", client) == CATEGORIES
    assert client.calls == [("list_accounts", {}), ("list_categories", {})]


def test_second_fetch_is_served_from_cache(fresh_cache):
    client = FakeClient([{"items": ACCOUNTS}, {"items": ACCOUNTS}])
    get_list("list_accounts", client)
    get_list("list_accounts", client)

    assert len(client.calls) == 1


def test_tools_cache_independently(fresh_cache):
    client = FakeClient([{"items": ACCOUNTS}, {"items": CATEGORIES}, {"items": ACCOUNTS}])
    get_list("list_accounts", client)
    get_list("list_categories", client)
    get_list("list_accounts", client)

    # The category entry did not evict the account entry.
    assert len(client.calls) == 2


def test_stale_cache_answers_when_mcp_fails(fresh_cache):
    client = FakeClient([{"items": ACCOUNTS}, McpError("list_accounts: HTTP 500")])
    now = time.monotonic()
    get_list("list_accounts", client, now=now)

    # Past the TTL the fetch fails, but the stale list still answers.
    items = get_list("list_accounts", client, now=now + CACHE_SECONDS + 1)

    assert items == ACCOUNTS


def test_fetch_error_without_cache_raises(fresh_cache):
    client = FakeClient([McpError("list_accounts: HTTP 500")])

    with pytest.raises(McpError):
        get_list("list_accounts", client)


@pytest.mark.parametrize(
    "result",
    [
        {"items": "not-a-list"},
        {"items": [{"id": "acct-1"}]},  # a nameless entry
        {"items": [{"name": "Everyday Card"}]},  # an idless entry
        {"nope": []},  # no items key at all
    ],
)
def test_malformed_response_raises(fresh_cache, result):
    client = FakeClient([result])

    with pytest.raises(McpError):
        get_list("list_accounts", client)


def test_categories_malformed_raises(fresh_cache):
    client = FakeClient([{"items": "not-a-list"}])

    with pytest.raises(McpError):
        get_list("list_categories", client)


def test_picker_lists_carry_their_availability(monkeypatch, fresh_cache):
    # A Securo blip answers ([], False): the form shows a disabled select.
    monkeypatch.setenv("SECURO_MCP_URL", "http://stub/mcp")
    monkeypatch.setenv("SECURO_MCP_TOKEN", "t")
    monkeypatch.setattr(
        app.securo.lists,
        "client",
        lambda: FakeClient([McpError("list_accounts: HTTP 500")]),
    )
    assert app.securo.lists.accounts() == ([], False)

    monkeypatch.setattr(
        app.securo.lists, "client", lambda: FakeClient([{"items": CATEGORIES}])
    )
    assert app.securo.lists.categories() == (CATEGORIES, True)


@pytest.mark.parametrize(
    "available, pick_id, expected",
    [
        (True, "acct-1", False),  # a live id
        (True, "acct-99", True),  # an id that left the list
        (True, "", True),  # an empty pick is stale when the list is live
        (False, "acct-99", False),  # no live list: no verdict
        (False, "", False),  # no live list: no verdict
    ],
)
def test_stale_pick(fresh_cache, available, pick_id, expected):
    assert stale_pick(ACCOUNTS, available, pick_id) is expected

def test_unconfigured_securo_is_never_called(monkeypatch, fresh_cache):
    # Either ledger may be unset: an unset Securo answers ([], False) and
    # builds no client at all.
    monkeypatch.delenv("SECURO_MCP_URL", raising=False)
    monkeypatch.delenv("SECURO_MCP_TOKEN", raising=False)
    monkeypatch.setattr(app.securo.lists, "client", lambda: pytest.fail("client built"))

    assert app.securo.lists.accounts() == ([], False)
    assert app.securo.lists.categories() == ([], False)


def test_forget_drops_the_cached_list(fresh_cache):
    # A write to Securo's data invalidates the entry: the next read refetches,
    # so a picker right after a create sees the new row (#Oracle 2).
    client = FakeClient([{"items": CATEGORIES}, {"items": CATEGORIES}])
    get_list("list_categories", client)
    app.securo.lists.forget("list_categories")
    get_list("list_categories", client)

    assert len(client.calls) == 2
