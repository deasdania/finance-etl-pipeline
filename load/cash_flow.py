"""Cash flow statement — direct and indirect — from ``accounting.gl``.

Reads gl and coa, builds both statements with `cash_flow.statement`, and writes
one workbook. Writes nothing to gl: the statement is derived on demand, so
re-running after a backfill always reflects the current ledger.

    python -m load.cash_flow --period SEP-2026                  # one month
    python -m load.cash_flow --from JAN-2026 --period SEP-2026  # year to date
    python -m load.cash_flow --prepare-inputs                   # zero rows to fill in

Two hand-entered tables complete what gl lacks:

``opening_balance``
    Opening cash is the cash accounts' balance in the latest *filled* as_of
    before the range, plus gl movements after that date. With none filled it
    falls back to every gl movement before the range — movement since gl began
    (Nov-2025), not the bank balance.
``revenue_backfill``
    Revenue for months gl has none of, added to the range as non-cash journals
    (`cash_flow.statement.backfill_lines`).
"""
from __future__ import annotations

import argparse
import calendar
import logging
import os
from datetime import date

import pandas as pd
from sqlalchemy import bindparam, text

from cash_flow import rules
from cash_flow.statement import CashFlow, backfill_lines, build, capex_shares, to_cents
from cost_distribution.periods import normalize_period, period_to_date

logger = logging.getLogger("cash_flow")

OUTPUT_DIR = os.path.join(os.path.dirname(__file__), "..", "cash_flow", "output")

# Defaults for --prepare-inputs: the 2025 closing balance, and the months gl has
# no revenue for.
DEFAULT_AS_OF = "2025-12-31"
DEFAULT_REVENUE_FROM, DEFAULT_REVENUE_TO = "JAN-2026", "JUN-2026"

# Earlier than any gl date: "every movement" when no opening balance applies.
_BEGINNING = date(1900, 1, 1)

# payable_payment carries the invoice each allocation settles; gl only has its
# ref_no in ref_key. Joined on the full line key so the match is 1:1.
_LINES_SQL = text(
    """
    SELECT g.id AS line_id, g.module, g.type, g.source_id, g.ref_no, g.date,
           g.contact, g.description, g.account_code, g.coa_code, g.coa_name,
           g.debit, g.credit, p.purchase_id
    FROM gl g
    LEFT JOIN (SELECT DISTINCT source_id, source_line_id, purchase_ref_no, purchase_id
               FROM payable_payment) p
      ON g.module = 'payable_payment'
     AND p.source_id = g.source_id
     AND p.source_line_id = g.source_line_id
     AND p.purchase_ref_no = g.ref_key
    WHERE g.date BETWEEN :start AND :end
    """
)

# Every period's purchases, one row per document and account — the capex share
# of an invoice is needed whenever its payment lands, however long after.
_PURCHASE_SQL = text(
    """
    SELECT source_id, coa_code, SUM(debit) AS debit, SUM(credit) AS credit
    FROM gl
    WHERE module IN ('purchase_invoice', 'purchase_return')
    GROUP BY source_id, coa_code
    """
)

_CASH_ACCOUNTS_SQL = text(
    "SELECT account_code, account_name FROM coa WHERE reporting_line = :line ORDER BY account_code"
)

# A prefilled as_of whose rows are all still zero has not been entered yet.
_OPENING_AS_OF_SQL = text(
    "SELECT MAX(as_of) FROM opening_balance WHERE as_of < :start AND (debit <> 0 OR credit <> 0)"
)

_OPENING_SQL = text(
    "SELECT coa_code, debit, credit FROM opening_balance WHERE as_of = :as_of"
)

_CASH_BALANCES_SQL = text(
    """
    SELECT coa_code,
           SUM(CASE WHEN date > :after AND date < :start THEN debit - credit ELSE 0 END) AS gl_before,
           SUM(CASE WHEN date BETWEEN :start AND :end THEN debit - credit ELSE 0 END) AS movement
    FROM gl
    WHERE coa_code IN :codes AND date <= :end
    GROUP BY coa_code
    """
).bindparams(bindparam("codes", expanding=True))

