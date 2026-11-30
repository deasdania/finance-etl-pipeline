"""Run the sales distribution: masters in, ``sales_distribution`` out.

Two jobs, both driven from the command line:

``--seed-basis FILE``
    Fill the three sales masters from the reference workbook — ``income_type``
    onto ``basis_coa``, the (income_type, classification, location) triple onto
    ``basis_rl``, and the counterparty list into ``basis_location``. The workbook
    is reference only: it is read here and nowhere else, and it never overwrites
    a column the cost engine owns. ``basis_pc`` in particular is left alone — the
    stored master is the record, and it deliberately differs from the sheet on
    six departments.

``--period MMM-YYYY``
    Build that month from ``accounting.sales_invoice`` and replace its rows.

The invoice grain needs one turn of the crank. ``sales_invoice`` holds one row
per revenue line *plus* a row per tax and per discount, so the revenue rows are
taken as the spine and each line's VAT summed onto it from the tax rows that
carry its id.
"""
from __future__ import annotations

import argparse
import logging

import pandas as pd
from sqlalchemy import delete, text
from sqlalchemy.orm import sessionmaker

from cost_distribution.periods import now_jakarta, period_to_date
from cost_distribution.sales_rules import final_frame, resolve, totals, unresolved
from models.cost_distribution import (
    BasisCOA, BasisLocation, BasisRL, BasisService, SalesDistribution,
    SalesDistributionRun,
)

logger = logging.getLogger("sales_distribution")

# The revenue rows are the spine; tax and discount rows hang off them and are
# identified by the suffix the sales_invoice transform gives their line id.
_TAX_SUFFIX = "_tax"
_DISC_SUFFIX = "_disc"
# sales_return suffixes its revenue rows to keep them apart from the A/R row.
_REV_SUFFIX = "_rev"


# ---------------------------------------------------------------------------
# Seed the masters from the reference workbook
# ---------------------------------------------------------------------------
def seed_basis(path: str, engine) -> dict:
    """Fill basis_coa.income_type, basis_rl's triple and basis_location."""
    xl = pd.ExcelFile(path)
    coa = xl.parse("coa")
    rl = xl.parse("basis_rl")
    loc = xl.parse("location")
    Session = sessionmaker(bind=engine, future=True)
    counts = {}

    with Session() as s:
        # -- basis_coa.income_type, matched on the dashed account code ---------
        n = 0
        for row in coa.itertuples():
            n += s.execute(
                # TRIM both sides: the masters were typed by hand and several
                # values carry a trailing space, which utf8mb4_0900_ai_ci (a
                # NO PAD collation) treats as a difference.
                text("UPDATE basis_coa SET income_type = :t WHERE TRIM(code) = :c"),
                {"t": str(row.income_type).strip(), "c": str(row.account_code).strip()},
            ).rowcount
        counts["basis_coa.income_type"] = n

        # -- basis_rl's triple, matched on the reporting line's name -----------
        # The sheet repeats itself in a second block of columns; only the first
        # four are the master, and blank rows in it are padding.
        n = 0
        for row in rl.itertuples():
            name = row.reporting_line_name
            if pd.isna(name):
                continue
            n += s.execute(
                text("""UPDATE basis_rl SET income_type = :i, classification = :c, location = :l
                         WHERE TRIM(reporting_line_name) = :n"""),
                {"i": str(row.income_type).strip(), "c": str(row.classification).strip(),
                 "l": str(row.location).strip(), "n": str(name).strip()},
            ).rowcount
        counts["basis_rl.triple"] = n

        # -- basis_location, replaced wholesale (it is a short policy list) ----
        s.execute(delete(BasisLocation))
        now = now_jakarta()
        rows = [
            {"contact_id": _clean(r.contact_id), "contact_name": _clean(r.contact_name),
             "classification": _clean(r.classification), "country": _clean(r.country),
             "created_at": now, "updated_at": now}
            for r in loc.itertuples() if not pd.isna(r.contact_name)
        ]
        s.bulk_insert_mappings(BasisLocation, rows)
        counts["basis_location"] = len(rows)

        # -- basis_service, likewise replaced wholesale -------------------------
        s.execute(delete(BasisService))
        # The sheet's "dept/div" is not a valid attribute name, so rename before
        # iterating rather than reaching for pandas' positional alias.
        svc = xl.parse("services").rename(columns={"dept/div": "dept_div"})
        to_code = _department_resolver(s)
        rows = []
        unresolved_svc = []
        for r in svc.itertuples():
            if not _is_service_code(r.product_code):
                continue
            code = to_code(_clean(r.dept_div), _clean(r.PC))
            if code is None:
                unresolved_svc.append((_clean(r.product_code), _clean(r.dept_div), _clean(r.PC)))
            rows.append({"service_code": _clean(r.product_code), "service_name": _clean(r.product_name),
                         "dept_code": code, "dept_div": _clean(r.dept_div), "pc": _clean(r.PC),
                         "created_at": now, "updated_at": now})
        for svc_code, name, pc_name in unresolved_svc:
            logger.warning("service %s names a department the PC master does not know "
                           "(%r / PC %r) — left without a code", svc_code, name, pc_name)
        s.bulk_insert_mappings(BasisService, rows)
        counts["basis_service"] = len(rows)
        s.commit()

    return counts


