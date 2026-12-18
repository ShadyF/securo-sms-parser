"""Token-expired state (#19): one shared flag between web and worker, one
episode per 401 run, lifted by any success."""

import redis as redis_lib
import pytest

from app import token_state


@pytest.fixture
def conn(redis_url, monkeypatch):
    """Redis for the state under test; every test starts with no episode."""
    monkeypatch.setenv("REDIS_URL", redis_url)
    token_state.clear()
    yield redis_lib.Redis.from_url(redis_url)
    token_state.clear()


def test_mark_starts_exactly_one_episode(conn):
    assert token_state.mark_expired() is True
    # The flag stands: later 401s do not start a new episode.
    assert token_state.mark_expired() is False
    assert token_state.is_expired() is not None


def test_clear_lifts_the_episode_and_allows_a_new_one(conn):
    token_state.mark_expired()
    token_state.clear()
    assert token_state.is_expired() is None
    # A later 401 is a fresh episode and fires again.
    assert token_state.mark_expired() is True