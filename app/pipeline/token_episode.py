"""The token episode (#19): one owner for the Securo 401 episode.

Securo refused the MCP token (401): the process that sees it marks the
episode; every job the token stopped waits on it in the Inbox; any
successful MCP call lifts the episode, so the warning lifts by itself when
the token works again. This module owns the shared Redis flag, the
notification decision on the episode start, and the waiter query; the
retry-all reset loop lives in jobs, which owns the retry policy. Redis is
the shared store; if Redis is unreachable the flag is simply unknown —
pipeline behaviour never depends on it.
"""

from datetime import datetime, timezone
from typing import Optional

import redis
from sqlalchemy import or_

from app import config, ledger
from app.pipeline import notify
from app.models import LlmParse, Write

KEY = "securo-sms:token-expired"


def _conn() -> redis.Redis:
    return redis.Redis.from_url(config.redis_url())


def mark_expired() -> bool:
    """Start an episode: True only on the 401 that begins it (SETNX)."""
    try:
        return bool(_conn().set(KEY, datetime.now(timezone.utc).isoformat(), nx=True))
    except redis.RedisError:
        return False


def is_expired() -> Optional[datetime]:
    """The time the episode started, or None while no flag stands."""
    try:
        value = _conn().get(KEY)
    except redis.RedisError:
        return None
    if value is None:
        return None
    text = value.decode() if isinstance(value, bytes) else value
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def clear() -> None:
    """Lift the episode: any successful Securo MCP call."""
    try:
        _conn().delete(KEY)
    except redis.RedisError:
        pass


def notify_start(exc) -> None:
    """The token-expired event fires only on the 401 that starts the episode.

    The MCP adapter stamps ``exc.episode`` from mark_expired; one event per
    episode keeps a run of 401s from spamming the owner.
    """
    if getattr(exc, "episode", False):
        notify.event_token_expired()


def waiters(session) -> tuple[list, list]:
    """The jobs the token stopped: (dead auth writes, stopped auth parses).

    A write waits once dead; a parse waits while still retrying (no status)
    or dead. Both kinds carry the auth error kind, which is what makes them
    waiters on the token rather than ordinary failures.
    """
    # The token is Securo's, so only Securo writes wait on it.
    writes = session.query(Write).filter(
        Write.ledger == ledger.SECURO, Write.status == "dead", Write.error_kind == "auth"
    ).all()
    parses = session.query(LlmParse).filter(
        LlmParse.error_kind == "auth",
        or_(LlmParse.status.is_(None), LlmParse.status == "dead"),
    ).all()
    return writes, parses