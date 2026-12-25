"""Integration: migration 0012 moves the data into the per-ledger model (#34).

Each test builds its own database at 0011, fills it with synthetic rows in
the old shape, and runs the alembic CLI the way the entrypoint does.
"""

import os
import subprocess
import sys
import uuid
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError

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
    """A throwaway database at revision 0011; dropped after the test."""
    base = make_url(database_url)
    name = f"securo_m0012_{uuid.uuid4().hex[:8]}"
    admin_url = base.set(database="postgres")
    url = base.set(database=name).render_as_string(hide_password=False)

    # CREATE DATABASE cannot run inside a transaction.
    admin = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))

    # Bring the schema to the revision just before the one under test.
    result = _alembic(["upgrade", "0011"], url)
    assert result.returncode == 0, result.stderr
    engine = create_engine(url)
    try:
        yield url, engine
    finally:
        engine.dispose()
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


def _seed_0011(engine) -> dict:
    """Synthetic rows in the 0011 shape: a plain and a transfer rule, a
    written and a dead write, a legacy write with no stored parse, and one
    payee memory row. Returns the ids the assertions need."""
    with engine.begin() as conn:
        plain = conn.execute(text(
            "INSERT INTO rules (sender, position, regex, type, account_id)"
            " VALUES ('TEST-BANK', 1, '(?P<amount>\\d+)', 'outflow', 'acct-a') RETURNING id"
        )).scalar()
        transfer = conn.execute(text(
            "INSERT INTO rules (sender, position, regex, type, account_id, to_account_id)"
            " VALUES ('TEST-BANK', 2, 'move (?P<amount>\\d+)', 'outflow', 'acct-a', 'acct-b')"
            " RETURNING id"
        )).scalar()

        def message(body: str, status: str) -> int:
            return conn.execute(
                text(
                    "INSERT INTO messages (sender, body, body_hash, status)"
                    " VALUES ('TEST-BANK', :body, md5(:body), :status) RETURNING id"
                ),
                {"body": body, "status": status},
            ).scalar()

        written = message("Spent 120 at Test Shop", "written")
        dead = message("move 50", "parsed")
        legacy = message("Spent 7 at Old Shop", "parsed")
        unparsed = message("hello", "unparsed")

        # A written plain write with a category and a Securo id.
        conn.execute(text(
            "INSERT INTO writes (message_id, rule_id, status, attempts, txn_account_id, txn_type,"
            " txn_date, txn_amount, txn_currency, txn_description, txn_payee, txn_category_id,"
            " securo_transaction_id)"
            " VALUES (:m, :r, 'succeeded', 1, 'acct-a', 'outflow', '2026-01-02', 120.00, 'EGP',"
            " 'Test Shop', 'Test Shop', 'cat-1', 'securo-txn-1')"
        ), {"m": written, "r": plain})
        # A dead transfer write with both legs' destination.
        conn.execute(text(
            "INSERT INTO writes (message_id, rule_id, status, attempts, last_error, error_kind,"
            " txn_account_id, txn_type, txn_date, txn_amount, txn_currency, txn_description,"
            " txn_to_account_id)"
            " VALUES (:m, :r, 'dead', 4, 'timed out', 'timeout', 'acct-a', 'outflow',"
            " '2026-01-03', 50.00, NULL, 'move', 'acct-b')"
        ), {"m": dead, "r": transfer})
        # A legacy write from before the stored transaction: no txn columns.
        conn.execute(text(
            "INSERT INTO writes (message_id, status, attempts) VALUES (:m, 'pending', 0)"
        ), {"m": legacy})

        conn.execute(text(
            "INSERT INTO payee_categories (payee_key, category_id) VALUES ('test shop', 'cat-1')"
        ))
    return {
        "plain": plain, "transfer": transfer, "written": written, "dead": dead,
        "legacy": legacy, "unparsed": unparsed,
    }


