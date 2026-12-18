"""Integration: migrations must apply cleanly to a fresh database."""

import os
import subprocess
import sys
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

REPO_ROOT = Path(__file__).resolve().parents[1]


def _alembic_env(database_url: str) -> dict:
    return {**os.environ, "DATABASE_URL": database_url}


def test_migrations_apply_to_fresh_database(database_url):
    base = make_url(database_url)
    fresh_name = f"securo_migration_test_{os.getpid()}"
    fresh = base.set(database=fresh_name)
    admin_url = base.set(database="postgres")

    # CREATE DATABASE cannot run inside a transaction block: use autocommit.
    admin = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{fresh_name}"'))
    admin.dispose()

    try:
        # The entrypoint path: alembic CLI against the fresh database.
        upgrade = subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=REPO_ROOT,
            env=_alembic_env(fresh.render_as_string(hide_password=False)),
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert upgrade.returncode == 0, upgrade.stderr

        heads = subprocess.run(
            [sys.executable, "-m", "alembic", "heads"],
            cwd=REPO_ROOT,
            env=_alembic_env(fresh.render_as_string(hide_password=False)),
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert heads.returncode == 0, heads.stderr
        # `alembic heads` prints "0001 (head)"; keep the bare revision id.
        head_revision = heads.stdout.split()[0]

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
