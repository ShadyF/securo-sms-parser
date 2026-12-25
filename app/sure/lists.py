"""Sure picker lists: the account and category lists behind every Sure picker.

The same mechanism as the Securo lists (app.securo.lists), with its own
in-process cache: Sure's lists change rarely, so one entry per list spares
Sure a full paginated read per form load. A fetch error falls back to the
stale entry; without one the list reads as unavailable. Callers reach these
lists through the ledger seam (app.ledger), which owns the stale-pick check.
"""

import time
from typing import Callable, Optional

import app.config as config
from app.sure.client import WRITE_SCOPE, SureClient, SureError

# Picker cache lifetime; the same as Securo's, so edits show up as quickly.
CACHE_SECONDS = 300.0

# One entry per list name ("accounts", "categories", "scopes"):
# (fetched_at, value).
_cache: dict[str, tuple[float, object]] = {}


def client() -> SureClient:
    """A Sure client from config; every Sure read goes through it."""
    return SureClient(config.sure_api_url(), config.sure_api_key())


def get_cached(name: str, fetch: Callable[[], object], now: Optional[float] = None):
    """The value ``fetch`` answers, cached for CACHE_SECONDS under ``name``."""
    now = time.monotonic() if now is None else now

    # A fresh entry answers without touching Sure.
    entry = _cache.get(name)
    if entry is not None and now - entry[0] < CACHE_SECONDS:
        return entry[1]

    # Stale-while-error: a Sure blip must not empty the picker.
    try:
        value = fetch()
    except SureError:
        if entry is not None:
            return entry[1]
        raise

    # Store the fresh value so the next load hits the cache.
    _cache[name] = (now, value)
    return value


def _picker(name: str) -> tuple[list[dict], bool]:
    # An unconfigured Sure is never called: its list reads as unavailable.
    if not config.sure_configured():
        return [], False
    sure = client()
    fetch = sure.accounts if name == "accounts" else sure.categories
    try:
        return get_cached(name, fetch), True
    except SureError:
        return [], False


def accounts() -> tuple[list[dict], bool]:
    """The account list for the picker; (accounts, available)."""
    return _picker("accounts")


def categories() -> tuple[list[dict], bool]:
    """The category list for the picker; (categories, available)."""
    return _picker("categories")


def key_can_write() -> Optional[bool]:
    """True for a read_write key, False for a read-only key, None when Sure
    is unset, unreachable, or does not report the key's scopes.

    Read from the usage endpoint and cached like the lists, so the Settings
    page asks Sure at most once per cache lifetime.
    """
    if not config.sure_configured():
        return None
    try:
        scopes = get_cached("scopes", client().key_scopes)
    except SureError:
        return None
    if scopes is None:
        return None
    return WRITE_SCOPE in scopes


def forget(name: str) -> None:
    """Drop one cached entry, so the next read fetches it again."""
    _cache.pop(name, None)
