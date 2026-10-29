"""department: clear the update stamps that recorded a load, not a change

41 of the 43 rows carry ``updated_at = 2026-07-29 12:06:04`` against
``created_at = 2026-07-29 11:43:48``. All 41 share that value to the second,
which is the signature of one bulk write rather than 41 separate edits: the old
loader re-merged every row on every run and stamped the lot. None of those
departments had actually changed.

With c4f1a07e35d9 in place the column now means "when this row last changed", so
those stamps are reset to ``created_at`` — never changed since it was created.

To restore them: ``UPDATE department SET updated_at = '2026-07-29 12:06:04'
WHERE created_at = '2026-07-29 11:43:48'``, which is what downgrade() does.

Revision ID: d8e3b16f29a4
Revises: c4f1a07e35d9
Create Date: 2026-10-01 00:00:00.000000
"""
from typing import Sequence, Union

from alembic import op

revision: str = 'd8e3b16f29a4'
down_revision: Union[str, None] = 'c4f1a07e35d9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_BULK_LOAD_CREATED = "2026-07-29 11:43:48"
_BULK_LOAD_STAMPED = "2026-07-29 12:06:04"


def upgrade() -> None:
    # The trigger only fires when dept_name changes, so this writes exactly what
    # it says and is not itself re-stamped.
    op.execute(
        f"UPDATE department SET updated_at = created_at "
        f"WHERE created_at = '{_BULK_LOAD_CREATED}' AND updated_at = '{_BULK_LOAD_STAMPED}'"
    )


def downgrade() -> None:
    op.execute(
        f"UPDATE department SET updated_at = '{_BULK_LOAD_STAMPED}' "
        f"WHERE created_at = '{_BULK_LOAD_CREATED}'"
    )
