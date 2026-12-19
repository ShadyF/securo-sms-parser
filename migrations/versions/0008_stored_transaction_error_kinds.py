"""Stored transaction and failure kinds (#7, #8, #10).

The write row stores the transaction the parse step produced, so a retry
resends exactly that data and money stays Decimal end to end. Both job
tables gain an error_kind column; the backfill derives it (and the explicit
dead status) from the old last_error/attempts derivation so the queue keeps
showing the same rows.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0008"
down_revision: Union[str, None] = "0007"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# The attempt cap the old derivation used (app.config.MAX_ATTEMPTS).
MAX_ATTEMPTS = 4


def upgrade() -> None:
    # The transaction the parse step stored (#8) and the rule that produced it.
    op.add_column("writes", sa.Column("rule_id", sa.Integer, nullable=True))
    op.add_column("writes", sa.Column("txn_account_id", sa.Text, nullable=True))
    op.add_column("writes", sa.Column("txn_type", sa.Text, nullable=True))
    op.add_column("writes", sa.Column("txn_date", sa.Text, nullable=True))
    op.add_column("writes", sa.Column("txn_amount", sa.Numeric(14, 2), nullable=True))
    op.add_column("writes", sa.Column("txn_currency", sa.Text, nullable=True))
    op.add_column("writes", sa.Column("txn_description", sa.Text, nullable=True))
    op.add_column("writes", sa.Column("txn_payee", sa.Text, nullable=True))
    op.add_column("writes", sa.Column("txn_category_id", sa.Text, nullable=True))
    # A deleted rule nulls the pointer; the stored transaction still stands
    # (#8: the write resends what the parse produced, rule or not).
    op.create_foreign_key(
        "fk_writes_rule_id", "writes", "rules", ["rule_id"], ["id"],
        ondelete="SET NULL",
    )

    # The failure class columns (#7).
    op.add_column("writes", sa.Column("error_kind", sa.Text, nullable=True))
    op.add_column("llm_parses", sa.Column("error_kind", sa.Text, nullable=True))

    # Backfill the kinds from the stored error text, then make the old
    # derived-dead rows explicit so the queue queries columns only.
    conn = op.get_bind()
    conn.execute(
        sa.text(
            """
            UPDATE writes SET error_kind = CASE
                WHEN last_error IS NULL THEN NULL
                WHEN last_error LIKE '%MCP auth failed (401)%' THEN 'auth'
                WHEN last_error LIKE '%timed out%' THEN 'timeout'
                WHEN last_error LIKE '%no transaction%' THEN 'no_transaction'
                ELSE 'other'
            END
            """
        )
    )
    conn.execute(
        sa.text(
            """
            UPDATE llm_parses SET error_kind = CASE
                WHEN last_error IS NULL THEN NULL
                WHEN last_error LIKE '%MCP auth failed (401)%' THEN 'auth'
                WHEN last_error LIKE '%timed out%' THEN 'timeout'
                WHEN last_error LIKE '%no LLM provider%' THEN 'no_provider'
                ELSE 'other'
            END
            """
        )
    )
    conn.execute(
        sa.text(
            f"""
            UPDATE writes SET status = 'dead'
            WHERE status = 'pending' AND attempts >= {MAX_ATTEMPTS}
              AND last_error IS NOT NULL
            """
        )
    )
    conn.execute(
        sa.text(
            f"""
            UPDATE llm_parses SET status = 'dead'
            WHERE status IS NULL AND attempts >= {MAX_ATTEMPTS}
              AND last_error IS NOT NULL
            """
        )
    )


def downgrade() -> None:
    # Pre-0008 code derived a dead LLM parse from attempts + last_error with
    # status unset (MAX_ATTEMPTS = 4 was the value frozen at deploy,
    # RETRY_COUNT + 1); clear the explicit marks so the derivation matches.
    # Writes derived dead from their explicit status in both versions, so
    # their status stays as stored.
    conn = op.get_bind()
    conn.execute(sa.text("UPDATE llm_parses SET status = NULL WHERE status = 'dead'"))
    op.drop_column("llm_parses", "error_kind")
    op.drop_column("writes", "error_kind")
    op.drop_constraint("fk_writes_rule_id", "writes", type_="foreignkey")
    op.drop_column("writes", "txn_payee")
    op.drop_column("writes", "txn_description")
    op.drop_column("writes", "txn_category_id")
    op.drop_column("writes", "txn_currency")
    op.drop_column("writes", "txn_amount")
    op.drop_column("writes", "txn_date")
    op.drop_column("writes", "txn_type")
    op.drop_column("writes", "txn_account_id")
    op.drop_column("writes", "rule_id")