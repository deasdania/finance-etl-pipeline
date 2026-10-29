"""sales distribution: basis columns, the counterparty master and the output

The schema now holds sales alongside cost, which is why the database itself was
renamed ``cost_distribution_db`` -> ``distribution``.

Three masters answer the sales rules, and two of the three already existed, so
they are extended rather than duplicated:

``basis_coa``
    gains ``income_type`` — "Sales revenues" or "Other operating income" — set
    on revenue accounts only.
``basis_rl``
    gains ``income_type``/``classification``/``location``: the triple a sales
    line resolves its reporting line from. Set on the six lines sales can land
    on; NULL everywhere else.
``basis_location``
    new. The counterparty exceptions list — who is intercompany, and who is in
    Germany. Absence means the default (third party, outside Germany), so it
    stays small.

``sales_distribution`` holds the result at invoice-service-line grain, with
``sales_distribution_run`` recording each run. Kept apart from ``distribution``
for now; the two are merged once the figures are signed off.

Revision ID: d7b2f8a15c94
Revises: c1f4a7b39e58
Create Date: 2026-09-15 00:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'd7b2f8a15c94'
down_revision: Union[str, None] = 'c1f4a7b39e58'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Same WIB clock the other basis tables are stamped with (see e5f7a91c3d02).
_WIB = "UTC_TIMESTAMP() + INTERVAL 7 HOUR"


def upgrade() -> None:
    op.add_column("basis_coa", sa.Column("income_type", sa.String(100), nullable=True))
    op.create_index("ix_basis_coa_income_type", "basis_coa", ["income_type"])

    op.add_column("basis_rl", sa.Column("income_type", sa.String(100), nullable=True))
    op.add_column("basis_rl", sa.Column("classification", sa.String(100), nullable=True))
    op.add_column("basis_rl", sa.Column("location", sa.String(100), nullable=True))
    op.create_index("ix_basis_rl_income_type", "basis_rl", ["income_type"])
    op.create_index("ix_basis_rl_classification", "basis_rl", ["classification"])
    op.create_index("ix_basis_rl_location", "basis_rl", ["location"])

    op.create_table(
        "basis_location",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("contact_id", sa.String(50), nullable=True),
        sa.Column("contact_name", sa.String(200), nullable=True),
        sa.Column("classification", sa.String(100), nullable=True),
        sa.Column("country", sa.String(100), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.text(_WIB)),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.text(_WIB)),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_basis_location_contact_id", "basis_location", ["contact_id"])
    op.create_index("ix_basis_location_contact_name", "basis_location", ["contact_name"])
    op.execute(
        "CREATE TRIGGER trg_basis_location_updated_at BEFORE UPDATE ON basis_location "
        f"FOR EACH ROW SET NEW.updated_at = {_WIB}"
    )

    op.create_table(
        "sales_distribution",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("run_id", sa.Integer(), nullable=True),
        sa.Column("period", sa.Date(), nullable=True),
        sa.Column("date", sa.Date(), nullable=True),
        sa.Column("ref_no", sa.String(100), nullable=True),
        sa.Column("contact", sa.String(200), nullable=True),
        sa.Column("department", sa.String(200), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("service_code", sa.String(50), nullable=True),
        sa.Column("service_name", sa.String(200), nullable=True),
        sa.Column("account_code", sa.String(50), nullable=True),
        sa.Column("account_name", sa.String(200), nullable=True),
        sa.Column("dept_code", sa.String(50), nullable=True),
        sa.Column("status", sa.String(50), nullable=True),
        sa.Column("created_date", sa.Date(), nullable=True),
        sa.Column("subtotal", sa.Numeric(18, 2), nullable=False, server_default="0"),
        sa.Column("vat", sa.Numeric(18, 2), nullable=False, server_default="0"),
        sa.Column("total", sa.Numeric(18, 2), nullable=False, server_default="0"),
        sa.Column("income_type", sa.String(100), nullable=True),
        sa.Column("classification", sa.String(100), nullable=True),
        sa.Column("location", sa.String(100), nullable=True),
        sa.Column("reporting_line", sa.String(200), nullable=True),
        sa.Column("dept", sa.String(200), nullable=True),
        sa.Column("dept_div", sa.String(200), nullable=True),
        sa.Column("pc", sa.String(200), nullable=True),
        sa.Column("source_id", sa.String(100), nullable=True),
        sa.Column("source_line_id", sa.String(100), nullable=True),
        sa.Column("loaded_at", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    for col in ("run_id", "period", "date", "ref_no", "contact", "service_code",
                "account_code", "dept_code", "status", "income_type",
                "classification", "location", "reporting_line", "dept", "pc",
                "source_id", "source_line_id"):
        op.create_index(f"ix_sales_distribution_{col}", "sales_distribution", [col])

    op.create_table(
        "sales_distribution_run",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("run_at", sa.DateTime(), nullable=True),
        sa.Column("period", sa.Date(), nullable=True),
        sa.Column("n_invoice_lines", sa.Integer(), nullable=True),
        sa.Column("n_output_rows", sa.Integer(), nullable=True),
        sa.Column("subtotal_total", sa.Numeric(20, 2), nullable=True),
        sa.Column("vat_total", sa.Numeric(20, 2), nullable=True),
        sa.Column("grand_total", sa.Numeric(20, 2), nullable=True),
        sa.Column("n_unresolved", sa.Integer(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_sales_distribution_run_run_at", "sales_distribution_run", ["run_at"])
    op.create_index("ix_sales_distribution_run_period", "sales_distribution_run", ["period"])


def downgrade() -> None:
    op.drop_table("sales_distribution_run")
    op.drop_table("sales_distribution")
    op.execute("DROP TRIGGER IF EXISTS trg_basis_location_updated_at")
    op.drop_table("basis_location")

    op.drop_index("ix_basis_rl_location", table_name="basis_rl")
    op.drop_index("ix_basis_rl_classification", table_name="basis_rl")
    op.drop_index("ix_basis_rl_income_type", table_name="basis_rl")
    op.drop_column("basis_rl", "location")
    op.drop_column("basis_rl", "classification")
    op.drop_column("basis_rl", "income_type")

    op.drop_index("ix_basis_coa_income_type", table_name="basis_coa")
    op.drop_column("basis_coa", "income_type")
