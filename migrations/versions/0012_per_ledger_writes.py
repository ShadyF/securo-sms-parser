"""Per-ledger data model (#34, ADR 0001): Sure becomes a second ledger.

What a parse extracted moves to ``parsed_transactions`` (one row per SMS).
``writes`` keeps one row per SMS per ledger with only that ledger's parts.
Rules carry an account and a destination per ledger and an explicit
``is_transfer``; payee memory is kept per ledger. ``messages.status`` is the
pipeline stage only: "written" is read from ``writes``.

Every row from before this change is a Securo row. Alembic runs the whole
upgrade in one Postgres transaction, so a failure leaves 0011 untouched.
The downgrade refuses once any Sure data exists, because the old schema has
nowhere to keep it.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0012"
down_revision: Union[str, None] = "0011"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # The parsed transaction: one row per SMS, shared by every ledger write.
    op.create_table(
        "parsed_transactions",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column(
            "message_id", sa.Integer, sa.ForeignKey("messages.id"), nullable=False, unique=True
        ),
        sa.Column(
            "rule_id",
            sa.Integer,
            sa.ForeignKey("rules.id", ondelete="SET NULL", name="fk_parsed_transactions_rule_id"),
            nullable=True,
        ),
        sa.Column("type", sa.Text, nullable=False),
        sa.Column("date", sa.Text, nullable=False),
        sa.Column("amount", sa.Numeric(14, 2), nullable=False),
        sa.Column("currency", sa.Text, nullable=True),
        sa.Column("description", sa.Text, nullable=False),
        sa.Column("payee", sa.Text, nullable=True),
    )

    # Copy the parse out of every write row that holds one. Legacy rows with
    # no stored transaction get none; the write job recomputes those.
    op.execute(
        """
        INSERT INTO parsed_transactions
            (message_id, rule_id, type, date, amount, currency, description, payee)
        SELECT message_id, rule_id, txn_type, txn_date, txn_amount, txn_currency,
               txn_description, txn_payee
        FROM writes
        WHERE txn_type IS NOT NULL AND txn_date IS NOT NULL
          AND txn_amount IS NOT NULL AND txn_description IS NOT NULL
        """
    )

    # Every past write is a Securo write; the default fills them, then goes,
    # so new rows must always name their ledger.
    op.add_column(
        "writes", sa.Column("ledger", sa.Text, nullable=False, server_default="securo")
    )
    op.alter_column("writes", "ledger", server_default=None)

    # Writes keep only the ledger parts, under ledger-neutral names.
    op.drop_constraint("fk_writes_rule_id", "writes", type_="foreignkey")
    for column in ("rule_id", "txn_type", "txn_date", "txn_amount", "txn_currency",
                   "txn_description", "txn_payee"):
        op.drop_column("writes", column)
    op.alter_column("writes", "txn_account_id", new_column_name="account_id")
    op.alter_column("writes", "txn_to_account_id", new_column_name="to_account_id")
    op.alter_column("writes", "txn_category_id", new_column_name="category_id")
    op.alter_column("writes", "securo_transaction_id", new_column_name="ledger_transaction_id")
    op.alter_column("writes", "securo_transfer_leg_id", new_column_name="ledger_transfer_leg_id")

    # One write per SMS per ledger, and a ledger id never recorded twice in
    # one ledger: adoption must not claim another message's transaction.
    op.drop_constraint("writes_message_id_key", "writes", type_="unique")
    op.create_unique_constraint("uq_writes_message_ledger", "writes", ["message_id", "ledger"])
    op.drop_index("uq_writes_securo_transaction_id", table_name="writes")
    op.create_index(
        "uq_writes_ledger_transaction_id", "writes", ["ledger", "ledger_transaction_id"], unique=True
    )
    op.create_index(
        "uq_writes_ledger_transfer_leg_id", "writes", ["ledger", "ledger_transfer_leg_id"], unique=True
    )

    # Rules: one account and destination per ledger, all optional, and an
    # explicit transfer flag taken from the destination they had.
    op.alter_column("rules", "account_id", new_column_name="securo_account_id", nullable=True)
    op.alter_column("rules", "to_account_id", new_column_name="securo_to_account_id")
    op.add_column("rules", sa.Column("sure_account_id", sa.Text, nullable=True))
    op.add_column("rules", sa.Column("sure_to_account_id", sa.Text, nullable=True))
    op.add_column(
        "rules", sa.Column("is_transfer", sa.Boolean, nullable=False, server_default=sa.false())
    )
    # A blank destination from an old save is no destination at all.
    op.execute("UPDATE rules SET securo_to_account_id = NULL WHERE securo_to_account_id = ''")
    op.execute("UPDATE rules SET is_transfer = (securo_to_account_id IS NOT NULL)")

    # Payee memory per ledger: everything remembered so far is Securo's.
    op.add_column(
        "payee_categories",
        sa.Column("ledger", sa.Text, nullable=False, server_default="securo"),
    )
    op.alter_column("payee_categories", "ledger", server_default=None)
    op.drop_constraint("payee_categories_payee_key_key", "payee_categories", type_="unique")
    op.create_unique_constraint(
        "uq_payee_categories_ledger_key", "payee_categories", ["ledger", "payee_key"]
    )

    # The message status is the pipeline stage only; Written is per ledger.
    op.execute("UPDATE messages SET status = 'parsed' WHERE status = 'written'")


def _refuse_if(sql: str, reason: str) -> None:
    # A downgrade that would drop data refuses instead; the transaction rolls back.
    count = op.get_bind().execute(sa.text(sql)).scalar()
    if count:
        raise RuntimeError(f"Downgrade from 0012 refused: {count} {reason}.")


def downgrade() -> None:
    # The old schema holds Securo only: any Sure data, or a rule it cannot
    # express, stops the downgrade before anything changes.
    _refuse_if("SELECT count(*) FROM writes WHERE ledger <> 'securo'", "Sure ledger writes exist")
    _refuse_if(
        "SELECT count(*) FROM payee_categories WHERE ledger <> 'securo'",
        "Sure payee memory rows exist",
    )
    _refuse_if(
        "SELECT count(*) FROM rules WHERE sure_account_id IS NOT NULL"
        " OR sure_to_account_id IS NOT NULL",
        "rules have a Sure account",
    )
    _refuse_if(
        "SELECT count(*) FROM rules WHERE securo_account_id IS NULL"
        " OR is_transfer <> (securo_to_account_id IS NOT NULL)",
        "rules have no Securo account or a transfer flag without a Securo destination",
    )
    _refuse_if(
        "SELECT count(*) FROM app_settings WHERE key = 'active_ledger' AND value <> 'securo'",
        "the active ledger is not Securo",
    )
    _refuse_if(
        "SELECT count(*) FROM parsed_transactions p"
        " WHERE NOT EXISTS (SELECT 1 FROM writes w WHERE w.message_id = p.message_id)",
        "parsed transactions have no write row to hold them",
    )

    # "written" comes back as a message status for every succeeded write.
    op.execute(
        """
        UPDATE messages SET status = 'written'
        WHERE status = 'parsed'
          AND id IN (SELECT message_id FROM writes WHERE status = 'succeeded')
        """
    )

    # Payee memory goes back to one row per payee.
    op.drop_constraint("uq_payee_categories_ledger_key", "payee_categories", type_="unique")
    op.create_unique_constraint("payee_categories_payee_key_key", "payee_categories", ["payee_key"])
    op.drop_column("payee_categories", "ledger")

    # Rules go back to one Securo account and the destination as the flag.
    op.drop_column("rules", "is_transfer")
    op.drop_column("rules", "sure_to_account_id")
    op.drop_column("rules", "sure_account_id")
    op.alter_column("rules", "securo_to_account_id", new_column_name="to_account_id")
    op.alter_column("rules", "securo_account_id", new_column_name="account_id", nullable=False)

    # Writes go back to one Securo row per SMS with the Securo id names.
    op.drop_index("uq_writes_ledger_transfer_leg_id", table_name="writes")
    op.drop_index("uq_writes_ledger_transaction_id", table_name="writes")
    op.drop_constraint("uq_writes_message_ledger", "writes", type_="unique")
    op.create_unique_constraint("writes_message_id_key", "writes", ["message_id"])
    op.alter_column("writes", "ledger_transfer_leg_id", new_column_name="securo_transfer_leg_id")
    op.alter_column("writes", "ledger_transaction_id", new_column_name="securo_transaction_id")
    op.create_index(
        "uq_writes_securo_transaction_id", "writes", ["securo_transaction_id"], unique=True
    )
    op.alter_column("writes", "category_id", new_column_name="txn_category_id")
    op.alter_column("writes", "to_account_id", new_column_name="txn_to_account_id")
    op.alter_column("writes", "account_id", new_column_name="txn_account_id")
    op.drop_column("writes", "ledger")

    # The parse fields move back onto the write row, then their table goes.
    op.add_column("writes", sa.Column("rule_id", sa.Integer, nullable=True))
    op.create_foreign_key(
        "fk_writes_rule_id", "writes", "rules", ["rule_id"], ["id"], ondelete="SET NULL"
    )
    op.add_column("writes", sa.Column("txn_type", sa.Text, nullable=True))
    op.add_column("writes", sa.Column("txn_date", sa.Text, nullable=True))
    op.add_column("writes", sa.Column("txn_amount", sa.Numeric(14, 2), nullable=True))
    op.add_column("writes", sa.Column("txn_currency", sa.Text, nullable=True))
    op.add_column("writes", sa.Column("txn_description", sa.Text, nullable=True))
    op.add_column("writes", sa.Column("txn_payee", sa.Text, nullable=True))
    op.execute(
        """
        UPDATE writes w SET
            rule_id = p.rule_id, txn_type = p.type, txn_date = p.date,
            txn_amount = p.amount, txn_currency = p.currency,
            txn_description = p.description, txn_payee = p.payee
        FROM parsed_transactions p
        WHERE p.message_id = w.message_id
        """
    )
    op.drop_table("parsed_transactions")
