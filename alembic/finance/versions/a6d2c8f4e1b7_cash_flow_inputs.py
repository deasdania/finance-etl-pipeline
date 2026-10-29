"""cash flow inputs: opening_balance and revenue_backfill

Two hand-entered tables the cash flow statement reads alongside gl:

``opening_balance``
    the opening-balance journal gl does not have — one row per balance sheet
    account, as at the end of ``as_of``.
``revenue_backfill``
    revenue for Jan–Jun 2026, which never reached gl (sales invoice callbacks
    start in Sep-2026, sales_detail covers Jul–Aug).

Both are created empty; ``make cash-flow-inputs`` prefills the zero rows to be
filled in. Stamps follow department (c4f1a07e35d9): WIB, and ``updated_at``
moves only when a value really changes.

Revision ID: a6d2c8f4e1b7
Revises: d8e3b16f29a4
Create Date: 2026-10-29 00:00:00.000000
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = 'a6d2c8f4e1b7'
down_revision: Union[str, None] = 'd8e3b16f29a4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_WIB = "(UTC_TIMESTAMP() + INTERVAL 7 HOUR)"

# table -> (key columns, value columns the trigger watches)
_TABLES = {
    "opening_balance": (("as_of", sa.Date()), ("debit", "credit")),
    "revenue_backfill": (("period", sa.Date()), ("amount", "vat")),
}


def upgrade() -> None:
    for table, ((date_col, date_type), amounts) in _TABLES.items():
        op.create_table(
            table,
            sa.Column(date_col, date_type, nullable=False),
            sa.Column("coa_code", sa.String(50), nullable=False),
            sa.Column("account_name", sa.String(200), nullable=True),
            *[sa.Column(c, sa.Numeric(18, 2), nullable=False, server_default="0") for c in amounts],
            sa.Column("note", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.text(_WIB)),
            sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.text(_WIB)),
            sa.PrimaryKeyConstraint(date_col, "coa_code"),
        )
        watched = (date_col, "coa_code", "account_name") + amounts + ("note",)
        changed = " OR ".join(f"NOT (NEW.{c} <=> OLD.{c})" for c in watched)
        op.execute(
            f"CREATE TRIGGER trg_{table}_updated_at BEFORE UPDATE ON {table} "
            "FOR EACH ROW "
            f"IF {changed} THEN "
            f"SET NEW.updated_at = {_WIB}; "
            "END IF"
        )


def downgrade() -> None:
    for table in _TABLES:
        op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_updated_at")
        op.drop_table(table)