def test_upgrade_moves_every_row_into_the_per_ledger_model(fresh_db):
    url, engine = fresh_db
    ids = _seed_0011(engine)

    assert _alembic(["upgrade", "0012"], url).returncode == 0

    with engine.connect() as conn:
        # Past writes become Securo writes with their ledger fields and ids.
        writes = {
            row.message_id: row
            for row in conn.execute(text("SELECT * FROM writes"))
        }
        assert {w.ledger for w in writes.values()} == {"securo"}
        written = writes[ids["written"]]
        assert (written.account_id, written.category_id, written.ledger_transaction_id,
                written.status) == ("acct-a", "cat-1", "securo-txn-1", "succeeded")
        dead = writes[ids["dead"]]
        assert (dead.to_account_id, dead.status, dead.attempts, dead.error_kind) == (
            "acct-b", "dead", 4, "timeout",
        )

        # The parse moves to parsed_transactions; the legacy row gets none.
        parsed = {
            row.message_id: row
            for row in conn.execute(text("SELECT * FROM parsed_transactions"))
        }
        assert set(parsed) == {ids["written"], ids["dead"]}
        p = parsed[ids["written"]]
        assert (p.rule_id, p.type, p.date, p.amount, p.currency, p.description, p.payee) == (
            ids["plain"], "outflow", "2026-01-02", Decimal("120.00"), "EGP",
            "Test Shop", "Test Shop",
        )
        assert parsed[ids["dead"]].rule_id == ids["transfer"]

        # is_transfer comes from the destination; accounts become Securo's.
        rules = {
            row.id: row
            for row in conn.execute(text("SELECT * FROM rules"))
        }
        assert (rules[ids["plain"]].is_transfer, rules[ids["plain"]].securo_account_id) == (
            False, "acct-a",
        )
        transfer = rules[ids["transfer"]]
        assert (transfer.is_transfer, transfer.securo_to_account_id, transfer.sure_account_id,
                transfer.sure_to_account_id) == (True, "acct-b", None, None)

        # Payee memory becomes Securo's.
        assert conn.execute(text("SELECT ledger, payee_key FROM payee_categories")).all() == [
            ("securo", "test shop"),
        ]

        # The message status is the pipeline stage only.
        statuses = dict(conn.execute(text("SELECT id, status FROM messages")).all())
        assert statuses[ids["written"]] == "parsed"
        assert statuses[ids["unparsed"]] == "unparsed"

    # The old columns are gone.
    columns = {c["name"] for c in inspect(engine).get_columns("writes")}
    assert not {c for c in columns if c.startswith(("txn_", "securo_"))} | ({"rule_id"} & columns)


def test_writes_are_unique_per_sms_per_ledger_and_ids_per_ledger(fresh_db):
    url, engine = fresh_db
    ids = _seed_0011(engine)
    assert _alembic(["upgrade", "0012"], url).returncode == 0

    def insert(message_id: int, ledger: str, txn_id=None, leg_id=None) -> None:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO writes (message_id, ledger, status, attempts,"
                    " ledger_transaction_id, ledger_transfer_leg_id)"
                    " VALUES (:m, :l, 'pending', 0, :t, :g)"
                ),
                {"m": message_id, "l": ledger, "t": txn_id, "g": leg_id},
            )

    # A second ledger for the same SMS is fine; a second Securo write is not.
    insert(ids["written"], "sure", "securo-txn-1")
    with pytest.raises(IntegrityError):
        insert(ids["written"], "securo")

    # The same transaction id may appear once per ledger, never twice in one.
    with pytest.raises(IntegrityError):
        insert(ids["unparsed"], "securo", "securo-txn-1")
    insert(ids["unparsed"], "securo", None, "leg-1")

    def set_leg(message_id: int, ledger: str) -> None:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE writes SET ledger_transfer_leg_id = 'leg-1'"
                    " WHERE message_id = :m AND ledger = :l"
                ),
                {"m": message_id, "l": ledger},
            )

    # Transfer leg ids follow the same rule.
    set_leg(ids["written"], "sure")
    with pytest.raises(IntegrityError):
        set_leg(ids["written"], "securo")

    # Payee memory is unique per ledger and key, not per key.
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO payee_categories (ledger, payee_key, category_id)"
            " VALUES ('sure', 'test shop', 'sure-cat-1')"
        ))
    with pytest.raises(IntegrityError), engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO payee_categories (ledger, payee_key, category_id)"
            " VALUES ('sure', 'test shop', 'sure-cat-2')"
        ))


