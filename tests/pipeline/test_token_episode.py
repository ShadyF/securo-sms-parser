"""Token episode (#19): the module's whole interface, tested without HTTP —
the shared Redis flag, the episode-start notification decision, and the
waiter query. The retry-all reset loop lives in jobs and is tested there."""

from datetime import datetime, timezone

import pytest
import redis as redis_lib

import app.pipeline.notify
from app.pipeline import token_episode
from app.models import LlmParse, Message, Write
from app.securo.mcp import McpAuthError
from app.pipeline.token_episode import notify_start


@pytest.fixture
def conn(redis_url, monkeypatch):
    """Redis for the state under test; every test starts with no episode."""
    monkeypatch.setenv("REDIS_URL", redis_url)
    token_episode.clear()
    yield redis_lib.Redis.from_url(redis_url)
    token_episode.clear()


def test_mark_starts_exactly_one_episode(conn):
    assert token_episode.mark_expired() is True
    # The flag stands: later 401s do not start a new episode.
    assert token_episode.mark_expired() is False
    assert token_episode.is_expired() is not None


def test_clear_lifts_the_episode_and_allows_a_new_one(conn):
    token_episode.mark_expired()
    token_episode.clear()
    assert token_episode.is_expired() is None
    # A later 401 is a fresh episode and fires again.
    assert token_episode.mark_expired() is True


def test_notify_start_fires_only_on_the_401_that_starts_the_episode(monkeypatch):
    fired = []
    monkeypatch.setattr(app.pipeline.notify, "event_token_expired", lambda: fired.append(True))

    starting = McpAuthError("401")
    starting.episode = True
    notify_start(starting)

    later = McpAuthError("401")
    later.episode = False
    notify_start(later)

    # An exception without the stamp is the adapter's, not this module's call.
    notify_start(McpAuthError("401"))
    assert fired == [True]


def _message(db, sender="ALERTS-BANK"):
    message = Message(
        sender=sender,
        body="charged 5.00 USD at CAFE on 15-06-26",
        status="unparsed",
        received_at=datetime.now(timezone.utc),
    )
    db.add(message)
    db.flush()
    return message


def test_waiters_counts_the_jobs_the_token_stopped(db_session):
    dead_auth_write = Write(
        message_id=_message(db_session).id, ledger="securo", status="dead", error_kind="auth", attempts=1
    )
    dead_other_write = Write(
        message_id=_message(db_session).id, ledger="securo", status="dead", error_kind="other", attempts=4
    )
    retrying_auth_write = Write(
        message_id=_message(db_session).id,
        ledger="securo",
        status="pending",
        error_kind="auth",
        attempts=1,
    )
    dead_auth_parse = LlmParse(
        message_id=_message(db_session).id, error_kind="auth", status="dead", attempts=4
    )
    # A parse still retrying (no status yet) waits on the token too.
    retrying_auth_parse = LlmParse(
        message_id=_message(db_session).id, error_kind="auth", status=None, attempts=1
    )
    discarded_auth_parse = LlmParse(
        message_id=_message(db_session).id, error_kind="auth", status="discarded", attempts=4
    )
    db_session.add_all(
        [dead_auth_write, dead_other_write, retrying_auth_write,
         dead_auth_parse, retrying_auth_parse, discarded_auth_parse]
    )
    db_session.commit()

    writes, parses = token_episode.waiters(db_session)
    assert [w.id for w in writes] == [dead_auth_write.id]
    assert {p.id for p in parses} == {dead_auth_parse.id, retrying_auth_parse.id}