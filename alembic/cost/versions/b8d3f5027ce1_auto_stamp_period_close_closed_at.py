"""stamp period_close.closed_at automatically

``close_period()`` has always set ``closed_at`` itself, but a period closed by
hand — straight INSERT/UPDATE from a SQL client — left it NULL. That is how
2026-07-01 came to sit there as ``closed`` with no stamp at all.

Triggers close the gap, so the column is filled no matter who writes the row:

- the stamp is taken **when the period becomes closed**, not on every edit, so
  fixing a typo in ``note`` does not rewrite when the close happened;
- a value supplied by the statement always wins — ``close_period()`` keeps
  passing ``now_jakarta()`` and the trigger leaves it alone;
- dropping back out of ``closed`` clears the stamp, since a period that is open
  has no close time. ``reopen_period()`` deletes the row outright, so this only
  matters for a status edited by hand.

WIB (``UTC_TIMESTAMP() + INTERVAL 7 HOUR``) matches every other machine clock in
this database and does not depend on the MySQL host's own timezone.

Rows already closed but unstamped are backfilled on the convention the table
itself established — 2026-01-01 closed at 2026-02-01, 2026-02-01 at 2026-03-01 —
that is, the first day of the following month. This is a logical date, not a
recovered clock reading: when 2026-07-01 was actually closed is not recorded
anywhere, so the alternative would be to stamp it with today's date and claim
something untrue.

Revision ID: b8d3f5027ce1
Revises: a3e7b19c6d42
Create Date: 2026-08-07 00:00:00.000000
"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'b8d3f5027ce1'
down_revision: Union[str, None] = 'a3e7b19c6d42'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_WIB = "UTC_TIMESTAMP() + INTERVAL 7 HOUR"


def upgrade() -> None:
    op.execute(
        "UPDATE period_close SET closed_at = DATE_ADD(period, INTERVAL 1 MONTH) "
        "WHERE closed_at IS NULL AND status = 'closed'"
    )

    op.execute("DROP TRIGGER IF EXISTS trg_period_close_closed_at_ins")
    op.execute(f"""
        CREATE TRIGGER trg_period_close_closed_at_ins
        BEFORE INSERT ON period_close
        FOR EACH ROW
        BEGIN
            IF NEW.status = 'closed' AND NEW.closed_at IS NULL THEN
                SET NEW.closed_at = {_WIB};
            END IF;
        END
    """)

    op.execute("DROP TRIGGER IF EXISTS trg_period_close_closed_at_upd")
    # `<=>` is NULL-safe equality: it tells "the statement did not touch
    # closed_at" apart from "the statement set it to NULL on purpose".
    op.execute(f"""
        CREATE TRIGGER trg_period_close_closed_at_upd
        BEFORE UPDATE ON period_close
        FOR EACH ROW
        BEGIN
            IF NEW.status = 'closed' THEN
                IF NEW.closed_at IS NULL
                   OR (OLD.status <> 'closed' AND NEW.closed_at <=> OLD.closed_at) THEN
                    SET NEW.closed_at = {_WIB};
                END IF;
            ELSEIF NEW.closed_at <=> OLD.closed_at THEN
                SET NEW.closed_at = NULL;
            END IF;
        END
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_period_close_closed_at_ins")
    op.execute("DROP TRIGGER IF EXISTS trg_period_close_closed_at_upd")
