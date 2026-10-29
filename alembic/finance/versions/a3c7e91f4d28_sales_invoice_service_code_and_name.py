"""carry the service each sales_invoice line sold

Zahir states the service on ``line_items[].product`` — code ``306D0401``, name
``CTS (Lab Sample)`` — and until now the transform dropped it, leaving the line's
subject readable only from the free-text ``description``.

The pair is named to match ``sales_detail``, which already carries
``service_code``/``service_name`` for the workbook feed, so the two sales sources
can be grouped by service side by side.

Nullable because only rows that come from a line item have one: the A/R row is
raised from ``payments[]`` and settles the document, not a service.

Revision ID: a3c7e91f4d28
Revises: f92a4c1d6b30
Create Date: 2026-09-15 00:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'a3c7e91f4d28'
down_revision: Union[str, None] = 'f92a4c1d6b30'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("sales_invoice", sa.Column("service_code", sa.String(50), nullable=True))
    op.add_column("sales_invoice", sa.Column("service_name", sa.String(200), nullable=True))
    op.create_index("ix_sales_invoice_service_code", "sales_invoice", ["service_code"])


def downgrade() -> None:
    op.drop_index("ix_sales_invoice_service_code", table_name="sales_invoice")
    op.drop_column("sales_invoice", "service_name")
    op.drop_column("sales_invoice", "service_code")
