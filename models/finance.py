"""
Finance Database (finance_db) — Models

Destination database for ETL output:
- parsed callback layer
- transaction tables
- accounting layer
- ETL audit log
"""

from datetime import datetime, timezone
from sqlalchemy import (
    Column, Integer, String, Numeric, Date, DateTime, Text,
    UniqueConstraint, Index, create_engine, func
)
from sqlalchemy.orm import declarative_base, sessionmaker

from cost_distribution.periods import now_jakarta

FinanceBase = declarative_base()


class TransactionLineMixin:
    date = Column(Date, nullable=True, index=True)
    type = Column(String(50), nullable=False, index=True)
    ref_no = Column(String(100), nullable=False, index=True)

    contact = Column(String(200), nullable=True, index=True)
    description = Column(Text, nullable=True)
    note = Column(Text, nullable=True)

    # Department as the Zahir callback states it: `dept_code` is the stable
    # identifier, `department` the display name. Kept as a pair because the name
    # alone is not a key — "System Certification Services" has been issued under
    # both D01 and D010, so a rename cannot be resolved from the name later.
    dept_code = Column(String(50), nullable=True, index=True)
    department = Column(String(200), nullable=True, index=True)
    project = Column(String(200), nullable=True, index=True)

    debit = Column(Numeric(18, 2), nullable=False, default=0)
    credit = Column(Numeric(18, 2), nullable=False, default=0)
    amount = Column(Numeric(18, 2), nullable=False, default=0)

    account_code = Column(String(50), nullable=True, index=True)
    coa_name = Column(String(200), nullable=True)

    source_id = Column(String(100), nullable=False, index=True)
    source_line_id = Column(String(100), nullable=True, index=True)

    # `currency` is the line/booking currency (its code); `original_currency`
    # holds the row `amount` expressed in that original currency (amount /
    # exchange_rate — the foreign-currency value for FX documents, else = amount).
    currency = Column(String(10), nullable=True, default="IDR")
    original_currency = Column(Numeric(18, 2), nullable=True)
    exchange_rate = Column(Numeric(18, 6), nullable=True, default=1)

    status = Column(String(50), nullable=True, index=True)
    created_at = Column(DateTime, nullable=True, index=True)
    created_by = Column(String(200), nullable=True)


class SalesReferenceMixin:
    sales_ref_no = Column(String(100), nullable=True, index=True)
    sales_date = Column(Date, nullable=True, index=True)
    sales_id = Column(String(100), nullable=True, index=True)


class PurchaseReferenceMixin:
    purchase_ref_no = Column(String(100), nullable=True, index=True)
    purchase_date = Column(Date, nullable=True, index=True)
    purchase_id = Column(String(100), nullable=True, index=True)


class ManualJournal(FinanceBase, TransactionLineMixin):
    __tablename__ = "manual_journal"
    id = Column(Integer, primary_key=True, autoincrement=True)

    __table_args__ = (
        UniqueConstraint("source_id", "source_line_id", name="uq_manual_journal_source_line"),
    )


class SalesInvoice(FinanceBase, TransactionLineMixin):
    __tablename__ = "sales_invoice"
    id = Column(Integer, primary_key=True, autoincrement=True)

    # The service sold on the line, from Zahir's `line_items[].product`. Named
    # to match `sales_detail`, which carries the same pair for the workbook feed,
    # so the two sales sources can be read side by side. Only rows that come from
    # a line item carry them; the A/R row is the document's, not a service's.
    service_code = Column(String(50), nullable=True, index=True)
    service_name = Column(String(200), nullable=True)

    __table_args__ = (
        UniqueConstraint("source_id", "source_line_id", name="uq_sales_invoice_source_line"),
    )


class SalesReturn(FinanceBase, TransactionLineMixin, SalesReferenceMixin):
    __tablename__ = "sales_return"
    id = Column(Integer, primary_key=True, autoincrement=True)

    # The service being returned, from `line_items[].product` — the same pair
    # sales_invoice carries, so a return can be grouped against the sale it
    # reverses. Only rows raised from a line item have one.
    service_code = Column(String(50), nullable=True, index=True)
    service_name = Column(String(200), nullable=True)

    __table_args__ = (
        UniqueConstraint("source_id", "source_line_id", name="uq_sales_return_source_line"),
    )


