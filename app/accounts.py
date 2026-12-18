"""Securo account list for the rule form: fetched via MCP, cached.

Accounts change rarely, so one in-process entry spares Securo a call per
form load. A fetch error falls back to the stale entry; without one it raises.
"""

import time

from app.securo_mcp import McpClient, McpError

# Picker cache lifetime; short enough that account edits show up quickly.
ACCOUNT_CACHE_SECONDS = 300.0

# Single-entry cache: one Securo endpoint per deployment.
_cache: tuple[float, list[dict]] | None = None


def get_accounts(client: McpClient, now: float | None = None) -> list[dict]:
    """The live account list, cached for ACCOUNT_CACHE_SECONDS."""
    global _cache
    now = time.monotonic() if now is None else now
    # A fresh entry answers without touching Securo.
    if _cache is not None and now - _cache[0] < ACCOUNT_CACHE_SECONDS:
        return _cache[1]
    try:
        accounts = _fetch(client)
    except McpError:
        # Stale-while-error: a Securo blip must not empty the picker.
        if _cache is not None:
            return _cache[1]
        raise
    # Store the fresh list so the next load hits the cache.
    _cache = (now, accounts)
    return accounts


def _fetch(client: McpClient) -> list[dict]:
    result = client.call_tool("list_accounts", {})
    accounts = result.get("items") if isinstance(result, dict) else None
    # Trust boundary: the picker must not render a malformed list.
    if not isinstance(accounts, list) or not all(
        isinstance(account, dict) and account.get("id") and account.get("name")
        for account in accounts
    ):
        raise McpError("list_accounts: malformed response")
    return accounts