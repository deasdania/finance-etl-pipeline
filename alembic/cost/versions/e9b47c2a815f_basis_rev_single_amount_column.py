"""basis_rev: one Amount column, not two

The table carried two: ``amount``, which the model and every loader read, and
`` amount`` — the same name with a leading space — which an import created and
which no code has ever looked at. July's figures went into the first, August
onward into the second, so from the pipeline's point of view the revenue simply
was not there. That is why the three percentage columns beside it had to be
typed in by hand instead of being derived from it.

This folds the stray column into the real one (July already has its values, so
COALESCE keeps them) and drops it.

Revision ID: e9b47c2a815f
Revises: a8d4f2c96e15
Create Date: 2026-10-01 00:00:00.000000
"""
from typing import Sequence, Union

from alembic import op

revision: str = 'e9b47c2a815f'
down_revision: Union[str, None] = 'a8d4f2c96e15'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("UPDATE basis_rev SET `amount` = COALESCE(`amount`, ` amount`)")
    op.execute("ALTER TABLE basis_rev DROP COLUMN ` amount`")


def downgrade() -> None:
    op.execute("ALTER TABLE basis_rev ADD COLUMN ` amount` DOUBLE NULL")
