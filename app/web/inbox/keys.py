"""Inbox deep-link keys (#18, #19): one grammar for every ?item= value.

A key names one waiting item: s suggestion, w write job, p parse job, u
unparsed message — each plus its row id. The pinned token row's key is
"token". The queue builds the keys, the worker and notifier build them for
event links, and the routes parse them; one definition keeps them in step.
"""

from typing import Optional

# The pinned token row is the one key that is not a prefix plus an id.
TOKEN = "token"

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


def valid(key: str) -> bool:
    """True for the token key or a prefix plus a digit id; bad keys fail."""
    if key == TOKEN:
        return True
    return len(key) > 1 and key[0] in ITEM_PREFIXES and key[1:].isdigit()


def item_id(key: str) -> Optional[int]:
    """The row id behind a key, or None for the token key and bad keys."""
    if key == TOKEN:
        return None
    try:
        return int(key[1:])
    except ValueError:
        return None