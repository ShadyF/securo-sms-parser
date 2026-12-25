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
from app.sure.client import WRITE_SCOPE, SureAuthError, SureClient, SureError

# Picker cache lifetime; the same as Securo's, so edits show up as quickly.
CACHE_SECONDS = 300.0

# One entry per list name ("accounts", "categories", "scopes"):
# (fetched_at, value).
_cache: dict[str, tuple[float, object]] = {}

# A failed fetch with no entry to fall back on is remembered this long, so a
# hung Sure costs one timeout per window instead of one per page load.
FAILURE_SECONDS = 30.0

# One entry per list name: (failed_at, error).
_failed: dict[str, tuple[float, SureError]] = {}

# The key's access as key_access() reports it.
READ_WRITE, READ_ONLY, REFUSED = "read_write", "read_only", "refused"


def client() -> SureClient:
    """A Sure client from config; every Sure read goes through it."""
    # An unset Sure is a ledger error, not a crash, for every caller.
    if not config.sure_configured():
        raise SureError("Sure is not configured: set SURE_API_URL and SURE_API_KEY")
    return SureClient(config.sure_api_url(), config.sure_api_key())


def get_cached(name: str, fetch: Callable[[], object], now: Optional[float] = None):
    """The value ``fetch`` answers, cached for CACHE_SECONDS under ``name``."""
    now = time.monotonic() if now is None else now

    # A fresh entry answers without touching Sure.
    entry = _cache.get(name)
    if entry is not None and now - entry[0] < CACHE_SECONDS:
        return entry[1]

    # A recent failure with nothing to fall back on answers the same error
    # without calling Sure again.
    failed = _failed.get(name)
    if entry is None and failed is not None and now - failed[0] < FAILURE_SECONDS:
        raise failed[1]

    # Stale-while-error: a Sure blip must not empty the picker.
    try:
        value = fetch()
    except SureError as exc:
        if entry is not None:
            return entry[1]
        _failed[name] = (now, exc)
        raise

    # Store the fresh value so the next load hits the cache.
    _cache[name] = (now, value)
    _failed.pop(name, None)
    return value


def _picker(name: str) -> tuple[list[dict], bool]:
    # An unconfigured Sure is never called: its list reads as unavailable.
    if not config.sure_configured():
        return [], False

    # The cached list, or unavailable when Sure fails with nothing cached.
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


def key_access() -> Optional[str]:
    """What the configured key may do: READ_WRITE, READ_ONLY, or REFUSED
    (Sure answered 401/403 to the key itself). None when Sure is unset,
    unreachable, or does not report the key's scopes.

    Read from the usage endpoint, which any key may call, and cached like
    the lists, so the Settings page asks Sure at most once per lifetime.
    """
    if not config.sure_configured():
        return None

    # A refused key is its own answer; any other failure leaves it unknown.
    try:
        scopes = get_cached("scopes", client().key_scopes)
    except SureAuthError:
        return REFUSED
    except SureError:
        return None

    # Only read_write may write; Sure reports nothing for OAuth tokens.
    if scopes is None:
        return None
    return READ_WRITE if WRITE_SCOPE in scopes else READ_ONLY


def forget(name: str) -> None:
    """Drop one cached entry, so the next read fetches it again."""
    _cache.pop(name, None)
    _failed.pop(name, None)