def _department_resolver(session):
    """Map a department *name* from the sheet onto its code in basis_pc.

    Two passes, because the catalogue is not consistent about what it puts in
    that column. Usually it is a department name. For the labs it is the service
    ("CTS Lab (Sample Analysis )"), and there the stated PC identifies the
    department instead — but only where that PC names exactly one, which the
    three lab PCs do. Anything else is left unresolved rather than guessed.
    """
    rows = session.execute(text("SELECT dept_code, dept, pc FROM basis_pc")).all()
    key = lambda v: " ".join(str(v).split()).casefold() if v else None

    by_name = {key(dept): code for code, dept, _ in rows}
    by_pc = {}
    for code, _dept, pc_name in rows:
        by_pc.setdefault(key(pc_name), []).append(code)
    unique_pc = {k: v[0] for k, v in by_pc.items() if len(v) == 1}

    def resolve_one(name, pc_name):
        return by_name.get(key(name)) or unique_pc.get(key(pc_name))

    return resolve_one



def _clean(v):
    return None if v is None or (isinstance(v, float) and pd.isna(v)) else str(v).strip()


def _is_service_code(v) -> bool:
    """True for a real catalogue code, false for the sheet's trailing notes.

    The services sheet ends with two rows of Indonesian prose about how certain
    clients are to be booked — commentary in the code column, not data.
    """
    s = _clean(v)
    return bool(s) and s.isalnum() and 6 <= len(s) <= 12


# ---------------------------------------------------------------------------
# Read the masters back
# ---------------------------------------------------------------------------
def read_masters(engine) -> dict:
    with engine.connect() as c:
        return {
            "coa": pd.read_sql(text("SELECT code, account_name, income_type FROM basis_coa"), c),
            "rl": pd.read_sql(text("""SELECT reporting_line_name, income_type, classification, location
                                        FROM basis_rl"""), c),
            "pc": pd.read_sql(text("SELECT dept_code, dept, `div`, pc FROM basis_pc"), c),
            "location": pd.read_sql(text("""SELECT contact_id, contact_name, classification, country
                                              FROM basis_location"""), c),
            "service": pd.read_sql(text("""SELECT service_code, service_name, dept_code
                                             FROM basis_service"""), c),
        }


