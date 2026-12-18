"""Optional Securo category on the rule (#18 decision, needed by #17).

The rule stores a Securo category_id and the write path sends it on every
create. Existing rules keep no category: the column is nullable.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0006"
down_revision: Union[str, None] = "0005"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("rules", sa.Column("category_id", sa.Text, nullable=True))


def downgrade() -> None:
    op.drop_column("rules", "category_id")