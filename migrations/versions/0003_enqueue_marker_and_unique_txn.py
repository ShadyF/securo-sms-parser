"""Enqueue marker and unique Securo transaction id.

Revision 0003 for #13 review fixes: the dedupe window must not count rows
whose enqueue failed (a resend then reprocesses instead of hitting the
window), and adoption must never claim a Securo id another message already
recorded.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0003"
down_revision: Union[str, None] = "0002"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Set once the parse job is queued; NULL means "no job, safe to resend".
    op.add_column(
        "messages",
        sa.Column("enqueued_at", sa.DateTime(timezone=True), nullable=True),
    )
    # One Securo transaction per write row: a retry adopts only unclaimed ids.
    op.create_index(
        "uq_writes_securo_transaction_id",
        "writes",
        ["securo_transaction_id"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("uq_writes_securo_transaction_id", table_name="writes")
    op.drop_column("messages", "enqueued_at")