"""Category per SMS and transfer rules (#21).

Rules lose their category: each SMS gets its own, from the payee memory or
the LLM, and goes out with none when neither knows (owner decision). The payee memory is a new table. A transfer rule names its
destination in the existing rules.to_account_id; the write row snapshots it
and records the second leg's Securo id.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0010"
down_revision: Union[str, None] = "0009"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Existing rule categories are dropped, not migrated (owner decision).
    op.drop_column("rules", "category_id")

    # The transfer destination and the second leg ride on the write row.
    op.add_column("writes", sa.Column("txn_to_account_id", sa.Text, nullable=True))
    op.add_column("writes", sa.Column("securo_transfer_leg_id", sa.Text, nullable=True))

    # One remembered category per payee key.
    op.create_table(
        "payee_categories",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("payee_key", sa.Text, nullable=False, unique=True),
        sa.Column("category_id", sa.Text, nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_table("payee_categories")
    op.drop_column("writes", "securo_transfer_leg_id")
    op.drop_column("writes", "txn_to_account_id")
    op.add_column("rules", sa.Column("category_id", sa.Text, nullable=True))
