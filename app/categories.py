"""Securo category list for the rule form: fetched via MCP, cached.

Mirrors app.accounts: categories change rarely, so one in-process entry
spares Securo a call per form load. A fetch error falls back to the stale
entry; without one it raises.
"""

import time

from app.securo_mcp import McpClient, McpError

# Picker cache lifetime; short enough that category edits show up quickly.
CATEGORY_CACHE_SECONDS = 300.0

# Single-entry cache: one Securo endpoint per deployment.
_cache: tuple[float, list[dict]] | None = None


def get_categories(client: McpClient, now: float | None = None) -> list[dict]:
    """The live category list, cached for CATEGORY_CACHE_SECONDS."""
    global _cache
    now = time.monotonic() if now is None else now
    # A fresh entry answers without touching Securo.
    if _cache is not None and now - _cache[0] < CATEGORY_CACHE_SECONDS:
        return _cache[1]
    try:
        categories = _fetch(client)
    except McpError:
        # Stale-while-error: a Securo blip must not empty the picker.
        if _cache is not None:
            return _cache[1]
        raise
    # Store the fresh list so the next load hits the cache.
    _cache = (now, categories)
    return categories


def _fetch(client: McpClient) -> list[dict]:
    result = client.call_tool("list_categories", {})
    categories = result.get("items") if isinstance(result, dict) else None
    # Trust boundary: the picker must not render a malformed list.
    if not isinstance(categories, list) or not all(
        isinstance(category, dict) and category.get("id") and category.get("name")
        for category in categories
    ):
        raise McpError("list_categories: malformed response")
    return categories