# ---------------------------------------------------------------------------
# Read the invoice lines at service grain
# ---------------------------------------------------------------------------
def _read_one_source(conn, table: str, period: str, statuses, sign: int,
                     line_suffix: str | None) -> pd.DataFrame:
    """One row per service line of ``table``, with that line's VAT folded in.

    ``sign`` is +1 for a sale and -1 for a return: a return reverses revenue, so
    it belongs in the distribution as a negative, which is also how the reference
    workbook carries it.

    A tax row's ``source_line_id`` is its parent line's id with the tax id and
    ``_tax`` appended, so the parent is recovered by stripping that suffix. The
    sales_return transform additionally suffixes its revenue rows (``_rev``) to
    keep them apart from the A/R row, which has to be stripped the same way.
    """
    start = period_to_date(period)
    end = (start + pd.offsets.MonthBegin(1)).date()

    rows = pd.read_sql(text(f"""
        SELECT date, ref_no, contact, department, description, service_code, service_name,
               account_code, coa_name AS account_name, dept_code, status, created_at,
               debit, credit, source_id, source_line_id
          FROM {table}
         WHERE date >= :start AND date < :end
    """), conn, params={"start": start, "end": end})
    if rows.empty:
        return rows

    rows = rows[rows["status"].isin(list(statuses))].copy()
    sid = rows["source_line_id"].astype("string")
    is_tax = sid.str.endswith(_TAX_SUFFIX, na=False)
    is_disc = sid.str.endswith(_DISC_SUFFIX, na=False)

    # Revenue is what sits on a 4-prefix account: the A/R row is 1121-xx and the
    # tax row 2124-xx, so the account tells them apart on its own. Keying on
    # `service_code` instead — as this did — quietly dropped the revenue Zahir
    # states in `others[]` rather than as a line item, which is a real sale with
    # no service attached: 12,369,138.75 of it in SEP-2026 alone.
    is_revenue = rows["account_code"].astype("string").str.startswith("4", na=False)
    spine = rows[~is_tax & ~is_disc & is_revenue].copy()
    # A sale credits revenue; a return debits it back. Either way the line's own
    # value is whichever side is non-zero, signed by `sign`.
    value = (pd.to_numeric(spine["credit"], errors="coerce").fillna(0.0)
             + pd.to_numeric(spine["debit"], errors="coerce").fillna(0.0))
    spine["subtotal"] = (sign * value).round(2)

    tax = rows[is_tax].copy()
    tax["parent"] = (tax["source_line_id"].astype("string")
                     .str.replace(rf"_[^_]+{_TAX_SUFFIX}$", "", regex=True))
    tax_value = (pd.to_numeric(tax["credit"], errors="coerce").fillna(0.0)
                 + pd.to_numeric(tax["debit"], errors="coerce").fillna(0.0))
    tax["vat"] = sign * tax_value
    vat_by_line = tax.groupby(["source_id", "parent"], dropna=False)["vat"].sum()

    # The spine's own id carries the role suffix; the tax rows are keyed on the
    # bare line id, so strip it before looking the VAT up.
    parent = spine["source_line_id"].astype("string")
    if line_suffix:
        parent = parent.str.replace(rf"{line_suffix}$", "", regex=True)
    spine["vat"] = [round(float(vat_by_line.get((s, p), 0.0)), 2)
                    for s, p in zip(spine["source_id"], parent)]

    spine["created_date"] = pd.to_datetime(spine["created_at"], errors="coerce").dt.date
    spine["type"] = table
    return spine.reset_index(drop=True)


def read_invoice_lines(finance_engine, period: str, statuses=("approved",)) -> pd.DataFrame:
    """Sales and returns for ``period``, at service-line grain, in one frame.

    Returns are part of the month's sales: leaving them out would report gross
    revenue as if nothing had been credited back.
    """
    with finance_engine.connect() as c:
        sales = _read_one_source(c, "sales_invoice", period, statuses, +1, None)
        returns = _read_one_source(c, "sales_return", period, statuses, -1, _REV_SUFFIX)

    frames = [f for f in (sales, returns) if len(f)]
    if not frames:
        return pd.DataFrame()
    out = pd.concat(frames, ignore_index=True)
    logger.info("%s: %d invoice line(s) + %d return line(s)", period, len(sales), len(returns))
    return out


# ---------------------------------------------------------------------------
# Build + persist
# ---------------------------------------------------------------------------
def build(period: str, finance_engine, cost_engine) -> pd.DataFrame:
    masters = read_masters(cost_engine)
    lines = read_invoice_lines(finance_engine, period)
    if lines.empty:
        raise ValueError(f"accounting.sales_invoice has no approved lines dated in {period}.")
    resolved = resolve(lines, masters["coa"], masters["location"], masters["rl"],
                       masters["pc"], masters["service"])
    return resolved


