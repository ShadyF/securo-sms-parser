"""Securo picker lists: the account and category lists behind every rule form.

Both lists change rarely, so one in-process entry per tool spares Securo a
call per form load. A fetch error falls back to the stale entry; without one
it raises. The malformed-list check is the trust boundary: a picker never
renders a list Securo did not actually answer with. Callers reach these
lists through the ledger seam (app.ledger), which also owns the stale-pick
check.
"""

import time
from typing import Optional

import app.config as config
from app.ledger import stale_pick  # noqa: F401  (re-exported for callers of this module)
from app.securo.mcp import McpClient, McpError

# Picker cache lifetime; short enough that list edits show up quickly.
CACHE_SECONDS = 300.0

# One entry per tool name, keyed by the Securo tool ("list_accounts",
# "list_categories"): (fetched_at, items).
_cache: dict[str, tuple[float, list[dict]]] = {}


def client() -> McpClient:
    """A Securo client from config; every picker read goes through it."""
    return McpClient(config.securo_mcp_url(), config.securo_mcp_token())


def get_list(tool: str, mcp: McpClient, now: Optional[float] = None) -> list[dict]:
    """The live list for one Securo tool, cached for CACHE_SECONDS."""
    global _cache
    now = time.monotonic() if now is None else now
    # A fresh entry answers without touching Securo.
    entry = _cache.get(tool)
    if entry is not None and now - entry[0] < CACHE_SECONDS:
        return entry[1]
    try:
        items = _fetch(tool, mcp)
    except McpError:
        # Stale-while-error: a Securo blip must not empty the picker.
        if entry is not None:
            return entry[1]
        raise
    # Store the fresh list so the next load hits the cache.
    _cache[tool] = (now, items)
    return items


def _fetch(tool: str, mcp: McpClient) -> list[dict]:
    result = mcp.call_tool(tool, {})
    items = result.get("items") if isinstance(result, dict) else None
    # Trust boundary: the picker must not render a malformed list.
    if not isinstance(items, list) or not all(
        isinstance(item, dict) and item.get("id") and item.get("name")
        for item in items
    ):
        raise McpError(f"{tool}: malformed response")
    return items


def accounts() -> tuple[list[dict], bool]:
    """The account list for the picker; (accounts, available)."""
    # An unconfigured Securo is never called: its list reads as unavailable.
    if not config.securo_configured():
        return [], False
    try:
        return get_list("list_accounts", client()), True
    except McpError:
        return [], False


def categories() -> tuple[list[dict], bool]:
    """The category list for the picker; (categories, available)."""
    # An unconfigured Securo is never called: its list reads as unavailable.
    if not config.securo_configured():
        return [], False
    try:
        return get_list("list_categories", client()), True
    except McpError:
        return [], False


def forget(tool: str) -> None:
    """Drop one cached list: a write to Securo's data invalidates the cache,
    so the next read fetches the list that now contains the new item."""
    _cache.pop(tool, None)