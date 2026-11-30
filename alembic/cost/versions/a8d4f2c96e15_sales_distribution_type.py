"""say which feed each sales_distribution row came from

The table now holds returns as well as invoices. A return is already recognisable
by its negative figures, but a reader should not have to infer the source from
the sign of a number.

Revision ID: a8d4f2c96e15
Revises: f1c6a8e42b93
Create Date: 2026-09-15 00:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'a8d4f2c96e15'
down_revision: Union[str, None] = 'f1c6a8e42b93'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("sales_distribution", sa.Column("type", sa.String(50), nullable=True))
    op.create_index("ix_sales_distribution_type", "sales_distribution", ["type"])


def downgrade() -> None:
    op.drop_index("ix_sales_distribution_type", table_name="sales_distribution")
    op.drop_column("sales_distribution", "type")
