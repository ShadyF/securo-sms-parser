"""Inbox deep-link keys (#18, #19): one grammar for every ?item= value.

A key names one waiting item: s suggestion, w write job, p parse job, u
unparsed message — each plus its row id. The pinned auth episode rows
(#39) are "token" for Securo (its key since #19, so old links still open)
and "auth-<ledger>" for any other ledger. A no-account refusal row (#40) is
"noacct-<ledger>-<rule id>". The queue builds the keys, the worker and notifier build them for
event links, and the routes parse them; one definition keeps them in step.
"""

from typing import Optional

# Securo's pinned auth episode row: the key the token row always had.
TOKEN = "token"

# The prefix of every other ledger's pinned auth episode row.
AUTH_PREFIX = "auth-"

# Every ledger key; kept here, not imported from app.ledger, so this module
# stays free of app imports. Each ledger has a pinned auth episode row.
LEDGERS = ("securo", "sure")
AUTH_LEDGERS = LEDGERS

# The prefix of every item key: s suggestion, w write, p parse, u unparsed.
ITEM_PREFIXES = "swpu"

# The prefix of a pinned no-account refusal row (#40): one per rule and
# ledger, e.g. "noacct-sure-12".
NO_ACCOUNT_PREFIX = "noacct-"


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


def no_account_key(ledger_name: str, rule_id: int) -> str:
    """The deep-link key of one rule's no-account refusal row on one ledger."""
    return f"{NO_ACCOUNT_PREFIX}{ledger_name}-{rule_id}"


def no_account_route(ledger_name: str, rule_id: int) -> str:
    """The detail route of one rule's no-account refusal row."""
    return f"/no-account/{ledger_name}/{rule_id}"


def no_account_target(key: str) -> Optional[tuple[str, int]]:
    """(ledger, rule id) behind a no-account refusal key, or None for any other key."""
    # Split "noacct-<ledger>-<id>"; the id must be plain ASCII digits.
    if not key.startswith(NO_ACCOUNT_PREFIX):
        return None
    ledger_name, _, rule_id = key[len(NO_ACCOUNT_PREFIX):].partition("-")
    if ledger_name not in LEDGERS or not (rule_id.isascii() and rule_id.isdigit()):
        return None
    return ledger_name, int(rule_id)


def valid(key: str) -> bool:
    """True for a pinned row key or a prefix plus a digit id; bad keys fail."""
    if auth_ledger(key) is not None or no_account_target(key) is not None:
        return True
    return len(key) > 1 and key[0] in ITEM_PREFIXES and key[1:].isdigit()


def item_id(key: str) -> Optional[int]:
    """The row id behind a key, or None for pinned row keys and bad keys."""
    if auth_ledger(key) is not None or no_account_target(key) is not None:
        return None
    try:
        return int(key[1:])
    except ValueError:
        return None