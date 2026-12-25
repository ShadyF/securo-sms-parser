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


# Suffixes of the per-episode markers next to a ledger's flag: the episode
# came from a read-only key (403), and its one notification went out.
READ_ONLY = ":read-only"
NOTIFIED = ":notified"


def _conn() -> redis.Redis:
    return redis.Redis.from_url(config.redis_url())


def mark(ledger_name: str, read_only: bool = False) -> bool:
    """Start the ledger's episode: True only on the refusal that begins it (SETNX).

    ``read_only`` records a refusal of a read-only key (Sure's 403): that key
    still reads, so only a successful write may end the episode (clear).
    """
    # The flag and the read-only marker go in one transaction, so a clear in
    # between can never leave a marker without its episode.
    try:
        pipe = _conn().pipeline(transaction=True)
        pipe.set(KEYS[ledger_name], datetime.now(timezone.utc).isoformat(), nx=True)
        if read_only:
            pipe.set(KEYS[ledger_name] + READ_ONLY, "1")
        return bool(pipe.execute()[0])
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


def clear(ledger_name: str, wrote: bool = True) -> None:
    """Lift the ledger's episode: any successful call to that ledger.

    A read (``wrote=False``) does not lift an episode a read-only key
    started: that key reads fine and still cannot write, so lifting it would
    restart the episode, and its notification, on every next write.
    """
    key = KEYS[ledger_name]
    try:
        conn = _conn()

        # A read cannot prove a read-only key can write now.
        if not wrote and conn.exists(key + READ_ONLY):
            return
        conn.delete(key, key + READ_ONLY, key + NOTIFIED)
    except redis.RedisError:
        pass


def notify_start(exc, ledger_name: str) -> None:
    """The episode event fires once per episode, from a job's refusal.

    Securo (unchanged since #19): the MCP client stamps ``exc.episode`` from
    mark(), and only the refusal that started the episode notifies. Other
    ledgers: the first job refusal in the episode notifies, even when a page
    load (a picker list, the Settings key check) started the episode and
    told no one. Sure's event names the refused status, so the owner knows
    which key to fix.
    """
    # Securo keeps its stamp rule exactly.
    if ledger_name == ledger.SECURO:
        if getattr(exc, "episode", False):
            notify.event_token_expired()
        return

    # Another ledger: one notification per episode, claimed with SETNX.
    try:
        first = bool(_conn().set(KEYS[ledger_name] + NOTIFIED, "1", nx=True))
    except redis.RedisError:
        first = bool(getattr(exc, "episode", False))
    if first:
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
