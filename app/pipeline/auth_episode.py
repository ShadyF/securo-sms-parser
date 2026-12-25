"""The auth episode (#19, per ledger since #39): one owner for credential refusals.

A ledger refused its credentials (Securo's MCP token 401; Sure's key 401
or read-only key 403): the process that sees it marks that ledger's
episode; every job the refusal stopped waits on it in the Inbox; any
successful call to that ledger lifts it, so the warning lifts by itself
when the credentials work again. Each ledger has its own episode, so a
refusal from one never touches the other.

This module owns the shared Redis flag per ledger, the notification
decision on the episode start, and the waiter query; the retry-all reset
loop lives in jobs, which owns the retry policy. Redis is the shared store;
if Redis is unreachable the flag is simply unknown — pipeline behaviour
never depends on it.
"""

from datetime import datetime, timezone
from typing import Optional

import redis
from sqlalchemy import or_

from app import config, ledger
from app.pipeline import notify
from app.models import LlmParse, Write

# One Redis flag per ledger. Securo keeps the key of the old token episode,
# so a flag set before this release still stands after it.
KEYS = {
    ledger.SECURO: "securo-sms:token-expired",
    ledger.SURE: "securo-sms:auth-episode:sure",
}


def _conn() -> redis.Redis:
    return redis.Redis.from_url(config.redis_url())


def mark(ledger_name: str) -> bool:
    """Start the ledger's episode: True only on the refusal that begins it (SETNX)."""
    try:
        return bool(
            _conn().set(KEYS[ledger_name], datetime.now(timezone.utc).isoformat(), nx=True)
        )
    except redis.RedisError:
        return False


def started(ledger_name: str) -> Optional[datetime]:
    """The time the ledger's episode started, or None while no flag stands."""
    try:
        value = _conn().get(KEYS[ledger_name])
    except redis.RedisError:
        return None
    if value is None:
        return None

    # A flag that is not a timestamp counts as no episode.
    text = value.decode() if isinstance(value, bytes) else value
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def clear(ledger_name: str) -> None:
    """Lift the ledger's episode: any successful call to that ledger."""
    try:
        _conn().delete(KEYS[ledger_name])
    except redis.RedisError:
        pass


def notify_start(exc, ledger_name: str) -> None:
    """The episode event fires only on the refusal that starts the episode.

    The ledger's client stamps ``exc.episode`` from mark(); one event per
    episode keeps a run of refusals from spamming the owner. Sure's event
    names the refused status, so the owner knows which key to fix.
    """
    if not getattr(exc, "episode", False):
        return
    if ledger_name == ledger.SECURO:
        notify.event_token_expired()
    else:
        notify.event_auth_episode(ledger_name, getattr(exc, "status", None))


def waiters(session, ledger_name: str) -> tuple[list, list]:
    """The jobs the ledger's refusal stopped: (dead auth writes, stopped auth parses).

    A write waits once dead; a parse waits while still retrying (no status)
    or dead. Both kinds carry the auth error kind, which is what makes them
    waiters on the episode rather than ordinary failures.
    """
    # Writes wait on the episode of the ledger they went to.
    writes = session.query(Write).filter(
        Write.ledger == ledger_name, Write.status == "dead", Write.error_kind == "auth"
    ).all()

    # A parse waits on the ledger whose lists refused it; a row without a
    # ledger read Securo's lists (every parse before #43).
    if ledger_name == ledger.SECURO:
        same_ledger = or_(LlmParse.ledger.is_(None), LlmParse.ledger == ledger.SECURO)
    else:
        same_ledger = LlmParse.ledger == ledger_name
    parses = session.query(LlmParse).filter(
        same_ledger,
        LlmParse.error_kind == "auth",
        or_(LlmParse.status.is_(None), LlmParse.status == "dead"),
    ).all()
    return writes, parses
