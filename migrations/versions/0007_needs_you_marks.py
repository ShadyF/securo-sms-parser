"""Owner marks on the parse row (#19): Discard and Dismiss.

Discard marks a dead-lettered parse "discarded" and Dismiss marks an
Unparsed SMS "dismissed"; both leave the Needs-you queue without touching
the message status (owner decision). The column is free text like the rest.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0007"
down_revision: Union[str, None] = "0006"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("llm_parses", sa.Column("status", sa.Text, nullable=True))


def downgrade() -> None:
    op.drop_column("llm_parses", "status")