"""
Distribution Database (`distribution`) — Models

Destination database for the Automated Cost Distribution engine (see
``cost_distribution/pipeline.py``). Parallel to the finance/source databases: a
separate schema holding the exploded allocation output and a per-run
reconciliation summary.

- ``distribution``     — the tidy allocated output (one row per GL line × dept)
- ``distribution_run`` — one row per pipeline run (the reconciliation controls)
"""

from sqlalchemy import (
    Column, Integer, BigInteger, String, Numeric, Date, DateTime, Text, func,
)
from sqlalchemy.orm import declarative_base

from cost_distribution.periods import now_jakarta

CostDistributionBase = declarative_base()


class Distribution(CostDistributionBase):
    """Allocated cost rows — mirrors the workbook's ``Distribution`` sheet.

    ``gl_line_id`` is the stable source-line identifier carried through the
    pipeline, so any allocated figure traces back to its GL journal line.
    Each pipeline run fully replaces this table (idempotent snapshot);
    ``run_id`` ties every row to its ``distribution_run`` record.
    """

    __tablename__ = "distribution"

    id = Column(Integer, primary_key=True, autoincrement=True)
    run_id = Column(Integer, nullable=True, index=True)
    period = Column(Date, nullable=True, index=True)  # month anchored at the 1st, e.g. 2026-04-01
    gl_line_id = Column(Integer, nullable=True, index=True)

    date = Column(Date, nullable=True, index=True)
    type = Column(String(50), nullable=True, index=True)
    ref_no = Column(String(100), nullable=True, index=True)
    contact = Column(String(200), nullable=True)
    description = Column(Text, nullable=True)
    note = Column(Text, nullable=True)

    code = Column(String(50), nullable=True, index=True)
    account_name = Column(String(200), nullable=True)
    account = Column(String(260), nullable=True)
    # Reporting line, its code and the "<code> <line>" label — all from COA.
    reporting_code = Column(String(50), nullable=True, index=True)
    reporting_account_name = Column(String(200), nullable=True)
    reporting_account = Column(String(260), nullable=True)

    # Both departments carry their code as well as their name: the code is the
    # reference, the name a label that renames out from under you. `dept_code`
    # comes from the GL line; `new_dept_code` is resolved from the PC master,
    # because the receiving department is chosen by ALLOCATION, which is
    # authored by name.
    dept_code = Column(String(50), nullable=True, index=True)
    dept = Column(String(200), nullable=True, index=True)
    new_dept_code = Column(String(50), nullable=True, index=True)
    new_dept = Column(String(200), nullable=True, index=True)
    dept_div = Column(String(200), nullable=True, index=True)
    pc = Column(String(200), nullable=True, index=True)

    debit = Column(Numeric(18, 2), nullable=False, default=0)
    credit = Column(Numeric(18, 2), nullable=False, default=0)
    amount = Column(Numeric(18, 2), nullable=False, default=0)
    percentage = Column(Numeric(18, 9), nullable=False, default=0)
    allocation = Column(Numeric(18, 2), nullable=False, default=0)

    method = Column(String(100), nullable=True, index=True)
    distribution_and_allocation = Column(String(300), nullable=True)

    loaded_at = Column(DateTime, nullable=True)


class DistributionRun(CostDistributionBase):
    """One row per pipeline run — the reconciliation controls (§5)."""

    __tablename__ = "distribution_run"

    id = Column(Integer, primary_key=True, autoincrement=True)
    run_at = Column(DateTime, nullable=True, index=True)
    period = Column(Date, nullable=True, index=True)  # month anchored at the 1st, e.g. 2026-04-01

    source_total = Column(Numeric(20, 2), nullable=True)
    allocated_total = Column(Numeric(20, 2), nullable=True)
    variance = Column(Numeric(20, 6), nullable=True)

    n_gl_lines = Column(Integer, nullable=True)
    n_output_rows = Column(Integer, nullable=True)
    n_direct = Column(Integer, nullable=True)
    n_distributed = Column(Integer, nullable=True)
    n_rejects = Column(Integer, nullable=True)

    recompute_basis = Column(Integer, nullable=True)  # 0/1 flag
    input_path = Column(String(500), nullable=True)


