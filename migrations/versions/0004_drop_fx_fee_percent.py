"""Drop the FX fee field: amounts are written exactly as captured.

Issue #11 decision: no fee is applied at write time; the currency rides
along on the create call and Securo corrects the number from the bank
statement.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0004"
down_revision: Union[str, None] = "0003"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.drop_column("rules", "fx_fee_percent")


def downgrade() -> None:
    op.add_column("rules", sa.Column("fx_fee_percent", sa.Numeric, nullable=True))