_REVENUE_SQL = text(
    """
    SELECT period, coa_code, account_name, amount, vat
    FROM revenue_backfill
    WHERE period BETWEEN :start AND :end AND (amount <> 0 OR vat <> 0)
    """
)

_PREFILL_OPENING_SQL = text(
    """
    INSERT IGNORE INTO opening_balance (as_of, coa_code, account_name)
    SELECT :as_of, account_code, account_name FROM coa
    WHERE reporting = 'Balance Sheet' AND account_code IS NOT NULL
    """
)

_PREFILL_REVENUE_SQL = text(
    """
    INSERT IGNORE INTO revenue_backfill (period, coa_code, account_name)
    SELECT :period, account_code, account_name FROM coa
    WHERE account_code LIKE '4%'
    """
)


def period_range(period: str, start_period: str | None = None) -> tuple[date, date, str]:
    """(first day, last day, label) for one month or a FROM..TO range."""
    end_p = normalize_period(period)
    start_p = normalize_period(start_period) if start_period else end_p
    start, last = period_to_date(start_p), period_to_date(end_p)
    if start > last:
        raise ValueError(f"--from {start_p} is after --period {end_p}")
    end = last.replace(day=calendar.monthrange(last.year, last.month)[1])
    label = end_p if start_p == end_p else f"{start_p}_to_{end_p}"
    return start, end, label


def months(first: str, last: str) -> list[date]:
    """1st of every month from ``first`` to ``last`` (MMM-YYYY), inclusive."""
    start, end, _ = period_range(last, first)
    return [d.date() for d in pd.date_range(start, end, freq="MS")]


def prepare_inputs(finance_engine, as_of: date, revenue_months: list[date]) -> dict:
    """Prefill zero rows to be entered by hand. Never touches a row that exists."""
    with finance_engine.begin() as conn:
        counts = {"opening_balance": conn.execute(_PREFILL_OPENING_SQL, {"as_of": as_of}).rowcount}
        counts["revenue_backfill"] = sum(
            conn.execute(_PREFILL_REVENUE_SQL, {"period": m}).rowcount for m in revenue_months)
    return counts


def read(finance_engine, start: date, end: date) -> dict:
    """Everything one statement needs from the finance database."""
    with finance_engine.connect() as conn:
        cash = pd.read_sql(_CASH_ACCOUNTS_SQL, conn, params={"line": rules.CASH_REPORTING_LINE})
        if cash.empty:
            raise SystemExit(f"coa has no account on reporting line {rules.CASH_REPORTING_LINE!r}")
        lines = pd.read_sql(_LINES_SQL, conn, params={"start": start, "end": end})
        purchases = pd.read_sql(_PURCHASE_SQL, conn)
        revenue = pd.read_sql(_REVENUE_SQL, conn, params={"start": start, "end": end})
        as_of = conn.execute(_OPENING_AS_OF_SQL, {"start": start}).scalar()
        opening = (pd.read_sql(_OPENING_SQL, conn, params={"as_of": as_of}) if as_of
                   else pd.DataFrame(columns=["coa_code", "debit", "credit"]))
        balances = pd.read_sql(_CASH_BALANCES_SQL, conn, params={
            "after": as_of or _BEGINNING, "start": start, "end": end,
            "codes": list(cash["account_code"])})

    ob = opening.assign(opening_balance=pd.to_numeric(opening["debit"]) - pd.to_numeric(opening["credit"]))
    balances = (cash.merge(ob[["coa_code", "opening_balance"]], left_on="account_code",
                           right_on="coa_code", how="left")
                    .drop(columns="coa_code")
                    .merge(balances, left_on="account_code", right_on="coa_code", how="left"))
    for col in ("opening_balance", "gl_before", "movement"):
        balances[col] = pd.to_numeric(balances[col]).fillna(0)
    balances["opening"] = balances["opening_balance"] + balances["gl_before"]
    balances["closing"] = balances["opening"] + balances["movement"]
    balances = balances[["account_code", "account_name", "opening_balance", "gl_before",
                         "opening", "movement", "closing"]]

    _warn_revenue_overlap(lines, revenue)
    return {"lines": pd.concat([lines, backfill_lines(revenue)], ignore_index=True),
            "shares": capex_shares(purchases), "cash_codes": set(cash["account_code"]),
            "balances": balances, "as_of": as_of, "opening": opening}