# ---------------------------------------------------------------------------
# Editable monthly basis tables
# ---------------------------------------------------------------------------
# These mirror the workbook's reference sheets so the distribution basis can be
# maintained directly in MySQL — edited via SQL or a future app — instead of
# editing Excel. Seed them with
# ``load.cost_distribution_basis.import_basis_from_workbook`` and run the
# pipeline with ``--basis-from-db --period YYYY-MM``.
#
# Two kinds of basis:
#   * Policy tables (PC, COA, LOGIC) — global, change only on a policy change,
#     so they carry no ``period`` (one current version).
#   * Monthly tables (ALLOCATION, FTE, REV) — the split factors and their
#     headcount/revenue drivers change each month, so every row carries a
#     ``period`` (a DATE anchored at the 1st of the month) and each month has
#     its own editable version.


class _RefMixin:
    """Shared columns for every basis table (no period).

    ``created_at``/``updated_at`` are maintained by the *database*, so a row
    edited by hand in SQL is stamped exactly like one written by the loaders:

    - insert  -> column default
    - update  -> a ``BEFORE UPDATE`` trigger (see the Alembic revision)

    All stamps are **Jakarta local time (WIB, UTC+7)** — the clock
    ``periods.now_jakarta`` returns, which the loaders use for every write. MySQL
    gets ``UTC_TIMESTAMP() + INTERVAL 7 HOUR`` from the migration rather than
    ``CURRENT_TIMESTAMP`` so the value is WIB regardless of the database host's
    own timezone.

    The Python-side ``default``/``onupdate`` below keep the same clock on
    backends without the trigger (the test suite's SQLite, or a bare
    ``create_all`` bootstrap); the migration is the authoritative schema.
    """
    id = Column(Integer, primary_key=True, autoincrement=True)
    created_at = Column(DateTime, nullable=False, default=now_jakarta,
                        server_default=func.now())
    updated_at = Column(DateTime, nullable=False, default=now_jakarta,
                        onupdate=now_jakarta, server_default=func.now())


class _PeriodMixin(_RefMixin):
    """Basis tables scoped to a month."""
    period = Column(Date, nullable=False, index=True)  # month anchored at the 1st, e.g. 2026-04-01


class BasisPC(CostDistributionBase, _RefMixin):
    """Cost-/profit-centre master (workbook sheet ``PC``) — policy, no period."""
    __tablename__ = "basis_pc"
    dept_code = Column(String(50), nullable=True, index=True)
    dept = Column(String(200), nullable=True, index=True)
    div = Column(String(200), nullable=True)
    pc = Column(String(200), nullable=True, index=True)


class BasisCOA(CostDistributionBase, _RefMixin):
    """Chart of accounts (workbook sheet ``COA``) — policy, no period.

    Each account resolves to a reporting line: ``reporting_code`` is the line's
    id in the ``basis_rl`` master, ``reporting_line`` its name, and
    ``reporting_account`` the "<code> <name>" label the output carries.
    """
    __tablename__ = "basis_coa"
    code = Column(String(50), nullable=True, index=True)
    account_name = Column(String(200), nullable=True)
    reporting_code = Column(String(50), nullable=True, index=True)
    reporting_line = Column(String(200), nullable=True)
    reporting_account = Column(String(260), nullable=True)
    # Sales distribution's first key: "Sales revenues" or "Other operating
    # income". Set on the revenue accounts only — a cost account has no income
    # type, and leaving it NULL is what keeps it out of the sales run.
    income_type = Column(String(100), nullable=True, index=True)


class BasisRL(CostDistributionBase, _RefMixin):
    """Reporting-line master (workbook sheet ``RL``) — policy, no period.

    The group reporting hierarchy each COA account rolls up to: a head
    (``head_code``/``head_description``) containing reporting lines. Reference
    data — the pipeline reads the resolved line off COA — kept here so the
    hierarchy is queryable alongside the rest of the basis.
    """
    __tablename__ = "basis_rl"
    head_code = Column(String(50), nullable=True, index=True)
    head_description = Column(String(200), nullable=True)
    reporting_line = Column(String(50), nullable=True, index=True)
    reporting_line_name = Column(String(200), nullable=True)
    reporting_code = Column(String(50), nullable=True, index=True)
    description = Column(String(300), nullable=True)

    # Sales distribution resolves a reporting line from these three together:
    # what was sold (income_type), to whom (classification) and where (location).
    # Only the lines sales can land on carry them; the rest stay NULL.
    income_type = Column(String(100), nullable=True, index=True)
    classification = Column(String(100), nullable=True, index=True)
    location = Column(String(100), nullable=True, index=True)


