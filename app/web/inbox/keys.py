"""Inbox deep-link keys (#18, #19): one grammar for every ?item= value.

A key names one waiting item: s suggestion, w write job, p parse job, u
unparsed message — each plus its row id. The pinned auth episode rows
(#39) are "token" for Securo (its key since #19, so old links still open)
and "auth-<ledger>" for any other ledger. The queue builds the keys, the worker and notifier build them for
event links, and the routes parse them; one definition keeps them in step.
"""

from typing import Optional

# Securo's pinned auth episode row: the key the token row always had.
TOKEN = "token"

# The prefix of every other ledger's pinned auth episode row.
AUTH_PREFIX = "auth-"

# The ledgers with a pinned auth episode row; kept here, not imported from
# app.ledger, so this module stays free of app imports.
AUTH_LEDGERS = ("securo", "sure")

# The prefix of every item key: s suggestion, w write, p parse, u unparsed.
ITEM_PREFIXES = "swpu"


def suggestion_key(suggestion_id: int) -> str:
    """The deep-link key of a pending suggestion."""
    return f"s{suggestion_id}"


def write_key(write_id: int) -> str:
    """The deep-link key of a write job row."""
    return f"w{write_id}"


def parse_key(parse_id: int) -> str:
    """The deep-link key of an LLM parse row."""
    return f"p{parse_id}"


def unparsed_key(message_id: int) -> str:
    """The deep-link key of an unparsed message."""
    return f"u{message_id}"


def auth_key(ledger_name: str) -> str:
    """The deep-link key of one ledger's pinned auth episode row."""
    return TOKEN if ledger_name == "securo" else f"{AUTH_PREFIX}{ledger_name}"


def auth_route(ledger_name: str) -> str:
    """The detail route of one ledger's auth episode row: Securo keeps its
    #19 route, every other ledger has /auth/<ledger>."""
    return "/token" if ledger_name == "securo" else f"/auth/{ledger_name}"


def auth_ledger(key: str) -> Optional[str]:
    """The ledger behind an auth episode key, or None for any other key."""
    return next((name for name in AUTH_LEDGERS if auth_key(name) == key), None)


def valid(key: str) -> bool:
    """True for an auth episode key or a prefix plus a digit id; bad keys fail."""
    if auth_ledger(key) is not None:
        return True
    return len(key) > 1 and key[0] in ITEM_PREFIXES and key[1:].isdigit()


def item_id(key: str) -> Optional[int]:
    """The row id behind a key, or None for auth episode keys and bad keys."""
    if auth_ledger(key) is not None:
        return None
    try:
        return int(key[1:])
    except ValueError:
        return None