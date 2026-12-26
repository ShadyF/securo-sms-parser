"""Where each ledger write's category came from (#44).

The write job stores the source when it sets the category: the LLM pick,
the payee memory, a transfer, or none. Null means a row written before
this migration; the SMS list works the source out from the data for those.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0014"
down_revision: Union[str, None] = "0013"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("writes", sa.Column("category_source", sa.Text, nullable=True))


def downgrade() -> None:
    op.drop_column("writes", "category_source")