class BasisLogic(CostDistributionBase, _RefMixin):
    """Distribution rule table (workbook sheet ``LOGIC``) — policy, no period.

    Rule key is (account_code, account_name, pc-bucket) -> distribution method.
    """
    __tablename__ = "basis_logic"
    account_code = Column(String(50), nullable=True, index=True)
    account_name = Column(String(200), nullable=True, index=True)
    pc = Column(String(200), nullable=True, index=True)          # bucket
    distribution = Column(String(100), nullable=True, index=True)  # method
    code = Column(String(300), nullable=True)                    # descriptive id


class BasisAllocation(CostDistributionBase, _PeriodMixin):
    """Split-factor table (workbook sheet ``ALLOCATION``).

    Keyed on codes: ``new_dept_code`` is the receiving department and
    ``account_code`` the account a ``Lab Distribution`` row is stated for (NULL
    on every other method). ``new_dept`` / ``account_name`` are labels, restated
    from basis_pc / basis_coa on read, so a rename never breaks a join.
    """
    __tablename__ = "basis_allocation"
    distribution = Column(String(100), nullable=True, index=True)  # method
    # Where this row's percentage comes from: 'basis_fte' (headcount share),
    # 'basis_rev' (revenue share) or 'Fixed' (hand-maintained, never recomputed).
    # Derived from the method — see cost_distribution.basis.basis_of.
    basis = Column(String(20), nullable=True, index=True)
    account_code = Column(String(50), nullable=True, index=True)
    account_name = Column(String(200), nullable=True, index=True)
    new_dept_code = Column(String(50), nullable=True, index=True)
    new_dept = Column(String(200), nullable=True, index=True)
    # High precision: FTE/Revenue shares are repeating decimals that must sum to
    # exactly 1 per method, or the allocation no longer ties out to source.
    percentage = Column(Numeric(30, 20), nullable=True)


class BasisFixed(CostDistributionBase, _RefMixin):
    """Hand-maintained split factors (the ``Fixed`` basis) — policy, no period.

    ``FTE - *`` and ``Revenue - *`` percentages are recomputed from that month's
    headcount and revenue, but the rest of the methods — Lab Distribution,
    Corporate Services, Surabaya Distribution, PE Product Distribution, Bank
    Administrative, Corporate Finance — are stated by hand and carry over from
    month to month unchanged. Holding them here instead of in each month's
    ``basis_allocation`` means a new month needs no previous month to exist: the
    fixed rows come from this table and only the derived ones are computed.

    Edit a percentage here and it applies from the next rebuild onward; a month
    already rebuilt keeps what its ``basis_allocation`` holds until rebuilt again.
    """
    __tablename__ = "basis_fixed"
    distribution = Column(String(100), nullable=True, index=True)  # method
    # The account the split is stated for. ``Lab Distribution`` is the one method
    # that joins on it, naming a different account per row; every other method
    # applies to whatever the LOGIC rule routed to it and says so with the
    # "All Account" label (blank means the same thing on rows written before it).
    # Joined on account_code / new_dept_code; the names beside them are labels.
    account_code = Column(String(50), nullable=True, index=True)
    account_name = Column(String(200), nullable=True, index=True)
    new_dept_code = Column(String(50), nullable=True, index=True)
    new_dept = Column(String(200), nullable=True, index=True)
    # Same precision as basis_allocation — these values are copied into it.
    percentage = Column(Numeric(30, 20), nullable=True)


class BasisFTE(CostDistributionBase, _PeriodMixin):
    """Headcount register (workbook sheet ``FTE``) — basis for FTE-* recompute."""
    __tablename__ = "basis_fte"
    fte = Column(Numeric(18, 6), nullable=True)
    hc = Column(Numeric(18, 6), nullable=True)
    name = Column(String(200), nullable=True)
    employee_no = Column(String(50), nullable=True, index=True)
    # The headcount is shared out by dept_code; dept is the label beside it.
    dept_code = Column(String(50), nullable=True, index=True)
    dept = Column(String(200), nullable=True, index=True)
    div = Column(String(200), nullable=True)
    pc = Column(String(200), nullable=True)
    location = Column(String(200), nullable=True, index=True)
    location_detail = Column(String(200), nullable=True)


