"""Token-expired state (#19): one shared flag between web and worker.

Securo refused the MCP token (401): the process that sees it marks the
episode; the web shows the pinned Needs-you row while the flag stands. Any
successful MCP call clears it, so the warning lifts by itself when the token
works again. Redis is the shared store; if Redis is unreachable the flag is
simply unknown — pipeline behaviour never depends on it.
"""

from datetime import datetime, timezone
from typing import Optional

import redis

from app import config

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