class ReceivablePayment(FinanceBase, TransactionLineMixin, SalesReferenceMixin):
    __tablename__ = "receivable_payment"
    id = Column(Integer, primary_key=True, autoincrement=True)

    __table_args__ = (
        UniqueConstraint("source_id", "source_line_id", "sales_ref_no", name="uq_receivable_payment_source_line"),
    )


class PurchaseInvoice(FinanceBase, TransactionLineMixin):
    __tablename__ = "purchase_invoice"
    id = Column(Integer, primary_key=True, autoincrement=True)

    __table_args__ = (
        UniqueConstraint("source_id", "source_line_id", name="uq_purchase_invoice_source_line"),
    )


class PurchaseReturn(FinanceBase, TransactionLineMixin, PurchaseReferenceMixin):
    __tablename__ = "purchase_return"
    id = Column(Integer, primary_key=True, autoincrement=True)

    __table_args__ = (
        UniqueConstraint("source_id", "source_line_id", name="uq_purchase_return_source_line"),
    )


class PayablePayment(FinanceBase, TransactionLineMixin, PurchaseReferenceMixin):
    __tablename__ = "payable_payment"
    id = Column(Integer, primary_key=True, autoincrement=True)

    __table_args__ = (
        UniqueConstraint("source_id", "source_line_id", "purchase_ref_no", name="uq_payable_payment_source_line"),
    )


class CashIn(FinanceBase, TransactionLineMixin):
    __tablename__ = "cash_in"
    id = Column(Integer, primary_key=True, autoincrement=True)

    __table_args__ = (
        UniqueConstraint("source_id", "source_line_id", name="uq_cash_in_source_line"),
    )


class CashOut(FinanceBase, TransactionLineMixin):
    __tablename__ = "cash_out"
    id = Column(Integer, primary_key=True, autoincrement=True)

    __table_args__ = (
        UniqueConstraint("source_id", "source_line_id", name="uq_cash_out_source_line"),
    )


class EtlState(FinanceBase):
    """Key-value store for ETL run state.

    Holds the incremental extraction watermark: the max source `created_at`
    already processed. Each run pulls only callbacks newer than this (minus a
    small overlap), so new/edited/cancelled transactions are never left behind
    while old, untouched history is not re-scanned every run.
    """

    __tablename__ = "etl_state"

    state_key = Column(String(100), primary_key=True)
    watermark = Column(DateTime, nullable=True)
    updated_at = Column(DateTime, nullable=True)


class ActivityLog(FinanceBase):
    """User activity / audit trail — one row per source callback (action).

    Every finance-module callback is recorded as an activity: who performed what
    action (create / update / delete) on which document, and when. This is
    independent of the ledger load (which keeps only approved, latest,
    non-deleted rows), so drafts, edits and deletes all appear here. Keyed on
    `callback_id` for idempotent upserts across re-runs and backfills.

    `created_date` / `created_by` describe the action itself (the actor and time
    of this callback's change — `updated`, falling back to `created`), not
    necessarily the document's original creation.
    """

    __tablename__ = "activity_log"
    id = Column(Integer, primary_key=True, autoincrement=True)

    created_date = Column(DateTime, nullable=True, index=True)
    created_by = Column(String(200), nullable=True, index=True)
    created_by_email = Column(String(200), nullable=True)

    activity_type = Column(String(20), nullable=True, index=True)  # create/update/delete
    action = Column(String(20), nullable=True)  # POST/PUT/PATCH/DELETE

    module = Column(String(50), nullable=True, index=True)
    endpoint = Column(String(50), nullable=True)

    ref_no = Column(String(100), nullable=True, index=True)
    source_id = Column(String(100), nullable=True, index=True)
    status = Column(String(50), nullable=True, index=True)
    doc_date = Column(Date, nullable=True, index=True)
    note = Column(Text, nullable=True)

    callback_id = Column(String(100), nullable=False)
    callback_at = Column(DateTime, nullable=True, index=True)

    __table_args__ = (
        UniqueConstraint("callback_id", name="uq_activity_log_callback"),
    )


