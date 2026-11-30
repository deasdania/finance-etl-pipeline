"""key the monthly basis on department and account codes, not names

Seven departments were renamed on 2026-10-01 (D002, D0021, D0023, D0024, D0025,
D0042, D008), and the basis tables named their departments only by name:
basis_fte.dept, basis_rev.div, basis_allocation.new_dept, basis_fixed.new_dept.
A month whose FTE still spelled a department the old way then shared its
headcount out under a name the PC master no longer knew. Lab Distribution's
splits were keyed on the account *name* the same way.

The code columns added here become the join keys; the names stay as labels.
Existing rows are filled by ``python -m cost_distribution.pipeline --fill-codes``
(``make cost-fill-codes``), which resolves each name through basis_pc and
Config.dept_aliases — kept out of the migration because the alias map lives in
code and the fill reports what it could not resolve.

Revision ID: b2e8c4d17a93
Revises: e9b47c2a815f
Create Date: 2026-11-06 00:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'b2e8c4d17a93'
down_revision: Union[str, None] = 'e9b47c2a815f'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# (table, new column, the column it sits after)
_COLUMNS = (
    ("basis_fte", "dept_code", "employee_no"),
    ("basis_rev", "dept_code", "id"),
    ("basis_allocation", "account_code", "basis"),
    ("basis_allocation", "new_dept_code", "account_name"),
    ("basis_fixed", "account_code", "distribution"),
    ("basis_fixed", "new_dept_code", "account_name"),
)


def upgrade() -> None:
    for table, column, after in _COLUMNS:
        # Raw DDL for the AFTER clause, so the code sits beside the name it keys.
        op.execute(f"ALTER TABLE {table} ADD COLUMN {column} VARCHAR(50) NULL AFTER {after}")
        op.create_index(op.f(f"ix_{table}_{column}"), table, [column])


def downgrade() -> None:
    for table, column, _ in reversed(_COLUMNS):
        op.drop_index(op.f(f"ix_{table}_{column}"), table_name=table)
        op.drop_column(table, column)
