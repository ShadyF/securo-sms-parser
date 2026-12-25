"""The ledger a stopped LLM parse waits on (#39).

The LLM parse reads the active ledger's account and category lists (#43).
A credential refusal on that fetch joins that ledger's auth episode, so the
parse row records which ledger refused. Null means Securo: every parse
stored before this migration read Securo's lists.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0013"
down_revision: Union[str, None] = "0012"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("llm_parses", sa.Column("ledger", sa.Text, nullable=True))


def downgrade() -> None:
    op.drop_column("llm_parses", "ledger")
