"""Shared fixtures: integration fixtures skip when the service is unreachable."""

import os
import socket

import pytest
from sqlalchemy.engine import make_url

# Same defaults as compose.yaml, so "services up -> tests run" works with no env.
DEFAULT_DATABASE_URL = "postgresql+psycopg://securo:securo@localhost:5432/securo"
DEFAULT_REDIS_URL = "redis://localhost:6379/0"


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
