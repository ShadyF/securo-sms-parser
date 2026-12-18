"""Pipeline tables for the tracer bullet: messages, rules, writes.

Spec issue #11 owns the data model; later tickets add their own revisions
for suggestions and llm_parses. Status columns stay free text so later
tickets can add statuses without a migration each time.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0002"
down_revision: Union[str, None] = "0001"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Every forwarded SMS lands here; status moves accepted -> parsed -> written
    # (or duplicate for exact forwards that are never reprocessed).
    op.create_table(
        "messages",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("sender", sa.Text, nullable=False),
        sa.Column("body", sa.Text, nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("status", sa.Text, nullable=False),
    )
    # The duplicate check looks up exact sender+body forwards within 24h.
    op.create_index("ix_messages_sender_body", "messages", ["sender", "body"])

    # Ordered per sender; first match wins. Field names mirror the old proxy's
    # config shape (account id, type, named-group regex, FX fields).
    op.create_table(
        "rules",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("sender", sa.Text, nullable=False),
        sa.Column("position", sa.Integer, nullable=False),
        sa.Column("regex", sa.Text, nullable=False),
        sa.Column("type", sa.Text, nullable=False),
        sa.Column("account_id", sa.Text, nullable=False),
        sa.Column("to_account_id", sa.Text, nullable=True),
        sa.Column("fx_fee_percent", sa.Numeric, nullable=True),
        sa.Column("account_currency", sa.Text, nullable=True),
    )
    op.create_index("ix_rules_sender_position", "rules", ["sender", "position"], unique=True)

    # One write row per message: the Securo delivery record for that SMS.
    op.create_table(
        "writes",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("message_id", sa.Integer, sa.ForeignKey("messages.id"), nullable=False, unique=True),
        sa.Column("securo_transaction_id", sa.Text, nullable=True),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("attempts", sa.Integer, nullable=False, server_default="0"),
        sa.Column("last_error", sa.Text, nullable=True),
    )


def downgrade() -> None:
    op.drop_table("writes")
    op.drop_table("rules")
    op.drop_table("messages")