"""Shared fixtures: integration fixtures skip when the service is unreachable."""

import os
import socket

import pytest
from sqlalchemy.engine import make_url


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
    url = os.environ.get("DATABASE_URL")
    if not url or not _reachable(url):
        pytest.skip("Postgres down: set DATABASE_URL and start the compose services")
    return url


@pytest.fixture(scope="session")
def redis_url() -> str:
    url = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
    if not _reachable(url):
        pytest.skip("Redis down: set REDIS_URL and start the compose services")
    return url
