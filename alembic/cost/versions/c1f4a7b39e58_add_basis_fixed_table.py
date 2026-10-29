"""hold the Fixed split factors in their own global table

``FTE - *`` and ``Revenue - *`` percentages are derived from a month's headcount
and revenue, but the remaining methods — Lab Distribution, Corporate Services,
Surabaya Distribution, PE Product Distribution, Bank Administrative, Corporate
Finance — are stated by hand and carry over unchanged from month to month. They
lived only inside each month's ``basis_allocation``, so a new month could not be
built without the previous month's rows to copy: AUG-2026 had its headcount and
revenue loaded but no ALLOCATION, and ``--rebuild-allocation`` refused to run
because it reads that very table.

``basis_fixed`` holds them once, globally, like the other policy tables. A month
is then built from this table plus its own FTE/REV, and a percentage edited here
applies from the next rebuild onward.

Seeded from the newest period that has ALLOCATION rows — the curated values in
the database, not the workbook's, which no longer match it.

Revision ID: c1f4a7b39e58
Revises: b8d3f5027ce1
Create Date: 2026-09-02 00:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'c1f4a7b39e58'
down_revision: Union[str, None] = 'b8d3f5027ce1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# Same WIB clock every other table in this database stamps with.
_WIB = "(UTC_TIMESTAMP() + INTERVAL 7 HOUR)"


def upgrade() -> None:
    op.create_table(
        "basis_fixed",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("distribution", sa.String(length=100), nullable=True),
        sa.Column("account_name", sa.String(length=200), nullable=True),
        sa.Column("new_dept", sa.String(length=200), nullable=True),
        sa.Column("percentage", sa.Numeric(precision=30, scale=20), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_basis_fixed_distribution"), "basis_fixed", ["distribution"])
    op.create_index(op.f("ix_basis_fixed_account_name"), "basis_fixed", ["account_name"])
    op.create_index(op.f("ix_basis_fixed_new_dept"), "basis_fixed", ["new_dept"])

    op.execute(f"ALTER TABLE basis_fixed MODIFY created_at DATETIME NOT NULL DEFAULT {_WIB}")
    op.execute(f"ALTER TABLE basis_fixed MODIFY updated_at DATETIME NOT NULL DEFAULT {_WIB}")
    op.execute(
        "CREATE TRIGGER trg_basis_fixed_updated_at BEFORE UPDATE ON basis_fixed "
        "FOR EACH ROW SET NEW.updated_at = UTC_TIMESTAMP() + INTERVAL 7 HOUR"
    )

    # Seed from the newest period that has ALLOCATION rows, taking only the rows
    # the recompute never touches (basis = 'Fixed'). Nothing to copy on a fresh
    # database — the table is then filled by --import-fixed.
    op.execute(
        """
        INSERT INTO basis_fixed (distribution, account_name, new_dept, percentage)
        SELECT distribution, account_name, new_dept, percentage
        FROM basis_allocation
        WHERE basis = 'Fixed'
          AND period = (SELECT MAX(period) FROM basis_allocation WHERE basis = 'Fixed')
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_basis_fixed_updated_at")
    op.drop_index(op.f("ix_basis_fixed_new_dept"), table_name="basis_fixed")
    op.drop_index(op.f("ix_basis_fixed_account_name"), table_name="basis_fixed")
    op.drop_index(op.f("ix_basis_fixed_distribution"), table_name="basis_fixed")
    op.drop_table("basis_fixed")
