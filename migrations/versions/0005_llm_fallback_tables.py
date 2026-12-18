"""LLM fallback tables: llm_parses and suggestions (#15).

Spec #11 owns the data model; this revision adds the two tables the LLM
fallback writes. attempts and last_error mirror the writes table so a parse
job dead-letters exactly like a write job.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0005"
down_revision: Union[str, None] = "0004"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # One parse row per message: the LLM output, provider, and verdict.
    op.create_table(
        "llm_parses",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("message_id", sa.Integer, sa.ForeignKey("messages.id"), nullable=False, unique=True),
        sa.Column("provider", sa.Text, nullable=True),
        sa.Column("parsed", sa.JSON, nullable=True),
        sa.Column("verdict", sa.Text, nullable=True),
        sa.Column("attempts", sa.Integer, nullable=False, server_default="0"),
        sa.Column("last_error", sa.Text, nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )

    # LLM proposals awaiting approval; nothing reaches Securo before then.
    op.create_table(
        "suggestions",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("parse_id", sa.Integer, sa.ForeignKey("llm_parses.id"), nullable=False),
        sa.Column("proposed_regex", sa.Text, nullable=False),
        sa.Column("suggested_account_id", sa.Text, nullable=True),
        sa.Column("suggested_type", sa.Text, nullable=False),
        sa.Column("suggested_category", sa.Text, nullable=True),
        sa.Column("verdict", sa.Text, nullable=True),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("suggestions")
    op.drop_table("llm_parses")
