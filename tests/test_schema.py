"""Schema contract: the #13 tables exist with the spec's key fields after migrations."""

from sqlalchemy import inspect


def _columns(engine, table: str) -> set[str]:
    return {column["name"] for column in inspect(engine).get_columns(table)}


def test_pipeline_tables_exist_after_migrations(engine):
    tables = set(inspect(engine).get_table_names())

    assert {"messages", "rules", "writes"} <= tables


def test_messages_table_fields(engine):
    assert {"id", "sender", "body", "received_at", "status"} <= _columns(engine, "messages")


def test_rules_table_fields(engine):
    assert {
        "id",
        "sender",
        "position",
        "regex",
        "type",
        "account_id",
        "to_account_id",
        "fx_fee_percent",
        "account_currency",
    } <= _columns(engine, "rules")


def test_writes_table_fields(engine):
    assert {
        "id",
        "message_id",
        "securo_transaction_id",
        "status",
        "attempts",
        "last_error",
    } <= _columns(engine, "writes")