def test_downgrade_restores_0011_when_no_blocking_rows_exist(fresh_db):
    url, engine = fresh_db
    ids = _seed_0011(engine)
    assert _alembic(["upgrade", "0012"], url).returncode == 0

    result = _alembic(["downgrade", "0011"], url)
    assert result.returncode == 0, result.stderr

    with engine.connect() as conn:
        # The write rows get their parse and Securo names back.
        written = conn.execute(
            text("SELECT * FROM writes WHERE message_id = :m"), {"m": ids["written"]}
        ).one()
        assert (written.rule_id, written.txn_amount, written.txn_payee, written.txn_account_id,
                written.txn_category_id, written.securo_transaction_id) == (
            ids["plain"], Decimal("120.00"), "Test Shop", "acct-a", "cat-1", "securo-txn-1",
        )
        legacy = conn.execute(
            text("SELECT txn_amount FROM writes WHERE message_id = :m"), {"m": ids["legacy"]}
        ).scalar()
        assert legacy is None

        # "written" comes back as the message status of the succeeded write.
        assert conn.execute(
            text("SELECT status FROM messages WHERE id = :m"), {"m": ids["written"]}
        ).scalar() == "written"
        assert conn.execute(
            text("SELECT to_account_id FROM rules WHERE id = :r"), {"r": ids["transfer"]}
        ).scalar() == "acct-b"

    assert "parsed_transactions" not in inspect(engine).get_table_names()


@pytest.mark.parametrize(
    "blocking_row",
    [
        "UPDATE writes SET ledger = 'sure' WHERE status = 'succeeded'",
        "UPDATE payee_categories SET ledger = 'sure'",
        "UPDATE rules SET sure_account_id = 'sure-acct-1'",
        "INSERT INTO app_settings (key, value) VALUES ('active_ledger', 'sure')",
        "UPDATE rules SET securo_account_id = NULL WHERE is_transfer = false",
        "UPDATE rules SET securo_to_account_id = NULL WHERE is_transfer = true",
        "DELETE FROM writes WHERE status = 'succeeded'",
    ],
    ids=[
        "sure-write", "sure-payee-memory", "sure-rule-account", "sure-active",
        "rule-without-securo-account", "transfer-without-securo-destination",
        "parse-without-write",
    ],
)
def test_downgrade_refuses_data_0011_cannot_hold(fresh_db, blocking_row):
    url, engine = fresh_db
    _seed_0011(engine)
    assert _alembic(["upgrade", "0012"], url).returncode == 0
    with engine.begin() as conn:
        conn.execute(text(blocking_row))

    result = _alembic(["downgrade", "0011"], url)

    # The refusal names the reason and leaves the database at 0012.
    assert result.returncode != 0
    assert "Downgrade from 0012 refused" in result.stderr
    with engine.connect() as conn:
        assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar() == "0012"
    assert "parsed_transactions" in inspect(engine).get_table_names()


def test_failed_upgrade_rolls_back_to_0011(fresh_db):
    url, engine = fresh_db
    ids = _seed_0011(engine)
    # Two writes with one transfer leg id (0011 had no index on it) break
    # the new per-ledger unique index late in the upgrade, after the parse
    # copy and the column renames already ran.
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE writes SET securo_transfer_leg_id = 'leg-dup' WHERE message_id IN (:a, :b)"),
            {"a": ids["written"], "b": ids["dead"]},
        )

    result = _alembic(["upgrade", "0012"], url)

    # One transaction: nothing of 0012 is left behind.
    assert result.returncode != 0
    with engine.connect() as conn:
        assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar() == "0011"
        assert conn.execute(
            text("SELECT status FROM messages WHERE id = :m"), {"m": ids["written"]}
        ).scalar() == "written"
    tables = inspect(engine).get_table_names()
    assert "parsed_transactions" not in tables
    assert "txn_amount" in {c["name"] for c in inspect(engine).get_columns("writes")}