class BasisREV(CostDistributionBase, _PeriodMixin):
    """Revenue basis (workbook sheet ``REV``) — basis for Revenue-* recompute."""
    __tablename__ = "basis_rev"
    # The receiving department: revenue shares are keyed on dept_code; div is
    # its name.
    dept_code = Column(String(50), nullable=True, index=True)
    div = Column(String(200), nullable=True, index=True)
    pc = Column(String(200), nullable=True)
    location = Column(String(200), nullable=True)
    amount = Column(Numeric(20, 2), nullable=True)
    pct_certification_services = Column(Numeric(30, 20), nullable=True)
    pct_ho = Column(Numeric(30, 20), nullable=True)
    pct_all = Column(Numeric(30, 20), nullable=True)


class GLEntry(CostDistributionBase, _PeriodMixin):
    """General ledger cost lines (workbook sheet ``GL``) — the monthly fact.

    Period-scoped so a whole month can run fully from MySQL (``--gl-from-db``)
    instead of the workbook feed. Mirrors the GL sheet's columns 1:1.
    """
    __tablename__ = "gl_entry"
    date = Column(Date, nullable=True, index=True)
    type = Column(String(50), nullable=True)
    ref_no = Column(String(100), nullable=True, index=True)
    contact = Column(String(200), nullable=True)
    description = Column(Text, nullable=True)
    note = Column(Text, nullable=True)
    # Department as the source states it: the code is the stable key, the name
    # only a label. Nullable because not every feed carries one (sales_detail).
    dept_code = Column(String(50), nullable=True, index=True)
    dept = Column(String(200), nullable=True, index=True)
    project = Column(String(200), nullable=True)
    curr = Column(String(10), nullable=True)
    # High precision: source Debit/Credit carry up to ~11 decimals (FX-converted
    # lines); storing at (18,2) would shift the source total off the workbook.
    debit = Column(Numeric(28, 12), nullable=True)
    credit = Column(Numeric(28, 12), nullable=True)
    balance = Column(Numeric(28, 12), nullable=True)
    account_code = Column(String(50), nullable=True, index=True)
    account_name = Column(String(200), nullable=True, index=True)
    note2 = Column(Text, nullable=True)  # reviewer annotation column (V.05)


class PeriodClose(CostDistributionBase):
    """Period lock — a closed period is frozen against any further writes.

    Presence of a row with ``status='closed'`` means the period's GL, basis and
    distribution snapshot are locked: seeding, recompute-persist and snapshot
    loads for it are refused until it is reopened. Reads/reports are unaffected.
    """

    __tablename__ = "period_close"
    period = Column(Date, primary_key=True)  # month anchored at the 1st, e.g. 2026-04-01
    status = Column(String(10), nullable=False, default="closed")  # closed
    # Stamped in WIB by a BEFORE INSERT/UPDATE trigger whenever the row becomes
    # `closed`, so a period closed by hand from a SQL client is recorded too (see
    # migration b8d3f5027ce1). An explicit value from the statement wins, which
    # is what keeps close_period()'s own now_jakarta() stamp.
    closed_at = Column(DateTime, nullable=True)
    note = Column(String(300), nullable=True)


# ---------------------------------------------------------------------------
# Sales distribution
# ---------------------------------------------------------------------------
class BasisLocation(CostDistributionBase, _RefMixin):
    """Counterparty master (workbook sheet ``location``) — policy, no period.

    Answers the two questions the reporting line needs about a customer: is it a
    third party or another TÜV company (``classification``), and is it in Germany
    or outside it (``country``).

    It is an **exceptions** list, not a census. The ordinary Indonesian customer
    is a third party outside Germany and is not listed; only counterparties that
    read differently are. A contact absent from here therefore takes the default
    rather than failing — see ``sales_distribution.DEFAULT_CLASSIFICATION``.
    """
    __tablename__ = "basis_location"
    contact_id = Column(String(50), nullable=True, index=True)
    contact_name = Column(String(200), nullable=True, index=True)
    # The sheet's own vocabulary ("General" / "Interbranch"), translated to the
    # reporting line's ("third parties" / "intercompany") on read.
    classification = Column(String(100), nullable=True)
    country = Column(String(100), nullable=True)


