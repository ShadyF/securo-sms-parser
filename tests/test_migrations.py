"""Integration: migrations must apply cleanly to a fresh database."""

import os
import subprocess
import sys
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

REPO_ROOT = Path(__file__).resolve().parents[1]


def _run_alembic(args: list[str], database_url: str, timeout: int) -> str:
    """Run an alembic CLI command against database_url; return its stdout."""
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=REPO_ROOT,
        env={**os.environ, "DATABASE_URL": database_url},
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def test_migrations_apply_to_fresh_database(database_url):
    base = make_url(database_url)
    fresh_name = f"securo_migration_test_{os.getpid()}"
    fresh = base.set(database=fresh_name)
    admin_url = base.set(database="postgres")

    # Create the fresh database; CREATE DATABASE cannot run inside a transaction.
    admin = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{fresh_name}"'))
    admin.dispose()

    try:
        # The entrypoint path: alembic CLI against the fresh database.
        _run_alembic(["upgrade", "head"], fresh.render_as_string(hide_password=False), 120)

        # `alembic heads` prints "0001 (head)"; keep the bare revision id.
        head_revision = _run_alembic(["heads"], fresh.render_as_string(hide_password=False), 60).split()[0]

        # The stamped revision in the fresh database must match the head.
        check = create_engine(fresh)
        with check.connect() as conn:
            version = conn.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar()
        check.dispose()

        assert version == head_revision
    finally:
        admin = create_engine(admin_url, isolation_level="AUTOCOMMIT")
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{fresh_name}"'))
        admin.dispose()


def test_redis_answers_ping(redis_url):
    import redis

    client = redis.Redis.from_url(redis_url)

    assert client.ping() is True
