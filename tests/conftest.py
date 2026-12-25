"""Shared fixtures: integration fixtures skip when the service is unreachable."""

import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest
import redis as redis_lib
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

REPO_ROOT = Path(__file__).resolve().parents[1]

# Same defaults as compose.yaml, so "services up -> tests run" works with no env.
DEFAULT_DATABASE_URL = "postgresql+psycopg://securo:securo@localhost:5432/securo"
DEFAULT_REDIS_URL = "redis://localhost:6379/0"

# Keep test jobs off any running worker's queue: one queue name per pytest run.
os.environ["QUEUE"] = f"test-{os.getpid()}"


def _reachable(url: str) -> bool:
    """True when the URL's host:port accepts a TCP connection."""
    parsed = make_url(url)
    host = parsed.host or "localhost"
    port = parsed.port
    if port is None:
        port = 5432 if parsed.drivername.startswith("postgresql") else 6379
    try:
        with socket.create_connection((host, port), timeout=1):
            return True
    except OSError:
        return False


@pytest.fixture(scope="session")
def database_url() -> str:
    # Default to the compose dev database; skip when nothing listens there.
    url = os.environ.get("DATABASE_URL", DEFAULT_DATABASE_URL)
    if not _reachable(url):
        pytest.skip("Postgres down: start the compose services (or set DATABASE_URL)")
    return url


@pytest.fixture(scope="session")
def redis_url() -> str:
    # Default to the compose dev Redis; skip when nothing listens there.
    url = os.environ.get("REDIS_URL", DEFAULT_REDIS_URL)
    if not _reachable(url):
        pytest.skip("Redis down: start the compose services (or set REDIS_URL)")
    return url


# The auth episode flags (#19, one per ledger since #39) are process-shared
# state: start every test with no episode, so a flag from one test never
# leaks into the next.
@pytest.fixture(autouse=True)
def _clean_token_flag():
    from app.pipeline import auth_episode

    def clear():
        try:
            redis_lib.Redis.from_url(
                os.environ.get("REDIS_URL", DEFAULT_REDIS_URL)
            ).delete(
                *(
                    key + suffix
                    for key in auth_episode.KEYS.values()
                    for suffix in ("", auth_episode.READ_ONLY, auth_episode.NOTIFIED)
                )
            )
        except redis_lib.RedisError:
            pass

    clear()
    yield
    clear()


# The picker lists are process-shared state too: start every test with no
# cached entry, so a list from one test never leaks into the next.
@pytest.fixture(autouse=True)
def _clean_securo_lists():
    from app.securo import lists as securo_lists

    securo_lists._cache.clear()


# Sure's lists and key scope share the same kind of process cache.
@pytest.fixture(autouse=True)
def _clean_sure_lists():
    from app.sure import lists as sure_lists

    sure_lists._cache.clear()
    sure_lists._failed.clear()


@pytest.fixture(scope="session")
def engine(database_url):
    """Engine on the compose dev database with migrations applied (the entrypoint path)."""
    # App code reads DATABASE_URL from the env; point it at the same database.
    os.environ["DATABASE_URL"] = database_url
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=REPO_ROOT,
        env={**os.environ, "DATABASE_URL": database_url},
        check=True,
        capture_output=True,
        timeout=120,
    )
    engine = create_engine(database_url)
    yield engine
    engine.dispose()


@pytest.fixture
def db_session(engine):
    """Clean session per test: pipeline tables truncated before and after."""
    from sqlalchemy.orm import Session

    # Truncate so tests never see rows from earlier tests or earlier runs.
    with engine.connect() as conn:
        conn.execute(text("TRUNCATE writes, parsed_transactions, llm_parses, suggestions, messages, rules, payee_categories, app_settings CASCADE"))
        conn.commit()

    session = Session(engine)
    yield session
    session.close()

    with engine.connect() as conn:
        conn.execute(text("TRUNCATE writes, parsed_transactions, llm_parses, suggestions, messages, rules, payee_categories, app_settings CASCADE"))
        conn.commit()