class BasisService(CostDistributionBase, _RefMixin):
    """Service catalogue (workbook sheet ``services``) — policy, no period.

    Maps a service code to the department that delivers it. Needed because an
    invoice raised by a *representative office* names the office, which is a
    place rather than a profit centre: the sale belongs to whichever department
    actually performs the service, and only the service says which that is.

    For every other invoice the department code is the authority and this table
    is not consulted — it agrees with the invoice on only 80 of 881 such lines,
    so using it everywhere would move revenue to the wrong department.
    """
    __tablename__ = "basis_service"
    service_code = Column(String(50), nullable=True, index=True)
    service_name = Column(String(200), nullable=True)
    # The department is held as its *code*, resolved once when the catalogue is
    # seeded. The sheet names it in prose, and for the labs it names the service
    # rather than the department ("CTS Lab (Sample Analysis )"), so the name is
    # never read back — basis_pc keyed on this code is the one authority on what
    # a department is called.
    dept_code = Column(String(50), nullable=True, index=True)
    # What the sheet stated, kept for audit only.
    dept_div = Column(String(200), nullable=True)
    pc = Column(String(200), nullable=True)


class SalesDistribution(CostDistributionBase):
    """Sales revenue resolved to its reporting line and profit centre.

    One row per invoice **service line** — the grain ``accounting.sales_invoice``
    already has once its tax and discount rows are set aside. Nothing is split
    across departments here: a sale belongs to the department that made it, so
    this "distribution" resolves attributes rather than apportioning an amount.
    That is why there is no percentage or allocation column.

    Each run fully replaces the periods it covers, so it is safe to re-run.
    """

    __tablename__ = "sales_distribution"

    id = Column(Integer, primary_key=True, autoincrement=True)
    run_id = Column(Integer, nullable=True, index=True)
    period = Column(Date, nullable=True, index=True)  # month anchored at the 1st

    # Which feed the row came from — "sales_invoice" or "sales_return". A return
    # carries negative figures, so the sign already says it; the column says it
    # without arithmetic.
    type = Column(String(50), nullable=True, index=True)

    # --- straight from the invoice line ---
    date = Column(Date, nullable=True, index=True)
    ref_no = Column(String(100), nullable=True, index=True)
    contact = Column(String(200), nullable=True, index=True)
    department = Column(String(200), nullable=True)   # as the invoice stated it
    description = Column(Text, nullable=True)
    service_code = Column(String(50), nullable=True, index=True)
    service_name = Column(String(200), nullable=True)
    account_code = Column(String(50), nullable=True, index=True)
    account_name = Column(String(200), nullable=True)
    dept_code = Column(String(50), nullable=True, index=True)
    status = Column(String(50), nullable=True, index=True)
    created_date = Column(Date, nullable=True)

    # --- money: the line's own revenue, its VAT, and the two together ---
    subtotal = Column(Numeric(18, 2), nullable=False, default=0)
    vat = Column(Numeric(18, 2), nullable=False, default=0)
    total = Column(Numeric(18, 2), nullable=False, default=0)

    # --- resolved by the rules ---
    income_type = Column(String(100), nullable=True, index=True)
    classification = Column(String(100), nullable=True, index=True)
    location = Column(String(100), nullable=True, index=True)
    reporting_line = Column(String(200), nullable=True, index=True)
    dept = Column(String(200), nullable=True, index=True)
    dept_div = Column(String(200), nullable=True)
    pc = Column(String(200), nullable=True, index=True)

    # Traceability back to the invoice line this row was built from.
    source_id = Column(String(100), nullable=True, index=True)
    source_line_id = Column(String(100), nullable=True, index=True)

    loaded_at = Column(DateTime, nullable=True)


class SalesDistributionRun(CostDistributionBase):
    """One row per sales distribution run — the reconciliation controls."""

    __tablename__ = "sales_distribution_run"

    id = Column(Integer, primary_key=True, autoincrement=True)
    run_at = Column(DateTime, nullable=True, index=True)
    period = Column(Date, nullable=True, index=True)

    n_invoice_lines = Column(Integer, nullable=True)
    n_output_rows = Column(Integer, nullable=True)
    subtotal_total = Column(Numeric(20, 2), nullable=True)
    vat_total = Column(Numeric(20, 2), nullable=True)
    grand_total = Column(Numeric(20, 2), nullable=True)
    # Lines the masters could not resolve; the run fails closed when non-zero.
    n_unresolved = Column(Integer, nullable=True)
