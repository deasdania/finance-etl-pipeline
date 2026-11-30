"""service catalogue: which department delivers each service

An invoice raised by a representative office names the office — Medan, Surabaya
— which is a place, not a profit centre. The sale belongs to the department that
performs the service, and only the service says which that is.

Consulted for those invoices alone: on the 881 lines raised by a real operating
department the catalogue agrees with the invoice on just 80, so reading it
everywhere would move revenue to the wrong department.

Revision ID: e4a9c3b71d56
Revises: d7b2f8a15c94
Create Date: 2026-09-15 00:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'e4a9c3b71d56'
down_revision: Union[str, None] = 'd7b2f8a15c94'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_WIB = "UTC_TIMESTAMP() + INTERVAL 7 HOUR"


def upgrade() -> None:
    op.create_table(
        "basis_service",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("service_code", sa.String(50), nullable=True),
        sa.Column("service_name", sa.String(200), nullable=True),
        sa.Column("dept_div", sa.String(200), nullable=True),
        sa.Column("pc", sa.String(200), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.text(_WIB)),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.text(_WIB)),
        sa.PrimaryKeyConstraint("id"),
    )
    for col in ("service_code", "dept_div", "pc"):
        op.create_index(f"ix_basis_service_{col}", "basis_service", [col])
    op.execute(
        "CREATE TRIGGER trg_basis_service_updated_at BEFORE UPDATE ON basis_service "
        f"FOR EACH ROW SET NEW.updated_at = {_WIB}"
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_basis_service_updated_at")
    op.drop_table("basis_service")
