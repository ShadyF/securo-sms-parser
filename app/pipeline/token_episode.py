"""The Securo token episode (#19): Securo's auth episode under its old names.

Since #39 every ledger has its own auth episode (app.pipeline.auth_episode).
This module keeps the Securo names the MCP client, the Inbox and the tests
already use; each one answers for Securo's episode and nothing else, so the
Securo behaviour is unchanged.
"""

from datetime import datetime
from typing import Optional

from app import ledger
from app.pipeline import auth_episode

KEY = auth_episode.KEYS[ledger.SECURO]


def mark_expired() -> bool:
    """Start Securo's episode: True only on the 401 that begins it."""
    return auth_episode.mark(ledger.SECURO)


def is_expired() -> Optional[datetime]:
    """The time Securo's episode started, or None while no flag stands."""
    return auth_episode.started(ledger.SECURO)


def clear() -> None:
    """Lift Securo's episode: any successful Securo MCP call."""
    auth_episode.clear(ledger.SECURO)


def notify_start(exc) -> None:
    """The token-expired event, only on the 401 that starts the episode."""
    auth_episode.notify_start(exc, ledger.SECURO)


def waiters(session) -> tuple[list, list]:
    """The jobs Securo's token stopped: (dead auth writes, stopped auth parses)."""
    return auth_episode.waiters(session, ledger.SECURO)
