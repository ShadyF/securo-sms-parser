"""Baseline revision.

Creates no tables on purpose: ticket #12 owns infrastructure only.
Ticket #13 adds the messages schema; later tickets add their own revisions.
"""
from typing import Sequence, Union

# revision identifiers, used by Alembic.
revision: str = "0001"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