class GeneralLedger(FinanceBase, TransactionLineMixin):
    """Unified general ledger — every module's line rows land here.

    Each of the nine subledger tables is written as usual, and the same
    transformed rows are also upserted here so the whole company posts to a
    single ledger. Because `source_id`/`source_line_id` are only unique within a
    module, the business key is scoped by `type` (the source endpoint, e.g.
    "sales_invoices"). `ref_key` disambiguates payment allocations where one
    payment line is split across several invoices/purchases (same source_line_id,
    different reference document).
    """

    __tablename__ = "gl"
    id = Column(Integer, primary_key=True, autoincrement=True)

    # Module discriminator (loader key, e.g. "sales_invoice"). `type` above holds
    # the source endpoint; `module` mirrors the ETL module name for reporting.
    module = Column(String(50), nullable=False, index=True)

    # Reference document key for payment allocations; "" when not applicable.
    ref_key = Column(String(200), nullable=False, default="")

    # Reporting enrichment joined from accounting.coa. gl account codes are a
    # simplified form of the coa codes (dashes dropped, trailing zeros trimmed),
    # so the join is done on a normalized key — see load/gl_reporting.py.
    # `coa_code` is the matched original coa account_code (the reconciled
    # reference); `reporting` is the coa statement group (e.g. "Balance Sheet").
    coa_code = Column(String(50), nullable=True, index=True)
    reporting = Column(String(50), nullable=True, index=True)

    __table_args__ = (
        UniqueConstraint(
            "type", "source_id", "source_line_id", "ref_key", name="uq_gl_type_source_line"
        ),
    )

class SalesDetail(FinanceBase):
    """Manually imported sales invoice lines (module ``sales_detail``).

    Zahir has no callback for sales invoices, so this table is filled from the
    ``sales_detail.xlsx`` workbook instead of the source database. It is the
    *document* store — one row per invoice line (service) — from which the
    journal in ``gl`` is generated; see ``transforms.sales_detail``.

    Grain: one invoice (``ref_no``) carries one or more service lines, unique on
    (``ref_no``, ``service_code``).

    ``currency``/``exchange_rate`` are not in the source workbook. They are
    carried here because the journal depends on them: a non-IDR invoice books
    its receivable to Foreign A/R instead of Domestic A/R. Both default to the
    IDR case, so an import that says nothing about currency behaves as before.
    """

    __tablename__ = "sales_detail"

    id = Column(Integer, primary_key=True, autoincrement=True)

    date = Column(Date, nullable=False, index=True)
    ref_no = Column(String(100), nullable=False, index=True)
    contact = Column(String(200), nullable=True, index=True)
    # Same pairing as the ledger: the code is the key, the name a label.
    dept_code = Column(String(100), nullable=True, index=True)
    dept = Column(String(200), nullable=True, index=True)
    description = Column(Text, nullable=True)

    service_code = Column(String(50), nullable=False, index=True)
    service_name = Column(String(200), nullable=True)
    service = Column(String(260), nullable=True)

    # ``account`` is the revenue account *name* as the workbook spells it;
    # ``account_code`` is the accounting.coa code it resolved to on import, so a
    # renamed account never silently re-points an existing row.
    account = Column(String(200), nullable=True, index=True)
    account_code = Column(String(50), nullable=True, index=True)

    subtotal = Column(Numeric(18, 2), nullable=False, default=0)
    tax = Column(Numeric(18, 2), nullable=False, default=0)
    total = Column(Numeric(18, 2), nullable=False, default=0)

    currency = Column(String(10), nullable=False, default="IDR")
    exchange_rate = Column(Numeric(18, 6), nullable=False, default=1)

    status = Column(String(50), nullable=True, index=True)
    created_at = Column(DateTime, nullable=True, index=True)   # document creation, from source
    period = Column(Date, nullable=True, index=True)           # month anchored at the 1st

    # Reporting attributes carried straight through from the workbook.
    income_type = Column(String(100), nullable=True)
    classification = Column(String(100), nullable=True)
    location = Column(String(100), nullable=True)
    reporting_line = Column(String(200), nullable=True)

    new_dept = Column(String(200), nullable=True, index=True)
    dept_div = Column(String(200), nullable=True)
    pc = Column(String(200), nullable=True, index=True)

    # When this row was loaded, in **Jakarta local time (WIB)** — the same clock
    # every other stamp in this pipeline uses. Filled by the database on insert,
    # so a row typed straight into SQL is stamped like one the loader wrote.
    imported_at = Column(DateTime, nullable=False, default=now_jakarta,
                         server_default=func.now())

    __table_args__ = (
        UniqueConstraint("ref_no", "service_code", name="uq_sales_detail_ref_service"),
    )