def load_to_db(period: str, out: pd.DataFrame, engine, chunk_size: int = 1000) -> int:
    """Replace ``period``'s rows with ``out``; record the run. Returns run_id.

    Refuses a closed period. The check lives here rather than in ``main`` so a
    caller that reaches the loader directly is held to the same lock as the cost
    pipeline's writers — a period signed off for audit must not move because
    something re-ran it.
    """
    from load.cost_distribution_period import assert_period_open
    assert_period_open(engine, period, "write sales_distribution")

    Session = sessionmaker(bind=engine, future=True)
    now = now_jakarta()
    period_date = period_to_date(period)
    t = totals(out)

    with Session() as s:
        run = SalesDistributionRun(
            run_at=now, period=period_date,
            n_invoice_lines=len(out), n_output_rows=len(out),
            subtotal_total=t["subtotal"], vat_total=t["vat"], grand_total=t["total"],
            n_unresolved=0,
        )
        s.add(run)
        s.flush()

        # pandas carries a missing string as NaN, and the driver renders that as
        # the bare word `nan` in the INSERT. Nothing hit it while every row had a
        # service code; the `others[]` revenue lines have none.
        frame = final_frame(out).astype(object)
        records = frame.where(frame.notna(), None).to_dict("records")
        for r in records:
            r["run_id"] = run.id
            r["loaded_at"] = now

        s.execute(delete(SalesDistribution).where(SalesDistribution.period == period_date))
        for i in range(0, len(records), chunk_size):
            s.bulk_insert_mappings(SalesDistribution, records[i:i + chunk_size])
        s.commit()
        return run.id


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    p = argparse.ArgumentParser(description="Sales distribution (accounting.sales_invoice -> distribution.sales_distribution)")
    p.add_argument("--seed-basis", metavar="FILE",
                   help="fill the sales masters from the reference workbook")
    p.add_argument("--period", help="month to build, MMM-YYYY (e.g. SEP-2026)")
    p.add_argument("--dry-run", action="store_true", help="resolve and report, write nothing")
    args = p.parse_args()

    # The engines read their settings at call time, so .env has to be in the
    # environment before either is built.
    import os as _os

    from dotenv import load_dotenv
    load_dotenv(_os.path.join(_os.path.dirname(__file__), "..", ".env"))

    from load.cost_distribution_db import get_cost_engine, get_finance_engine
    cost_engine, finance_engine = get_cost_engine(), get_finance_engine()

    if args.seed_basis:
        counts = seed_basis(args.seed_basis, cost_engine)
        for k, v in counts.items():
            logger.info("seeded %s: %d row(s)", k, v)
        if not args.period:
            return

    if not args.period:
        p.error("--period is required (MMM-YYYY), unless only seeding")

    out = build(args.period, finance_engine, cost_engine)
    bad = unresolved(out)
    t = totals(out)
    logger.info("%s: %d line(s) | subtotal %.2f + vat %.2f = %.2f",
                args.period, len(out), t["subtotal"], t["vat"], t["total"])
    for _, r in bad.head(20).iterrows():
        logger.error("unresolved %s (%s): %s", r["ref_no"], r["column"], r["reason"])
    if len(bad):
        raise SystemExit(f"{len(bad)} line(s) the masters could not resolve; fix the basis first.")

    if args.dry_run:
        logger.info("dry-run: resolved cleanly, nothing written")
        return

    run_id = load_to_db(args.period, out, cost_engine)
    logger.info("loaded %d row(s) to distribution.sales_distribution (run_id=%s)", len(out), run_id)


if __name__ == "__main__":
    main()


def read_period(period: str, engine) -> pd.DataFrame:
    """The stored sales distribution for ``period``, for the cost engine to read.

    Returns an empty frame when the month has not been built yet, so a cost run
    for a period without one simply keeps the ledger's own attribution.
    """
    with engine.connect() as c:
        return pd.read_sql(text("""
            SELECT ref_no, account_code, subtotal, dept, dept_div, pc, dept_code,
                   reporting_line
              FROM sales_distribution WHERE period = :p
        """), c, params={"p": period_to_date(period)})