def _warn_revenue_overlap(lines: pd.DataFrame, revenue: pd.DataFrame) -> None:
    """A backfilled month that gl also has revenue for would be counted twice."""
    if revenue.empty:
        return
    rev = lines[lines["coa_code"].fillna("").str.startswith("4")]
    gl_rev = (to_cents(rev["credit"]) - to_cents(rev["debit"])).groupby(
        pd.to_datetime(rev["date"]).dt.to_period("M")).sum()
    for month in sorted(set(pd.to_datetime(revenue["period"]).dt.to_period("M"))):
        cents = int(gl_rev.get(month, 0))
        if abs(cents) >= 100:
            logger.warning("revenue_backfill %s: gl already has revenue %s for that month — "
                           "counted twice", month, f"{cents / 100:,.2f}")


def run(period: str, start_period: str | None, finance_engine) -> tuple[CashFlow, pd.DataFrame, str, str]:
    """(statements, cash account balances, label, where opening cash came from)."""
    start, end, label = period_range(period, start_period)
    data = read(finance_engine, start, end)
    opening = int(to_cents(data["balances"]["opening"]).sum())
    cf = build(data["lines"], data["cash_codes"], data["shares"], opening)

    as_of = data["as_of"]
    if as_of:
        debit, credit = (int(to_cents(data["opening"][c]).sum()) for c in ("debit", "credit"))
        cf.checks["opening balance journal: debit = credit"] = {
            "expected": debit, "actual": credit, "ok": debit == credit}
        source = f"opening_balance as at {as_of:%d-%m-%Y} + gl movements after it"
    else:
        source = "gl movements since gl began (no opening_balance entered)"
    return cf, data["balances"], label, source


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------
def _idr(cents) -> float | None:
    return None if cents is None or pd.isna(cents) else cents / 100


def detail(cf: CashFlow) -> pd.DataFrame:
    """Every contribution to every statement line, with the gl line behind it."""
    cols = ["line_id", "date", "module", "ref_no", "contact", "description",
            "coa_code", "coa_name", "group", "capex_payable"]
    out = cf.entries.merge(cf.prepared[cols], left_on="row", right_index=True, how="left")
    out["amount"] = out["amount"] / 100
    out = out.sort_values(["method", "section", "line", "date", "doc"], kind="stable")
    return out[["method", "section", "line", "amount", "doc"] + cols]


def _statement_frame(st: pd.DataFrame) -> pd.DataFrame:
    out = st.copy()
    out["amount"] = out["amount"].map(_idr)
    pad = {"header": "", "subheader": "  ", "line": "    ", "total": "  ", "grand": ""}
    out["label"] = [pad[s] + l for s, l in zip(out["style"], out["label"])]
    return out[["label", "amount", "style"]]


