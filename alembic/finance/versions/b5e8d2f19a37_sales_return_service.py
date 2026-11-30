"""carry the service each sales_return line reverses

The same pair sales_invoice gained in a3c7e91f4d28, for the same reason and from
the same place — ``line_items[].product``. A return has to be groupable against
the sale it reverses, and the sales distribution reads both feeds at service
grain, so a return without a service code could not be placed.

Revision ID: b5e8d2f19a37
Revises: a3c7e91f4d28
Create Date: 2026-09-15 00:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'b5e8d2f19a37'
down_revision: Union[str, None] = 'a3c7e91f4d28'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("sales_return", sa.Column("service_code", sa.String(50), nullable=True))
    op.add_column("sales_return", sa.Column("service_name", sa.String(200), nullable=True))
    op.create_index("ix_sales_return_service_code", "sales_return", ["service_code"])


def downgrade() -> None:
    op.drop_index("ix_sales_return_service_code", table_name="sales_return")
    op.drop_column("sales_return", "service_name")
    op.drop_column("sales_return", "service_code")
