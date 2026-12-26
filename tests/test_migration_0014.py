"""Integration: migration 0014 adds the write's category source (#44).

The test builds its own database at 0013, stores a synthetic write row, and
runs the alembic CLI up and down the way the entrypoint does.
"""

import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url

REPO_ROOT = Path(__file__).resolve().parents[1]


def _alembic(args: list[str], url: str) -> subprocess.CompletedProcess:
    """Run one alembic CLI command against url; the caller checks the result."""
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=REPO_ROOT,
        env={**os.environ, "DATABASE_URL": url},
        capture_output=True,
        text=True,
        timeout=120,
    )


@pytest.fixture
def fresh_db(database_url):
    """A throwaway database at revision 0013; dropped after the test."""
    base = make_url(database_url)
    name = f"securo_m0014_{uuid.uuid4().hex[:8]}"
    admin_url = base.set(database="postgres")
    url = base.set(database=name).render_as_string(hide_password=False)

    # CREATE DATABASE cannot run inside a transaction.
    admin = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))

    # Bring the schema to the revision just before the one under test.
    result = _alembic(["upgrade", "0013"], url)
    assert result.returncode == 0, result.stderr
    engine = create_engine(url)
    try:
        yield url, engine
    finally:
        engine.dispose()
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


def _columns(engine) -> set[str]:
    return {c["name"] for c in inspect(engine).get_columns("writes")}


def test_upgrade_adds_a_null_source_and_downgrade_drops_it(fresh_db):
    url, engine = fresh_db

    # One synthetic SMS and write row stored before the source existed.
    with engine.begin() as conn:
        message_id = conn.execute(text(
            "INSERT INTO messages (sender, body, body_hash, status, received_at) "
            "VALUES ('BANK-A', 'synthetic body', 'hash-1', 'parsed', now()) RETURNING id"
        )).scalar()
        conn.execute(text(
            "INSERT INTO writes (message_id, ledger, status, attempts, category_id) "
            "VALUES (:m, 'securo', 'succeeded', 1, 'cat-1')"
        ), {"m": message_id})

    # Upgrade: the old row reads as no stored source; a new value fits.
    result = _alembic(["upgrade", "0014"], url)
    assert result.returncode == 0, result.stderr
    engine.dispose()
    assert "category_source" in _columns(engine)
    with engine.begin() as conn:
        assert conn.execute(text("SELECT category_source FROM writes")).scalar() is None
        conn.execute(text("UPDATE writes SET category_source = 'llm'"))

    # Downgrade: the column goes and the row stays.
    result = _alembic(["downgrade", "0013"], url)
    assert result.returncode == 0, result.stderr
    engine.dispose()
    assert "category_source" not in _columns(engine)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT category_id FROM writes")).scalar() == "cat-1"
