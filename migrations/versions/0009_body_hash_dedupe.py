"""Duplicate by body hash (owner decision): same SMS text means Duplicate.

A forward is a Duplicate when the SHA-256 of its SMS text matches an earlier
processed message, with no time window and regardless of sender. The column
is indexed but not unique, because Duplicates are stored too.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0009"
down_revision: Union[str, None] = "0008"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Add the column, then hash every stored body the same way ingest does
    # (hex SHA-256 of the UTF-8 text) so old messages count for dedupe.
    op.add_column("messages", sa.Column("body_hash", sa.Text, nullable=True))
    op.execute("UPDATE messages SET body_hash = encode(sha256(convert_to(body, 'UTF8')), 'hex')")
    op.alter_column("messages", "body_hash", nullable=False)
    op.create_index("ix_messages_body_hash", "messages", ["body_hash"])


def downgrade() -> None:
    op.drop_index("ix_messages_body_hash", table_name="messages")
    op.drop_column("messages", "body_hash")