def write_workbook(cf: CashFlow, balances: pd.DataFrame, label: str, source: str, path: str) -> str:
    from openpyxl.styles import Font

    checks = pd.DataFrame([
        {"check": k, "expected": _idr(v["expected"]), "actual": _idr(v["actual"]),
         "result": "OK" if v["ok"] else "FAIL"}
        for k, v in cf.checks.items()
    ])
    os.makedirs(os.path.dirname(path), exist_ok=True)
    num = "#,##0.00;(#,##0.00);-"
    with pd.ExcelWriter(path, engine="openpyxl") as xw:
        for name, st in (("Direct", cf.direct), ("Indirect", cf.indirect)):
            frame = _statement_frame(st)
            frame[["label", "amount"]].to_excel(xw, sheet_name=name, index=False, startrow=2, header=False)
            ws = xw.sheets[name]
            ws["A1"] = f"Statement of cash flows ({name.lower()} method) — {label}"
            ws["A1"].font = Font(bold=True, size=12)
            ws["A2"] = f"IDR — opening cash: {source}"
            for i, style in enumerate(frame["style"], start=3):
                ws.cell(i, 2).number_format = num
                if style in ("header", "total", "grand"):
                    ws.cell(i, 1).font = ws.cell(i, 2).font = Font(bold=True)
                if style == "subheader":
                    ws.cell(i, 1).font = Font(italic=True)
            ws.column_dimensions["A"].width = 72
            ws.column_dimensions["B"].width = 22
        tables = (
            ("Cash accounts", balances, ("opening_balance", "gl_before", "opening", "movement", "closing")),
            ("Checks", checks, ("expected", "actual")),
            ("Detail", detail(cf), ("amount",)),
        )
        for name, frame, amounts in tables:
            frame.to_excel(xw, sheet_name=name, index=False)
            ws = xw.sheets[name]
            for j, col in enumerate(frame.columns, start=1):
                letter = ws.cell(1, j).column_letter
                ws.column_dimensions[letter].width = 18
                if col in amounts:
                    for (c,) in ws.iter_rows(min_row=2, min_col=j, max_col=j):
                        c.number_format = num
    return path


def print_statement(cf: CashFlow, label: str, source: str) -> None:
    for name, st in (("DIRECT", cf.direct), ("INDIRECT", cf.indirect)):
        print(f"\n=== Cash flow statement, {name} method — {label} (IDR) ===")
        print(f"opening cash: {source}")
        for r in st.itertuples():
            indent = {"header": "", "subheader": "  ", "line": "    ", "total": "  ", "grand": ""}[r.style]
            amount = "" if r.amount is None or pd.isna(r.amount) else f"{r.amount / 100:>22,.2f}"
            print(f"{indent + r.label:<80}{amount}")
    print("\nChecks:")
    for k, v in cf.checks.items():
        print(f"  [{'OK' if v['ok'] else 'FAIL'}] {k}: expected {v['expected'] / 100:,.2f}, "
              f"actual {v['actual'] / 100:,.2f}")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    p = argparse.ArgumentParser(description="Cash flow statement, direct and indirect (accounting.gl)")
    p.add_argument("--period", help="last month of the statement, MMM-YYYY (e.g. SEP-2026)")
    p.add_argument("--from", dest="start", help="first month, MMM-YYYY (default: same as --period)")
    p.add_argument("--out", help="workbook path (default: cash_flow/output/cash_flow_<period>.xlsx)")
    p.add_argument("--no-file", action="store_true", help="print only, write no workbook")
    p.add_argument("--prepare-inputs", action="store_true",
                   help="prefill zero rows in opening_balance and revenue_backfill, then stop")
    p.add_argument("--as-of", default=DEFAULT_AS_OF,
                   help=f"opening balance date, YYYY-MM-DD (default {DEFAULT_AS_OF})")
    p.add_argument("--revenue-from", default=DEFAULT_REVENUE_FROM,
                   help=f"first revenue_backfill month (default {DEFAULT_REVENUE_FROM})")
    p.add_argument("--revenue-to", default=DEFAULT_REVENUE_TO,
                   help=f"last revenue_backfill month (default {DEFAULT_REVENUE_TO})")
    args = p.parse_args()

    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env"))

    from load.cost_distribution_db import get_finance_engine
    engine = get_finance_engine()

    if args.prepare_inputs:
        counts = prepare_inputs(engine, date.fromisoformat(args.as_of),
                                months(args.revenue_from, args.revenue_to))
        for table, n in counts.items():
            logger.info("%s: %d new zero row(s) to fill in", table, n)
        return
    if not args.period:
        p.error("--period is required (MMM-YYYY), unless --prepare-inputs")

    cf, balances, label, source = run(args.period, args.start, engine)
    print_statement(cf, label, source)

    if not args.no_file:
        path = args.out or os.path.join(OUTPUT_DIR, f"cash_flow_{label}.xlsx")
        logger.info("written %s", os.path.normpath(write_workbook(cf, balances, label, source, path)))

    if not cf.ok:
        raise SystemExit("cash flow checks failed — see above")


if __name__ == "__main__":
    main()
