"""Editable monthly basis in MySQL for the cost distribution engine.

The reference sheets (PC, COA, LOGIC, ALLOCATION, FTE, REV) are mirrored into
period-scoped MySQL tables so the distribution basis can be maintained per month
(and later via an app) instead of editing Excel:

- ``import_basis_from_workbook`` seeds a period's basis from the workbook.
- ``read_basis_from_db`` returns DataFrames shaped exactly like the workbook
  sheets, so the pipeline consumes them unchanged (``--basis-from-db``).

Each import fully replaces that period's rows, so re-seeding is idempotent and
never mixes months.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from decimal import Decimal
from typing import Dict

import pandas as pd
from sqlalchemy import delete, func
from sqlalchemy.orm import sessionmaker

from cost_distribution.periods import now_jakarta, period_to_date
from models.cost_distribution import (
    BasisPC, BasisCOA, BasisLogic, BasisAllocation, BasisFixed, BasisFTE,
    BasisREV, BasisRL,
)

logger = logging.getLogger("cost_distribution")

# Policy tables are global (no period, change only on a policy change); the rest
# are month-scoped. Kept in sync with the mixins in models.cost_distribution.
GLOBAL_SHEETS = {"PC", "COA", "LOGIC", "RL"}

# Reference-only sheets: nothing in the pipeline reads them, so a DB seeded
# before they existed still runs --basis-from-db instead of failing closed.
OPTIONAL_SHEETS = {"RL"}

# Per table: ORM class + {orm_attr: workbook_sheet_column}. The sheet-column
# names are what the pipeline (build_lookups / basis recompute) expects, so the
# round-trip Excel -> DB -> DataFrame is lossless.
BASIS_TABLES = {
    "PC": (BasisPC, {
        "dept_code": "Dept Code", "dept": "Dept", "div": "Div", "pc": "PC",
    }),
    "COA": (BasisCOA, {
        "code": "Code", "account_name": "Account Name",
        "reporting_code": "Reporting Code", "reporting_line": "Reporting Line",
        "reporting_account": "Reporting Account",
    }),
    "RL": (BasisRL, {
        "head_code": "Head Code", "head_description": "Head Description",
        # The workbook's header carries a trailing newline; normalised on import.
        "reporting_line": "Reporting Line", "reporting_line_name": "reporting_line_name",
        "reporting_code": "reporting_code", "description": "Description",
    }),
    "LOGIC": (BasisLogic, {
        "account_code": "Account Code", "account_name": "Account Name",
        "pc": "PC", "distribution": "Distribution", "code": "Code",
    }),
    "ALLOCATION": (BasisAllocation, {
        "distribution": "Distribution", "basis": "Basis",
        "account_code": "Account Code", "account_name": "Account Name",
        "new_dept_code": "New Dept Code", "new_dept": "New Dept",
        "percentage": "Percentage",
    }),
    "FTE": (BasisFTE, {
        "fte": "FTE", "hc": "HC", "name": "Name", "employee_no": "Employee_No.",
        "dept_code": "Dept Code", "dept": "Dept", "div": "Div", "pc": "PC",
        "location": "Location", "location_detail": "Location Detail",
    }),
    "REV": (BasisREV, {
        "dept_code": "Dept Code", "div": "Div", "pc": "PC", "location": "Location",
        "amount": "Amount",
        "pct_certification_services": "Percentage Certification Services",
        "pct_ho": "Percentage HO", "pct_all": "Percentage All",
    }),
}


def _clean(value):
    return None if pd.isna(value) else value


def import_basis_from_workbook(cfg, period: str, engine, chunk_size: int = 1000,
                               refresh_global: bool = False) -> Dict[str, int]:
    """Seed the basis_* tables from the workbook. Returns row counts per sheet.

    - Month-scoped tables (ALLOCATION, FTE, REV) always replace this ``period``'s
      rows (idempotent per month).
    - Policy tables (PC, COA, LOGIC) are global: seeded only when empty, so
      re-importing another month never clobbers policy edits. Pass
      ``refresh_global=True`` to force a full refresh from the workbook.
    """
    from load.cost_distribution_db import create_all
    create_all(engine)

    period_date = period_to_date(period)  # month-scoped tables store a DATE
    xl = pd.ExcelFile(cfg.input_path, engine="openpyxl")
    Session = sessionmaker(bind=engine, future=True)
    now = now_jakarta()
    counts: Dict[str, int] = {}

    with Session() as session:
        for sheet, (model, colmap) in BASIS_TABLES.items():
            is_global = sheet in GLOBAL_SHEETS

            if is_global:
                if session.query(model).count() and not refresh_global:
                    counts[sheet] = 0  # left as-is (already seeded)
                    continue
                session.execute(delete(model))
            else:
                session.execute(delete(model).where(model.period == period_date))

            if sheet not in xl.sheet_names:
                if sheet in OPTIONAL_SHEETS:
                    counts[sheet] = 0
                    continue
                raise ValueError(f"Workbook {cfg.input_path!r} has no sheet {sheet!r}")
            df = xl.parse(sheet)
            # Some headers carry stray whitespace/newlines (RL's "Reporting Line\n").
            df.columns = [str(c).strip() for c in df.columns]
            # The workbook has no Basis column — derive it from the method so the
            # stored basis records where each percentage comes from.
            if sheet == "ALLOCATION" and "Basis" not in df.columns:
                from cost_distribution.basis import basis_column
                df["Basis"] = basis_column(cfg, df["Distribution"])
            # The workbook's COA sheet still carries a few pre-V.05 account
            # names that LOGIC/ALLOCATION have already moved on from. Canonicalise
            # so one account code never means two names across the basis tables.
            if sheet == "COA" and "Account Name" in df.columns:
                df["Account Name"] = (df["Account Name"].astype("string").str.strip()
                                      .replace(cfg.account_name_aliases))
            records = []
            for _, row in df.iterrows():
                rec = {orm: _clean(row[src]) for orm, src in colmap.items() if src in df.columns}
                if not is_global:
                    rec["period"] = period_date
                rec["created_at"] = now
                rec["updated_at"] = now
                records.append(rec)
            for i in range(0, len(records), chunk_size):
                session.bulk_insert_mappings(model, records[i:i + chunk_size])
            counts[sheet] = len(records)
        session.commit()
    # The workbook names departments and accounts but carries no codes for the
    # monthly sheets; store them now, while the names still resolve.
    filled = fill_basis_codes(cfg, engine, period)
    if filled["unresolved"]:
        logger.warning("seeded %s with names that resolve to no code: %s",
                       period, filled["unresolved"])
    return counts


def read_basis_from_db(period: str, engine, optional: set | None = None) -> Dict[str, pd.DataFrame]:
    """Return workbook-shaped DataFrames for ``period`` (PC/COA/LOGIC/ALLOCATION/FTE/REV).

    Raises if the period has no basis rows for a required sheet. ``optional``
    names extra sheets to return empty instead of raising — the allocation
    rebuild passes ALLOCATION, which is the sheet it exists to produce.
    """
    optional_sheets = OPTIONAL_SHEETS | (optional or set())
    period_date = period_to_date(period)  # month-scoped tables store a DATE
    Session = sessionmaker(bind=engine, future=True)
    out: Dict[str, pd.DataFrame] = {}

    with Session() as session:
        for sheet, (model, colmap) in BASIS_TABLES.items():
            if sheet in GLOBAL_SHEETS:
                rows = session.query(model).all()  # policy: single global version
                where = "(global)"
            else:
                rows = session.query(model).filter(model.period == period_date).all()
                where = f"period {period!r}"
            if not rows:
                if sheet in optional_sheets:
                    out[sheet] = pd.DataFrame(columns=list(colmap.values()))
                    continue
                raise ValueError(
                    f"No basis rows for sheet {sheet!r} at {where}. "
                    f"Seed it first with import_basis_from_workbook / --import-basis."
                )
            # Cast Decimal -> float so downstream pandas arithmetic (Amount *
            # Percentage, HC shares) never mixes Decimal with float.
            data = [
                {src: (float(v) if isinstance(v, Decimal) else v)
                 for orm, src in colmap.items() for v in (getattr(r, orm),)}
                for r in rows
            ]
            out[sheet] = pd.DataFrame(data, columns=list(colmap.values()))
    return out


def persist_allocation(period: str, refreshed_alloc: pd.DataFrame, engine,
                       chunk_size: int = 1000, cfg=None) -> int:
    """Replace ``basis_allocation`` for ``period`` with a refreshed ALLOCATION.

    Used to write recomputed FTE-*/Revenue-* factors back so the stored basis
    stays consistent (a full replace of that period's rows — no duplicate rows
    accumulate on repeated recomputes). Returns the row count written.

    ``recompute_allocation`` already stamps the ``Basis`` column; pass ``cfg`` to
    have it derived here for a frame that lacks it.
    """
    df = refreshed_alloc.copy()
    if "Basis" not in df.columns:
        from cost_distribution.basis import basis_column
        from cost_distribution.config import load_config
        df["Basis"] = basis_column(cfg or load_config(), df["Distribution"])
    period_date = period_to_date(period)  # basis_allocation.period is a DATE
    Session = sessionmaker(bind=engine, future=True)
    now = now_jakarta()
    with Session() as session:
        session.execute(delete(BasisAllocation).where(BasisAllocation.period == period_date))
        records = []
        for _, row in df.iterrows():
            records.append({
                "distribution": _clean(row.get("Distribution")),
                "basis": _clean(row.get("Basis")),
                "account_code": _clean(row.get("Account Code")),
                "account_name": _clean(row.get("Account Name")),
                "new_dept_code": _clean(row.get("New Dept Code")),
                "new_dept": _clean(row.get("New Dept")),
                "percentage": _clean(row.get("Percentage")),
                "period": period_date,
                "created_at": now,
                "updated_at": now,
            })
        for i in range(0, len(records), chunk_size):
            session.bulk_insert_mappings(BasisAllocation, records[i:i + chunk_size])
        session.commit()
    return len(records)


# ---------------------------------------------------------------------------
# Fixed split factors (global)
# ---------------------------------------------------------------------------
# The hand-maintained methods — Lab Distribution, Corporate Services, Surabaya
# Distribution, PE Product Distribution, Bank Administrative, Corporate Finance —
# do not change from month to month, so they live once in ``basis_fixed`` instead
# of being copied into every month's ALLOCATION. A month is built from this table
# plus its own FTE/REV, which is what lets a new month start with no previous
# month present.

# basis_fixed -> the ALLOCATION sheet columns, so the frame drops straight into
# the recompute alongside the derived rows.
FIXED_COLMAP = {
    "distribution": "Distribution",
    "account_code": "Account Code",
    "account_name": "Account Name",
    "new_dept_code": "New Dept Code",
    "new_dept": "New Dept",
    "percentage": "Percentage",
}


def read_fixed_from_db(engine) -> pd.DataFrame:
    """Return the fixed split factors shaped like the ALLOCATION sheet.

    Empty (with the right columns) when nothing is seeded yet, so a caller can
    fall back to a period's stored ALLOCATION without special-casing.
    """
    Session = sessionmaker(bind=engine, future=True)
    with Session() as session:
        rows = session.query(BasisFixed).all()

    data = [
        {src: (float(v) if isinstance(v, Decimal) else v)
         for orm, src in FIXED_COLMAP.items() for v in (getattr(r, orm),)}
        for r in rows
    ]
    df = pd.DataFrame(data, columns=list(FIXED_COLMAP.values()))
    df["Basis"] = "Fixed"
    return df


def import_fixed_from_allocation(period: str, engine, chunk_size: int = 1000) -> int:
    """Seed ``basis_fixed`` from the Fixed rows of ``period``'s ALLOCATION.

    A full replace, so re-seeding is idempotent. The source is the database
    rather than the workbook: the stored basis is the curated one, and the
    workbook has drifted from it.
    """
    period_date = period_to_date(period)
    Session = sessionmaker(bind=engine, future=True)
    now = now_jakarta()

    with Session() as session:
        rows = (session.query(BasisAllocation)
                .filter(BasisAllocation.period == period_date,
                        BasisAllocation.basis == "Fixed")
                .all())
        if not rows:
            raise ValueError(
                f"No Fixed rows in basis_allocation at period {period!r}. "
                f"Seed that period first, or point --import-fixed at a period that has them."
            )

        records = [{
            "distribution": r.distribution,
            "account_code": r.account_code,
            "account_name": r.account_name,
            "new_dept_code": r.new_dept_code,
            "new_dept": r.new_dept,
            "percentage": r.percentage,
            "created_at": now,
            "updated_at": now,
        } for r in rows]

        session.execute(delete(BasisFixed))
        for i in range(0, len(records), chunk_size):
            session.bulk_insert_mappings(BasisFixed, records[i:i + chunk_size])
        session.commit()

    return len(records)


# ---------------------------------------------------------------------------
# Codes for rows stored with only a name
# ---------------------------------------------------------------------------
# (model, code column, name column it is resolved from)
_DEPT_CODE_COLUMNS = (
    (BasisFTE, "dept_code", "dept"),
    (BasisREV, "dept_code", "div"),
    (BasisAllocation, "new_dept_code", "new_dept"),
    (BasisFixed, "new_dept_code", "new_dept"),
)


def _global_frame(session, sheet: str) -> pd.DataFrame:
    model, colmap = BASIS_TABLES[sheet]
    rows = session.query(model).all()
    return pd.DataFrame([{src: getattr(r, orm) for orm, src in colmap.items()} for r in rows],
                        columns=list(colmap.values()))


def fill_basis_codes(cfg, engine, period: str | None = None) -> Dict[str, object]:
    """Write the department / account code into basis rows that carry only a name.

    The engine joins on codes and resolves a missing one from the name on every
    read, so this changes no figure; it makes the code part of the stored row,
    so it no longer depends on the name staying resolvable. Only NULL codes are
    filled — a code already stored is never overwritten, which also makes this
    idempotent.

    ``period`` limits the month-scoped tables to that month; without it every
    month is filled, closed ones included — the code is a key beside the row,
    not a change to what the month allocated. basis_fixed (global) is always
    included. Returns per-table fill counts and the names left unresolved.
    """
    from cost_distribution.basis import account_name_to_code, dept_name_to_code, norm_key

    Session = sessionmaker(bind=engine, future=True)
    report: Dict[str, object] = {"unresolved": {}}
    with Session() as session:
        pc = _global_frame(session, "PC")
        by_dept = dept_name_to_code(cfg, pc)
        by_acct = account_name_to_code(cfg, _global_frame(session, "COA"),
                                       _global_frame(session, "LOGIC"))

        for model, code_col, name_col in _DEPT_CODE_COLUMNS:
            q = session.query(model).filter(getattr(model, code_col).is_(None))
            if period is not None and hasattr(model, "period"):
                q = q.filter(model.period == period_to_date(period))
            updates, lost = [], {}
            for r in q.all():
                name = getattr(r, name_col)
                code = by_dept.get(norm_key(name)) if name is not None else None
                if code is None:
                    lost[name] = lost.get(name, 0) + 1
                else:
                    updates.append({"id": r.id, code_col: code})
            session.bulk_update_mappings(model, updates)
            report[model.__tablename__] = len(updates)
            if lost:
                report["unresolved"][model.__tablename__] = lost

        for model in (BasisAllocation, BasisFixed):
            q = session.query(model).filter(model.distribution == cfg.lab_distribution_method,
                                            model.account_code.is_(None))
            if period is not None and hasattr(model, "period"):
                q = q.filter(model.period == period_to_date(period))
            updates, lost = [], {}
            for r in q.all():
                code = by_acct.get(norm_key(r.account_name)) if r.account_name else None
                if code is None:
                    lost[r.account_name] = lost.get(r.account_name, 0) + 1
                else:
                    updates.append({"id": r.id, "account_code": code})
            session.bulk_update_mappings(model, updates)
            report[f"{model.__tablename__}.account_code"] = len(updates)
            if lost:
                report["unresolved"][f"{model.__tablename__}.account_code"] = lost
        session.commit()
    return report


def latest_allocation_period(engine, before: str | None = None):
    """Newest period that has ALLOCATION rows (strictly before ``before``).

    Used to carry the receiving-department roster into a month that has none of
    its own: departments sitting at a 0% share exist only in that roster and
    cannot be recovered from FTE/REV. Returns None when there is nothing to
    carry — the roster then falls out of the month's own FTE/REV data.
    """
    Session = sessionmaker(bind=engine, future=True)
    with Session() as session:
        q = session.query(func.max(BasisAllocation.period))
        if before is not None:
            q = q.filter(BasisAllocation.period < period_to_date(before))
        return q.scalar()


def persist_rev(period: str, refreshed_rev: pd.DataFrame, engine,
                chunk_size: int = 1000) -> int:
    """Replace ``basis_rev`` for ``period`` with a refreshed REV frame.

    A full replace of that period's rows, like :func:`persist_allocation`, so
    repeated recomputes neither duplicate nor leave a stale division behind.
    Returns the row count written.
    """
    df = refreshed_rev.copy()
    period_date = period_to_date(period)
    Session = sessionmaker(bind=engine, future=True)
    now = now_jakarta()
    with Session() as session:
        session.execute(delete(BasisREV).where(BasisREV.period == period_date))
        records = [{
            "dept_code": _clean(row.get("Dept Code")),
            "div": _clean(row.get("Div")),
            "pc": _clean(row.get("PC")),
            "location": _clean(row.get("Location")),
            "amount": _clean(row.get("Amount")),
            "pct_certification_services": _clean(row.get("Percentage Certification Services")),
            "pct_ho": _clean(row.get("Percentage HO")),
            "pct_all": _clean(row.get("Percentage All")),
            "period": period_date,
            "created_at": now,
            "updated_at": now,
        } for _, row in df.iterrows()]
        for i in range(0, len(records), chunk_size):
            session.bulk_insert_mappings(BasisREV, records[i:i + chunk_size])
        session.commit()
    return len(records)