class Department(FinanceBase):
    """Department master — the authority for what a ``dept_code`` means.

    Zahir issues every department a stable code and a display name. The name
    changes (``System Certification Services`` became ``Integrated Management
    System``; ``Automotive (…Technical Ops)`` became ``Automotive``) while the
    code does not, which is why joins should key on ``dept_code`` and treat the
    name as a label.

    Loaded from the department listing with ``load.department_loader``.
    """

    __tablename__ = "department"

    dept_code = Column(String(50), primary_key=True)
    dept_name = Column(String(200), nullable=False)

    # `created_at` is when the department was first inserted and is never written
    # again; `updated_at` is when one of its values last actually changed. Both
    # are maintained by the *database* (column default, and a BEFORE UPDATE
    # trigger that compares old against new — see migration c4f1a07e35d9), so a
    # row edited by hand in SQL is stamped exactly like one the loader wrote, and
    # an UPDATE that rewrites the same name is not recorded as a change.
    #
    # Stamps are Jakarta local time (WIB), the clock `periods.now_jakarta`
    # returns. The Python-side default below keeps the same clock on backends
    # without the trigger (the test suite's SQLite); the migration is the
    # authoritative schema.
    created_at = Column(DateTime, nullable=False, default=now_jakarta,
                        server_default=func.now())
    updated_at = Column(DateTime, nullable=False, default=now_jakarta,
                        server_default=func.now())

    __table_args__ = (
        UniqueConstraint("dept_name", name="uq_department_name"),
    )


class OpeningBalance(FinanceBase):
    """Opening balances — the journal gl does not have.

    gl begins with the first Zahir callback (Nov-2025) and carries no
    opening-balance journal, so the cash flow statement's opening cash would
    otherwise be "movement since gl began". One row per balance sheet account,
    as at the *end* of ``as_of``: gl movements dated on or before ``as_of`` are
    taken to be inside the balance, movements after it are added to it.

    Prefilled with zero rows for every balance sheet account in coa by
    ``make cash-flow-inputs``; the amounts are entered by hand and the table is
    the record. ``coa_code`` is the dashed coa key, as gl.coa_code.
    """

    __tablename__ = "opening_balance"

    as_of = Column(Date, primary_key=True)
    coa_code = Column(String(50), primary_key=True)
    account_name = Column(String(200), nullable=True)
    debit = Column(Numeric(18, 2), nullable=False, default=0, server_default="0")
    credit = Column(Numeric(18, 2), nullable=False, default=0, server_default="0")
    note = Column(Text, nullable=True)

    # Same stamps as department: WIB, and updated_at moves only on a real change
    # (trigger in migration a6d2c8f4e1b7).
    created_at = Column(DateTime, nullable=False, default=now_jakarta,
                        server_default=func.now())
    updated_at = Column(DateTime, nullable=False, default=now_jakarta,
                        server_default=func.now())


class RevenueBackfill(FinanceBase):
    """Revenue for months gl has none of, entered by hand.

    Sales invoices reach gl from Zahir callbacks only from Sep-2026, and
    sales_detail covers Jul–Aug; Jan–Jun 2026 has collections but no revenue.
    The cash flow statement reads this table as a non-cash journal per row —
    Dr A/R (amount + vat), Cr the revenue account (amount), Cr Sales VAT (vat) —
    so net profit and the movement in receivables are complete. It is not posted
    to gl, which stays what Zahir sent.

    ``period`` is the month anchored at the 1st; ``amount`` excludes VAT and is
    negative for returns.
    """

    __tablename__ = "revenue_backfill"

    period = Column(Date, primary_key=True)
    coa_code = Column(String(50), primary_key=True)
    account_name = Column(String(200), nullable=True)
    amount = Column(Numeric(18, 2), nullable=False, default=0, server_default="0")
    vat = Column(Numeric(18, 2), nullable=False, default=0, server_default="0")
    note = Column(Text, nullable=True)

    created_at = Column(DateTime, nullable=False, default=now_jakarta,
                        server_default=func.now())
    updated_at = Column(DateTime, nullable=False, default=now_jakarta,
                        server_default=func.now())
