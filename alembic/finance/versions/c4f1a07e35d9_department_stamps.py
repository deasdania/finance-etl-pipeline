"""department: created_at = first insert, updated_at = when it actually changed

Both columns existed but neither meant what its name says. ``updated_at`` was
rewritten on every loader run whether or not anything had changed — 41 of the 43
rows carry one identical stamp, which records when the listing was last loaded,
not when the department was last edited. One row (D13) carried no stamp at all,
having been inserted outside the loader.

After this:

``created_at``
    stamped once by the column default when the row is inserted, and never
    written again by the pipeline. A manual correction is still possible — the
    guarantee is about what the loader does, not a lock.
``updated_at``
    moves only when a value really changes. The trigger compares the new row
    against the old one and leaves the stamp alone when they match, so even a
    blind ``UPDATE`` that rewrites the same name is not recorded as a change.

Stamps are Jakarta local time (WIB), as everywhere else in the project — hence
``UTC_TIMESTAMP() + INTERVAL 7 HOUR`` rather than ``CURRENT_TIMESTAMP``, which
would follow the database host's timezone.

Revision ID: c4f1a07e35d9
Revises: b5e8d2f19a37
Create Date: 2026-10-01 00:00:00.000000
"""
from typing import Sequence, Union

from alembic import op

revision: str = 'c4f1a07e35d9'
down_revision: Union[str, None] = 'b5e8d2f19a37'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_WIB = "(UTC_TIMESTAMP() + INTERVAL 7 HOUR)"

# D13 "MD's Secretary" was inserted straight into the table and has no stamp.
# The earliest evidence it existed is its first ledger row, whose callback
# arrived at this moment; anything else would be a guess dressed up as a fact.
_D13_FIRST_SEEN = "2026-09-21 17:19:17"


def upgrade() -> None:
    op.execute(
        f"UPDATE department SET created_at = '{_D13_FIRST_SEEN}' WHERE created_at IS NULL"
    )
    # An unstamped row has never been edited, so its two stamps are the same.
    op.execute("UPDATE department SET updated_at = created_at WHERE updated_at IS NULL")

    op.execute(f"ALTER TABLE department MODIFY created_at DATETIME NOT NULL DEFAULT {_WIB}")
    op.execute(f"ALTER TABLE department MODIFY updated_at DATETIME NOT NULL DEFAULT {_WIB}")

    # `<=>` is NULL-safe equality: it treats two NULLs as equal, so a row whose
    # name is unchanged never looks "different" on account of a NULL.
    op.execute(
        "CREATE TRIGGER trg_department_updated_at BEFORE UPDATE ON department "
        "FOR EACH ROW "
        "IF NOT (NEW.dept_name <=> OLD.dept_name) THEN "
        f"SET NEW.updated_at = {_WIB}; "
        "END IF"
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_department_updated_at")
    op.execute("ALTER TABLE department MODIFY created_at DATETIME NULL")
    op.execute("ALTER TABLE department MODIFY updated_at DATETIME NULL")
