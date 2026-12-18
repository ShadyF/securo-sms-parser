"""Account picker data: live Securo accounts fetched via MCP, cached.

The stub MCP server (issue #13 pattern) answers on loopback; the real Securo
endpoint is never contacted. Synthetic account names and ids only; the repo
is public.
"""

import socket
import threading
import time

import pytest
import uvicorn

import app.accounts
from app.accounts import ACCOUNT_CACHE_SECONDS, get_accounts
from app.securo_mcp import McpClient, McpError
from stub_mcp import StubState, make_stub_app

# Synthetic accounts; the repo is public, never real account names or ids.
ACCOUNTS = [
    {"id": "acct-1", "name": "Everyday Card", "currency": "EGP"},
    {"id": "acct-2", "name": "Savings", "currency": "EGP"},
]


@pytest.fixture
def stub_mcp(monkeypatch):
    """Stub MCP on a loopback port; a fresh accounts cache per test."""
    monkeypatch.setattr(app.accounts, "_cache", None)
    state = StubState()
    state.accounts = ACCOUNTS
    uvicorn_app = make_stub_app(state)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    config = uvicorn.Config(uvicorn_app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    assert server.started, "stub MCP did not start"

    yield state, f"http://127.0.0.1:{port}/mcp", state.token
    server.should_exit = True
    thread.join(timeout=5)


def test_accounts_are_fetched_via_mcp(stub_mcp):
    state, url, token = stub_mcp
    client = McpClient(url, token)

    assert get_accounts(client) == ACCOUNTS
    assert state.calls_named("list_accounts") == [{}]


def test_second_fetch_is_served_from_cache(stub_mcp):
    state, url, token = stub_mcp
    client = McpClient(url, token)
    get_accounts(client)
    get_accounts(client)

    assert len(state.calls_named("list_accounts")) == 1


def test_stale_cache_answers_when_mcp_fails(stub_mcp):
    state, url, token = stub_mcp
    client = McpClient(url, token)
    get_accounts(client)
    state.fail_accounts_times = 1

    # Past the TTL the fetch fails, but the stale list still answers.
    accounts = get_accounts(client, now=time.monotonic() + ACCOUNT_CACHE_SECONDS + 1)

    assert accounts == ACCOUNTS


def test_fetch_error_without_cache_raises(stub_mcp):
    state, url, token = stub_mcp
    state.fail_accounts_times = 1
    client = McpClient(url, token)

    with pytest.raises(McpError):
        get_accounts(client)


def test_malformed_response_raises(stub_mcp):
    state, url, token = stub_mcp
    state.malformed_accounts = True
    client = McpClient(url, token)

    with pytest.raises(McpError):
        get_accounts(client)