"""hold the service catalogue's department as a code, not a name

The catalogue names its department in prose, and for the three labs it names the
*service* instead ("CTS Lab (Sample Analysis )", "Non CTS Lab", "Calibration
Service") — none of which is a department. Storing the resolved ``dept_code``
lets basis_pc stay the one authority on what a department is called, which is
what keeps a rename from silently splitting the two.

The stated name and PC are kept alongside, for audit only.

Revision ID: f1c6a8e42b93
Revises: e4a9c3b71d56
Create Date: 2026-09-15 00:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'f1c6a8e42b93'
down_revision: Union[str, None] = 'e4a9c3b71d56'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("basis_service", sa.Column("dept_code", sa.String(50), nullable=True))
    op.create_index("ix_basis_service_dept_code", "basis_service", ["dept_code"])
    op.drop_index("ix_basis_service_dept_div", table_name="basis_service")
    op.drop_index("ix_basis_service_pc", table_name="basis_service")


def downgrade() -> None:
    op.create_index("ix_basis_service_pc", "basis_service", ["pc"])
    op.create_index("ix_basis_service_dept_div", "basis_service", ["dept_div"])
    op.drop_index("ix_basis_service_dept_code", table_name="basis_service")
    op.drop_column("basis_service", "dept_code")
