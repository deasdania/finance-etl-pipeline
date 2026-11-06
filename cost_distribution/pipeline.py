"""Automated Cost Distribution — pandas ETL engine.

Reproduces the workbook's ``Distribution`` sheet: every General Ledger cost line
is either charged directly to its originating department or exploded across
receiving departments, driven by the ``LOGIC`` rule table and the ``ALLOCATION``
basis table. The pipeline is parameterised (see ``config.py``), idempotent, and
self-reconciling — total allocated cost ties out to total source cost to the
cent, or the run fails closed.

Pipeline (ordered): extract → build_lookups → resolve_rule → distribute →
enrich → validate → load. Run ``python -m cost_distribution.pipeline --dry-run``
to validate without writing.

Grain: input = one GL journal line; output = one (GL line × receiving dept) row.
A stable ``gl_line_id`` is carried from source to every child row so any
allocated figure traces back to its journal line.
"""
from __future__ import annotations

import argparse
import logging
from dataclasses import dataclass, replace
from typing import Dict

import numpy as np
import pandas as pd

from cost_distribution.basis import attach_codes, dept_name_to_code
from cost_distribution.config import (
    Config, OUTPUT_COLUMNS, OUTPUT_HEADERS, load_config,
)
from cost_distribution.periods import (
    date_to_period, date_to_period_series, normalize_period,
    period_to_date,
)

logger = logging.getLogger("cost_distribution")

# Internal-only helper columns, stripped before writing the final frame.
_BUCKET = "_bucket"
_METHOD = "_method"
_GL_ID = "gl_line_id"
# Marks rows booked on a credit-balance (revenue) account, so the overhead sweep
# can leave them alone: it redistributes cost, not what a department earned.
_CREDIT_SIDE = "_credit_side"


# ---------------------------------------------------------------------------
# Small utilities
# ---------------------------------------------------------------------------
def _strip(series: pd.Series) -> pd.Series:
    """Trim whitespace on a string key without disturbing non-string dtypes."""
    return series.astype("string").str.strip()


def _norm(series: pd.Series) -> pd.Series:
    """Normalised join key: trimmed + collapsed internal whitespace, casefolded.

    Used only for *matching* (Dept, Account Name); the original display value is
    preserved in the output columns.
    """
    s = series.astype("string").str.strip()
    s = s.str.replace(r"\s+", " ", regex=True)
    return s.str.casefold()


# ---------------------------------------------------------------------------
# Lookups
# ---------------------------------------------------------------------------
@dataclass
class Lookups:
    # Every department lookup is keyed on Dept Code. The one name-keyed map,
    # dept_to_code, only gives a code to a GL line that arrives without one.
    dept_to_code: Dict[str, str]            # norm(Dept) / alias -> Dept Code
    code_to_bucket: Dict[str, str]          # Dept Code -> PC bucket
    code_to_div: Dict[str, str]             # Dept Code -> Div
    code_to_pc: Dict[str, str]              # Dept Code -> PC
    code_to_dept: Dict[str, str]            # Dept Code -> Dept (current name)
    code_to_reporting: Dict[str, str]       # Account Code -> Reporting Line
    code_to_reporting_code: Dict[str, str]  # Account Code -> Reporting Code
    code_to_reporting_acct: Dict[str, str]  # Account Code -> Reporting Account
    rule: pd.DataFrame                      # LOGIC keyed (Account Code, bucket)
    alloc_lab: pd.DataFrame                 # ALLOCATION rows for Lab Distribution
    alloc_other: pd.DataFrame               # ALLOCATION rows for all other methods
    pc_codes: set                           # Dept Code present in PC
    coa_codes: set                          # Account Code present in COA
    sweep_codes: set                        # Dept Code in the overhead sweep bucket


# ---------------------------------------------------------------------------
# 1. Extract
# ---------------------------------------------------------------------------
def extract(cfg: Config) -> Dict[str, pd.DataFrame]:
    """Read every required sheet; keep ref/code columns as text."""
    xl = pd.ExcelFile(cfg.input_path, engine="openpyxl")
    dtypes = cfg.str_columns

    def read(sheet: str) -> pd.DataFrame:
        use = {c: t for c, t in dtypes.items()}
        return xl.parse(sheet, dtype=use)

    sheets = {
        "GL": read(cfg.sheet_gl),
        "COA": read(cfg.sheet_coa),
        "PC": read(cfg.sheet_pc),
        "LOGIC": read(cfg.sheet_logic),
        "ALLOCATION": read(cfg.sheet_allocation),
        "FTE": read(cfg.sheet_fte),
        "REV": read(cfg.sheet_rev),
    }
    # RL (the reporting-line master) is a V.05 addition and is reference-only —
    # COA already carries the resolved code/line per account. Absent in older
    # workbooks, so its absence is tolerated.
    if cfg.sheet_rl in xl.sheet_names:
        sheets["RL"] = read(cfg.sheet_rl)
    logger.info("extracted: " + ", ".join(f"{k}={len(v)}" for k, v in sheets.items()))
    return sheets


def filter_gl_to_period(gl: pd.DataFrame, period: str) -> pd.DataFrame:
    """Keep only GL lines whose Date falls in ``period`` (MMM-YYYY, e.g. APR-2026).

    This ties the monthly basis to the GL of the same month: a period's
    ALLOCATION/FTE/REV factors are applied only to that period's cost lines.
    Raises if no line matches; warns on lines dropped from other periods or with
    an unparseable date.
    """
    dates = pd.to_datetime(gl["Date"], errors="coerce")
    gl_period = date_to_period_series(gl["Date"])
    mask = gl_period == period

    n_total = len(gl)
    n_match = int(mask.sum())
    n_bad = int(dates.isna().sum())
    if n_match == 0:
        raise ValueError(
            f"No GL lines fall in period {period} (of {n_total} lines). "
            f"Check --period against the workbook's GL dates."
        )
    if n_match < n_total:
        logger.warning(
            "GL filtered to period %s: kept %d of %d lines (dropped %d other-period, %d undated)",
            period, n_match, n_total, n_total - n_match - n_bad, n_bad,
        )
    else:
        logger.info("GL all in period %s (%d lines)", period, n_match)
    return gl[mask].reset_index(drop=True)


# ---------------------------------------------------------------------------
# 2. Build lookups
# ---------------------------------------------------------------------------
def build_lookups(cfg: Config, sheets: Dict[str, pd.DataFrame]) -> Lookups:
    pc = sheets["PC"].copy()
    coa = sheets["COA"].copy()
    logic = sheets["LOGIC"].copy()
    # ALLOCATION keyed on New Dept Code (and Account Code for Lab Distribution),
    # resolved from the names for rows stored without them.
    alloc = attach_codes(cfg, "ALLOCATION", sheets["ALLOCATION"], sheets)

    # Departments are keyed on their *code*. The code is what survives a rename —
    # seven departments were renamed on 2026-10-01 alone, and "System
    # Certification Services" is today D01's name but was D010's — so a name
    # tells you what to print, never where the money goes.
    dept_to_code = dept_name_to_code(cfg, pc)
    code_key = _strip(pc["Dept Code"])
    code_to_bucket = dict(zip(code_key, _strip(pc["PC"])))
    code_to_div = dict(zip(code_key, _strip(pc["Div"])))
    code_to_pc = dict(zip(code_key, _strip(pc["PC"])))
    code_to_dept = dict(zip(code_key, _strip(pc["Dept"])))

    coa_code = _strip(coa["Code"])
    code_to_reporting = dict(zip(coa_code, _strip(coa["Reporting Line"])))
    # V.05 COA also carries the reporting *code* and the concatenated
    # "<code> <line>" label. Older workbooks have neither: fall back to an empty
    # code and derive the label from the reporting line alone.
    if "Reporting Code" in coa.columns:
        rep_code = _strip(coa["Reporting Code"])
    else:
        rep_code = pd.Series(pd.NA, index=coa.index, dtype="string")
    if "Reporting Account" in coa.columns:
        rep_acct = _strip(coa["Reporting Account"])
    else:
        rep_acct = (rep_code.fillna("") + " " + _strip(coa["Reporting Line"]).fillna("")).str.strip()
    code_to_reporting_code = dict(zip(coa_code, rep_code))
    code_to_reporting_acct = dict(zip(coa_code, rep_acct))

    # LOGIC rule key: (Account Code, bucket). The account name used to be part of
    # the key, which made a renamed account silently stop matching its rule and
    # fall through to a direct charge. The code alone identifies the account; a
    # rule stated twice under two spellings of one name is the same rule.
    logic["_code_key"] = _strip(logic["Account Code"])
    logic["_bucket_key"] = _norm(logic["PC"])
    logic["Distribution"] = _strip(logic["Distribution"])
    logic = logic.drop_duplicates(subset=["_code_key", "_bucket_key", "Distribution"])
    # Where one (code, bucket) still names two methods, the row that calls the
    # account by its COA name is the rule; the other states a name the code does
    # not carry. The V.05 workbook lists "…Leasing Car Vehicle" under 7201 (COA:
    # "…Leasing Off. Building"), a row that under the old name-keyed join never
    # matched a ledger line — dropping it keeps that behaviour.
    clash = logic.duplicated(subset=["_code_key", "_bucket_key"], keep=False)
    if clash.any():
        coa_name = dict(zip(_strip(coa["Code"]), _norm(coa["Account Name"])))
        misnamed = clash & (_norm(logic["Account Name"]) != logic["_code_key"].map(coa_name))
        if misnamed.any():
            logger.warning("LOGIC: %d rule(s) ignored — they name an account their code "
                           "does not carry: %s", int(misnamed.sum()),
                           logic.loc[misnamed, ["Account Code", "Account Name", "PC"]]
                           .values.tolist()[:5])
            logic = logic[~misnamed]
    dupes = logic.duplicated(subset=["_code_key", "_bucket_key"], keep=False)
    if dupes.any():
        sample = logic.loc[dupes, ["Account Code", "Account Name", "PC", "Distribution"]].head(10)
        raise ValueError(
            f"Ambiguous LOGIC rules — one (Account Code, PC bucket) routed to more "
            f"than one method, {int(dupes.sum())} rows:\n{sample}"
        )
    rule = logic[["_code_key", "_bucket_key", "Distribution"]].rename(
        columns={"Distribution": _METHOD}
    )

    # ALLOCATION split into the account-conditional branch and the rest. ("All
    # Account" on a Lab row is refused by attach_codes.)
    alloc["Distribution"] = _strip(alloc["Distribution"])
    alloc["Percentage"] = pd.to_numeric(alloc["Percentage"], errors="raise")
    is_lab = alloc["Distribution"] == cfg.lab_distribution_method

    alloc_lab = alloc[is_lab].copy()
    alloc_other = alloc[~is_lab].copy()

    return Lookups(
        dept_to_code=dept_to_code,
        code_to_bucket=code_to_bucket,
        code_to_div=code_to_div,
        code_to_pc=code_to_pc,
        code_to_dept=code_to_dept,
        code_to_reporting=code_to_reporting,
        code_to_reporting_code=code_to_reporting_code,
        code_to_reporting_acct=code_to_reporting_acct,
        rule=rule,
        alloc_lab=alloc_lab,
        alloc_other=alloc_other,
        pc_codes=set(code_key.dropna()),
        coa_codes=set(coa_code.dropna()),
        sweep_codes=set(code_key[_norm(pc["PC"]) == _norm(
            pd.Series([cfg.overhead_sweep_pc])).iloc[0]].dropna()),
    )


# ---------------------------------------------------------------------------
# 3. Resolve rule (Steps A + B)
# ---------------------------------------------------------------------------
def is_credit_balance(cfg: Config, account_code: pd.Series) -> pd.Series:
    """True for accounts that naturally carry a credit balance (revenue)."""
    if not cfg.credit_balance_prefixes:
        return pd.Series(False, index=account_code.index)
    return account_code.astype("string").str.startswith(
        tuple(cfg.credit_balance_prefixes), na=False)


def resolve_rule(cfg: Config, gl: pd.DataFrame, lk: Lookups) -> pd.DataFrame:
    df = gl.copy().reset_index(drop=True)
    df[_GL_ID] = np.arange(len(df))

    # Normalise / coerce measures.
    df["Debit"] = pd.to_numeric(df["Debit"], errors="raise").fillna(0.0)
    df["Credit"] = pd.to_numeric(df["Credit"], errors="raise").fillna(0.0)
    df["Date"] = pd.to_datetime(df["Date"], errors="coerce").dt.date

    df["Dept"] = _strip(df["Dept"])
    df["Account Code"] = _strip(df["Account Code"])
    # Cost is Debit − Credit; revenue is the mirror, so both read positive.
    df[_CREDIT_SIDE] = is_credit_balance(cfg, df["Account Code"])
    df["Amount"] = np.where(df[_CREDIT_SIDE],
                            df["Credit"] - df["Debit"],
                            df["Debit"] - df["Credit"])
    df["Account Name"] = df["Account Name"].astype("string")

    # Step A — bucket + reporting line/code (all three from COA, keyed on the
    # account code, per the INFO sheet's column sources).
    #
    # The bucket is read off the department *code*. A line that arrives without
    # one, or with a code the PC master does not know, gets it from its name —
    # feeds without a code (sales_detail) depend on that, so it is load-bearing,
    # not defensive. From here on the code is the only department key.
    if "Dept Code" not in df.columns:
        df["Dept Code"] = pd.NA
    df["Dept Code"] = _strip(df["Dept Code"]).replace("", pd.NA)
    by_name = _norm(df["Dept"]).map(lk.dept_to_code)
    fallback = ~df["Dept Code"].isin(lk.pc_codes) & by_name.notna()
    if fallback.any():
        logger.info("department code taken from the name on %d line(s) that carried "
                    "none the PC master knows", int(fallback.sum()))
        df.loc[fallback, "Dept Code"] = by_name[fallback]
    df[_BUCKET] = df["Dept Code"].map(lk.code_to_bucket)
    df["Reporting Account Name"] = df["Account Code"].map(lk.code_to_reporting)
    df["Reporting Code"] = df["Account Code"].map(lk.code_to_reporting_code)
    df["Reporting Account"] = df["Account Code"].map(lk.code_to_reporting_acct)

    # Step B — resolve method on (Account Code, bucket).
    df["_code_key"] = df["Account Code"]
    df["_bucket_key"] = _norm(df[_BUCKET])
    df = df.merge(lk.rule, on=["_code_key", "_bucket_key"], how="left")

    return df


# ---------------------------------------------------------------------------
# 4. Distribute (Step C) + capture rejects
# ---------------------------------------------------------------------------
def distribute(cfg: Config, resolved: pd.DataFrame, lk: Lookups):
    """Return (allocated_children, rejects). One child row per receiving dept."""
    is_direct = resolved[_METHOD].isna()
    direct = resolved[is_direct].copy()
    to_dist = resolved[~is_direct].copy()

    # -- Direct charges: one row, New Dept = Dept, Percentage = 1 -----------
    direct["New Dept Code"] = direct["Dept Code"]
    direct["New Dept"] = direct["Dept"]
    direct["Percentage"] = 1.0
    direct["Allocation"] = direct["Amount"]

    # -- Distributed -------------------------------------------------------
    is_lab = to_dist[_METHOD] == cfg.lab_distribution_method
    lab_src = to_dist[is_lab].copy()
    other_src = to_dist[~is_lab].copy()

    # Non-lab: join on method only.
    other_alloc = lk.alloc_other[["Distribution", "New Dept Code", "New Dept", "Percentage"]]
    other_j = other_src.merge(
        other_alloc, left_on=_METHOD, right_on="Distribution", how="left"
    )

    # Lab: join on method AND account code.
    lab_alloc = lk.alloc_lab[["Distribution", "Account Code", "New Dept Code", "New Dept",
                              "Percentage"]].rename(columns={"Account Code": "_alloc_acct"})
    lab_j = lab_src.merge(
        lab_alloc,
        left_on=[_METHOD, "Account Code"],
        right_on=["Distribution", "_alloc_acct"],
        how="left",
    ).drop(columns="_alloc_acct")

    distributed = pd.concat([other_j, lab_j], ignore_index=True)

    # A resolved method with no ALLOCATION match => reject (do not drop).
    unmatched = distributed["New Dept Code"].isna()
    rejects = distributed[unmatched].copy()
    distributed = distributed[~unmatched].copy()
    distributed["Allocation"] = distributed["Amount"] * distributed["Percentage"]

    children = pd.concat([direct, distributed], ignore_index=True)
    return children, rejects


# ---------------------------------------------------------------------------
# 5. Enrich (Step D) + derived columns
# ---------------------------------------------------------------------------
def enrich(children: pd.DataFrame, lk: Lookups) -> pd.DataFrame:
    df = children.copy()

    # Div/PC are read off the receiving department's *code*: a direct charge
    # carries its line's code, a distributed row the one ALLOCATION gives it.
    #
    # Going by name here is what put cost in the wrong profit centre: Zahir's
    # callbacks still emit D010 under its former name — which happens to be the
    # current name of a different department, D01. The name lookup then landed
    # those lines in D01's profit centre.
    code_key = _strip(df["New Dept Code"])
    df["Div"] = code_key.map(lk.code_to_div)
    df["PC"] = code_key.map(lk.code_to_pc)
    # Show the department the code actually names, so the row is self-consistent.
    canonical = code_key.map(lk.code_to_dept)
    renamed = int((canonical.notna() & (canonical != _strip(df["New Dept"]))).sum())
    if renamed:
        logger.info("receiving department renamed to match its code on %d row(s)", renamed)
    df["New Dept"] = canonical.fillna(_strip(df["New Dept"]))

    # Derived strings.
    df["Code"] = df["Account Code"]
    df["Account"] = (
        df["Code"].astype("string").fillna("") + " " + df["Account Name"].fillna("")
    ).str.strip()
    if "Note" not in df.columns:
        df["Note"] = pd.NA
    # The ALLOCATION method that produced the row, exactly as basis_allocation
    # spells it — nothing appended. The receiving department is already its own
    # column (`New Dept`), so naming it here only restated it. Blank for direct
    # charges, which have no method.
    df["Distribution And Allocation"] = df[_METHOD].astype("string")

    # Period derived per-row from the GL date (MMM-YYYY), same rule as the GL
    # filter — so the distribution snapshot is self-describing by month.
    df["period"] = date_to_period_series(df["Date"])

    # Deterministic ordering: source line, then receiving dept.
    df = df.sort_values([_GL_ID, "New Dept Code"], kind="stable").reset_index(drop=True)
    return df


# ---------------------------------------------------------------------------
# 6. Overhead sweep (Step E — new in V.05)
# ---------------------------------------------------------------------------
def overhead_weights(cfg: Config, lk: Lookups) -> pd.Series:
    """Receiving Dept Code -> share of the overhead pool (index keeps roster order).

    The roster is ``overhead_basis_method``'s ALLOCATION rows minus the swept
    (administrative) depts, renormalised over what is left and rounded to the
    workbook's stated precision. Rounding can leave the shares off 1.0 by a few
    ulps of the last decimal; the residual is pushed onto the largest receiver so
    the sweep stays exactly zero-sum.
    """
    basis = lk.alloc_other[lk.alloc_other["Distribution"] == cfg.overhead_basis_method]
    if basis.empty:
        raise ValueError(
            f"Overhead sweep needs ALLOCATION method {cfg.overhead_basis_method!r}, "
            f"which has no rows. Disable it with --no-overhead or fix the basis."
        )
    keep = basis[~basis["New Dept Code"].isin(lk.sweep_codes)]
    share = keep.groupby("New Dept Code", sort=False)["Percentage"].sum()
    total = float(share.sum())
    if total <= 0:
        raise ValueError(
            f"Overhead basis {cfg.overhead_basis_method!r} has no weight left after "
            f"excluding the {cfg.overhead_sweep_pc!r} depts."
        )
    weights = (share / total).round(cfg.overhead_pct_decimals)
    residual = 1.0 - float(weights.sum())
    # Ignore pure float noise; correct only a real rounding gap.
    if abs(residual) > 1e-12:
        top = weights.idxmax()
        weights.loc[top] += residual
        logger.warning("overhead weights sum to %.10f after rounding to %d dp; "
                       "residual %+.10f placed on %s",
                       1.0 - residual, cfg.overhead_pct_decimals, residual, top)
    return weights


def sweep_overhead(cfg: Config, out: pd.DataFrame, lk: Lookups) -> pd.DataFrame:
    """Return the overhead reallocation rows appended after the normal distribution.

    Per period in ``out``: every department in the ``overhead_sweep_pc`` bucket
    has its whole allocated cost reversed (one row at 100%), and the resulting
    pool is charged to the revenue-generating depts by ``overhead_weights``. The
    block sums to zero, so the grand total is untouched.
    """
    if not cfg.overhead_enabled or out.empty:
        return out.iloc[0:0].copy()

    weights = overhead_weights(cfg, lk)
    blocks = []

    for period, grp in out.groupby("period", dropna=True, sort=True):
        # Revenue earned by an administrative department settles against its own
        # cost first; only the net is pushed out to the other centres. Both sides
        # are stored positive, so revenue enters the pool with its sign flipped.
        net = np.where(is_credit_balance(cfg, grp["Code"]),
                       -grp["Allocation"], grp["Allocation"])
        swept = grp.assign(_net=net)[grp["New Dept Code"].isin(lk.sweep_codes)]
        pool_by_dept = swept.groupby("New Dept Code", sort=False)["_net"].sum()
        pool_by_dept = pool_by_dept[pool_by_dept != 0]
        pool = float(pool_by_dept.sum())
        if not len(pool_by_dept):
            logger.info("overhead sweep %s: no %s cost to sweep", period, cfg.overhead_sweep_pc)
            continue

        # The block has no basis_allocation row of its own to be named after: its
        # weights are `overhead_basis_method`'s roster with every swept PC removed
        # and the rest renormalised, which is a different split from the one that
        # method stores. `overhead_label` says what the block actually is. The
        # month is already `period` and `Date`, and the department its own column,
        # so the label carries neither.
        label = cfg.overhead_label
        stamp = period_to_date(period)
        description = f"{cfg.overhead_account_name} {stamp:%m%y}"

        # Reversal: one row per swept dept, at 100% of its accumulated cost.
        rows = [{"New Dept Code": code, "Amount": -amount, "Percentage": 1.0,
                 "Allocation": -amount}
                for code, amount in pool_by_dept.items()]
        # Charge-out: the pool spread over the receiving depts.
        rows += [{"New Dept Code": code, "Amount": pool, "Percentage": float(weight),
                  "Allocation": pool * float(weight)}
                 for code, weight in weights.items()]

        block = pd.DataFrame(rows)
        block["Date"] = stamp
        block["period"] = period
        block["Dept Code"] = block["New Dept Code"]  # booked on the dept itself
        block["Description"] = description
        block["Code"] = cfg.overhead_account_code
        block["Account Name"] = cfg.overhead_account_name
        block["Distribution And Allocation"] = label
        block[_METHOD] = label
        blocks.append(block)

    if not blocks:
        return out.iloc[0:0].copy()

    df = pd.concat(blocks, ignore_index=True)
    df["Account"] = (df["Code"] + " " + df["Account Name"]).str.strip()
    df["Reporting Account Name"] = df["Code"].map(lk.code_to_reporting)
    df["Reporting Code"] = df["Code"].map(lk.code_to_reporting_code)
    df["Reporting Account"] = df["Code"].map(lk.code_to_reporting_acct)
    # These rows are generated by the distribution, not read off a GL line; they
    # carry the code of the department they reverse or charge, and its name,
    # Div and PC come from the master like everywhere else.
    code = _strip(df["New Dept Code"])
    df["New Dept"] = code.map(lk.code_to_dept)
    df["Dept"] = df["New Dept"]
    df["Div"] = code.map(lk.code_to_div)
    df["PC"] = code.map(lk.code_to_pc)
    unresolved = int(df["New Dept"].isna().sum())
    if unresolved:
        logger.warning("overhead sweep: %d row(s) whose department code is not in "
                       "the PC master", unresolved)
    # Debit/Credit restate the signed Amount the way the GL feed does.
    df["Debit"] = df["Amount"].clip(lower=0.0)
    df["Credit"] = (-df["Amount"]).clip(lower=0.0)
    # No source journal line: these rows are derived, not traced to a GL line.
    df[_GL_ID] = pd.NA

    logger.info("overhead sweep: %d rows over %d period(s), net %.6f",
                len(df), len(blocks), float(df["Allocation"].sum()))
    return df


# ---------------------------------------------------------------------------
# 7. Validate (§5 hard gates)
# ---------------------------------------------------------------------------
@dataclass
class Recon:
    source_total: float
    allocated_total: float
    variance: float
    n_gl_lines: int
    n_output_rows: int
    n_direct: int
    n_distributed: int
    n_rejects: int
    n_overhead: int
    overhead_pool: float
    ok: bool


def validate(cfg: Config, resolved: pd.DataFrame, out: pd.DataFrame,
             rejects: pd.DataFrame, lk: Lookups,
             overhead: pd.DataFrame = None) -> Recon:
    tol = cfg.tolerance
    breaches = []
    if overhead is None:
        overhead = out.iloc[0:0]

    source_total = float(resolved["Amount"].sum())
    overhead_net = float(overhead["Allocation"].sum()) if len(overhead) else 0.0
    allocated_total = float(out["Allocation"].sum()) + overhead_net
    variance = allocated_total - source_total

    # 1. Grand-total tie-out. Float64 summation noise grows with the size of the
    # total, so the gate is absolute-or-relative — still far tighter than a cent.
    total_tol = max(tol, abs(source_total) * cfg.rel_tolerance)
    if abs(variance) > total_tol:
        breaches.append(f"grand-total variance {variance:.6f} > tol {total_tol:.9f}")

    # 1b. The overhead sweep only moves cost between departments — it must never
    # change the total, or it is silently creating/destroying cost.
    if len(overhead) and abs(overhead_net) > total_tol:
        breaches.append(f"overhead sweep is not zero-sum: net {overhead_net:.6f}")

    # 2. Per-line conservation.
    per_line = out.groupby(_GL_ID)["Allocation"].sum()
    src_line = resolved.set_index(_GL_ID)["Amount"]
    diff = (per_line - src_line).abs()
    bad_lines = diff[diff > tol]
    if len(bad_lines):
        breaches.append(f"{len(bad_lines)} GL line(s) fail Σchild==Amount")

    # 3. Percentage integrity (warn only).
    for method, grp in pd.concat([lk.alloc_other, lk.alloc_lab]).groupby(
            ["Distribution", "Account Code"], dropna=False):
        s = grp["Percentage"].sum()
        if abs(s - 1.0) > 1e-6:
            logger.warning("percentage set != 1 for %s: sum=%.6f", method, s)

    # 4. No orphan rules.
    if len(rejects):
        breaches.append(f"{len(rejects)} rejected row(s) (method with no ALLOCATION match)")

    # 5. Referential integrity (warn — list misses).
    miss_dept = set(_strip(out["New Dept Code"]).dropna()) - lk.pc_codes
    miss_dept |= set(_strip(resolved["Dept Code"]).dropna()) - lk.pc_codes
    if miss_dept:
        logger.warning("Dept code not in PC master: %s", sorted(miss_dept)[:10])
    no_code = int(resolved["Dept Code"].isna().sum())
    if no_code:
        logger.warning("%d GL line(s) with no department code and a name the PC "
                       "master does not know: %s", no_code,
                       sorted(set(resolved.loc[resolved["Dept Code"].isna(), "Dept"]
                                  .dropna().astype(str)))[:10])
    miss_code = set(resolved["Account Code"].dropna()) - lk.coa_codes
    if miss_code:
        logger.warning("Account Code not in COA: %s", sorted(miss_code)[:10])

    # 6. Row-count sanity.
    n_direct_rows = int(out[_METHOD].isna().sum())
    n_distributed = int(out[_METHOD].notna().sum())
    expected_direct = int(resolved[_METHOD].isna().sum())
    if n_direct_rows != expected_direct:
        breaches.append(
            f"direct row count {n_direct_rows} != GL lines without a rule {expected_direct}"
        )

    # 7. Sign check.
    neg_src = float(resolved.loc[resolved["Amount"] < 0, "Amount"].sum())
    neg_alloc = float(out.loc[out["Allocation"] < 0, "Allocation"].sum())
    logger.info("sign check: negative source=%.2f allocated(neg rows)=%.2f", neg_src, neg_alloc)

    # Overhead pool = what the sweep charges out, read off the receiving side.
    #
    # Not "the negative rows", which is only the same figure while every swept
    # department carries net cost. A department can net *negative* — an internal
    # service charge credited to it (5100) reduces its expense, and a reclass can
    # take the whole balance below zero — and its reversal row is then positive,
    # so a sign test drops it from the pool and overstates the figure by its whole
    # balance. AUG-2026 reported 2,780,924,579.39 against an actual 1,849,806,895.82,
    # the difference being Comp., Transf. & Improvement at -931,117,683.57.
    #
    # The receiving rows are the roster of `overhead_weights`, which excludes the
    # swept depts by construction, so splitting on that is exact whatever the signs.
    if len(overhead):
        charged_out = ~overhead["New Dept Code"].isin(lk.sweep_codes)
        pool = float(overhead.loc[charged_out, "Allocation"].sum())
    else:
        pool = 0.0

    recon = Recon(
        source_total=source_total,
        allocated_total=allocated_total,
        variance=variance,
        n_gl_lines=int(resolved[_GL_ID].nunique()),
        n_output_rows=len(out) + len(overhead),
        n_direct=n_direct_rows,
        n_distributed=n_distributed,
        n_rejects=len(rejects),
        n_overhead=len(overhead),
        overhead_pool=pool,
        ok=not breaches,
    )

    logger.info(
        "RECON source=%.2f allocated=%.2f variance=%.6f | rows=%d direct=%d dist=%d "
        "overhead=%d (pool=%.2f) rejects=%d",
        recon.source_total, recon.allocated_total, recon.variance,
        recon.n_output_rows, recon.n_direct, recon.n_distributed,
        recon.n_overhead, recon.overhead_pool, recon.n_rejects,
    )

    if breaches:
        raise ValueError("VALIDATION FAILED:\n  - " + "\n  - ".join(breaches))
    return recon


# ---------------------------------------------------------------------------
# 7. Load
# ---------------------------------------------------------------------------
def _final_frame(out: pd.DataFrame) -> pd.DataFrame:
    """Project onto the output contract and take the workbook's own headers."""
    df = out.copy()
    for col in OUTPUT_COLUMNS:
        if col not in df.columns:
            df[col] = pd.NA
    return df[OUTPUT_COLUMNS].rename(columns=OUTPUT_HEADERS)


def load(cfg: Config, out: pd.DataFrame, rejects: pd.DataFrame, recon: Recon) -> None:
    import os
    os.makedirs(os.path.dirname(cfg.output_path), exist_ok=True)

    dist = _final_frame(out)
    recon_df = pd.DataFrame([{
        "Source Total": recon.source_total,
        "Allocated Total": recon.allocated_total,
        "Variance": recon.variance,
        "GL Lines": recon.n_gl_lines,
        "Output Rows": recon.n_output_rows,
        "Direct": recon.n_direct,
        "Distributed": recon.n_distributed,
        "Overhead": recon.n_overhead,
        "Overhead Pool": recon.overhead_pool,
        "Rejects": recon.n_rejects,
    }])

    with pd.ExcelWriter(cfg.output_path, engine="openpyxl") as xw:
        dist.to_excel(xw, sheet_name="Distribution", index=False)
        recon_df.to_excel(xw, sheet_name="Reconciliation", index=False)
        if len(rejects):
            rejects.to_excel(xw, sheet_name="rejects", index=False)
    logger.info("wrote %s (%d rows)", cfg.output_path, len(dist))


def _write_reference_workbook(cfg: Config, out: pd.DataFrame, rejects: pd.DataFrame,
                              recon: Recon, tolerate: bool, period: str = None) -> bool:
    """Write the output workbook. Returns False if it failed and that was tolerated.

    ``tolerate`` is the snapshot-was-written flag: with the result already in the
    database, a file that cannot be written is a missing reference copy, not a
    failed run, and the run must not report failure for it. AUG-2026 hit exactly
    that — openpyxl died with ``[Errno 60] Operation timed out`` mid-save and took
    the whole run down with it, snapshot included, though every figure had already
    validated.

    Without a snapshot there is nothing else to show for the run, so the error is
    raised as before.
    """
    try:
        load(cfg, out, rejects, recon)
        return True
    except Exception as exc:
        if not tolerate:
            raise
        logger.error("could not write the reference workbook %s: %s — the database "
                     "snapshot is written and authoritative. Re-create the file with "
                     "--period %s --gl-from-db --basis-from-db (no --to-db needed).",
                     cfg.output_path, exc, period or "<period>")
        return False


def drop_empty_allocations(out: pd.DataFrame) -> pd.DataFrame:
    """Leave out the rows that allocate nothing.

    A receiving department sitting at 0% is real in the *basis* — that is the
    roster, and removing it there is what makes a department undiscoverable when
    its headcount returns. In the *output* it is noise: a row carrying no money,
    repeated once per GL line, which is most of the table in some months.

    Two guards:

    - a row is dropped only when its percentage *and* its allocation are zero,
      so a percentage rounded to zero that still carries money survives;
    - a GL line never disappears. Where every one of a line's rows is empty the
      lot is kept, so the snapshot still accounts for that line and it stays
      traceable back to the ledger.

    Applied after :func:`validate`, so the reconciliation gates always see the
    complete row set and can never be satisfied by rows this removed.
    """
    if out.empty:
        return out

    pct = pd.to_numeric(out["Percentage"], errors="coerce").fillna(0.0)
    alloc = pd.to_numeric(out["Allocation"], errors="coerce").fillna(0.0)
    empty = (pct == 0) & (alloc == 0)
    if not empty.any():
        return out

    survives = ~empty
    # Overhead rows carry no gl_line_id; they stand alone, so an empty one goes.
    has_id = out[_GL_ID].notna()
    paying_lines = set(out.loc[survives & has_id, _GL_ID])
    line_pays = out[_GL_ID].isin(paying_lines)
    keep = survives | (has_id & ~line_pays)

    dropped = int((~keep).sum())
    if dropped:
        logger.info("left out %d of %d row(s) that allocate nothing", dropped, len(out))
    return out[keep].reset_index(drop=True)


def apply_sales_attribution(out: pd.DataFrame, sales: pd.DataFrame,
                            rl: pd.DataFrame = None,
                            prefix: str = "4") -> pd.DataFrame:
    """Take revenue rows' receiving department and reporting line from sales.

    The cost engine resolves a revenue line the way it resolves a cost line:
    from the department the ledger states. That is wrong twice over for a sale.

    - **The department.** An invoice raised by a representative office states the
      office, which is a place, not a profit centre; the sale belongs to whoever
      performed the service. ``sales_distribution`` already works that out — see
      ``cost_distribution.sales_rules`` — and this carries the answer across.
    - **The reporting line.** COA keys it on the account alone, so every 4111-xx
      line reads "intercompany Germany" no matter where the customer is. A sale
      to TÜV NORD Malaysia is intercompany *outside* Germany, which only the
      counterparty can tell you.

    The originating ``Dept``/``Dept Code`` are left as the ledger stated them, so
    the invoice's own wording survives for audit; only the receiving side moves.
    Amounts are never touched, so the reconciliation that ran before this still
    holds after it.

    Matched on (Ref No., account, amount) with a counter for the few invoices
    carrying two identical lines — a complete 1:1 match over SEP-2026's 2,266
    revenue rows. A row with no counterpart keeps what it had.
    """
    if out.empty or sales is None or sales.empty:
        return out

    is_rev = _strip(out["Code"]).str.startswith(prefix, na=False)
    if not is_rev.any():
        return out

    def key(frame, ref, code, amount):
        k = pd.DataFrame({
            "_ref": _strip(frame[ref]),
            "_code": _strip(frame[code]),
            "_amt": pd.to_numeric(frame[amount], errors="coerce").round(2),
        })
        k["_n"] = k.groupby(["_ref", "_code", "_amt"]).cumcount()
        return k

    left = key(out[is_rev], "Ref No.", "Code", "Allocation")
    right = key(sales, "ref_no", "account_code", "subtotal")
    right = pd.concat([right, sales[["dept", "dept_div", "pc", "dept_code",
                                     "reporting_line"]].reset_index(drop=True)], axis=1)

    merged = left.reset_index().merge(right, on=["_ref", "_code", "_amt", "_n"], how="left")
    merged = merged.set_index("index")

    matched = merged["dept"].notna()
    idx = merged.index[matched]
    out = out.copy()
    out.loc[idx, "New Dept"] = merged.loc[matched, "dept"].values
    out.loc[idx, "Div"] = merged.loc[matched, "dept_div"].values
    out.loc[idx, "PC"] = merged.loc[matched, "pc"].values
    if "New Dept Code" in out.columns:
        out.loc[idx, "New Dept Code"] = merged.loc[matched, "dept_code"].values

    # The reporting line, and the code and label that must agree with it.
    line = merged.loc[matched, "reporting_line"]
    out.loc[idx, "Reporting Account Name"] = line.values
    if rl is not None and len(rl):
        code_of = dict(zip(_strip(rl["reporting_line_name"]), _strip(rl["Reporting Line"])))
        codes = _strip(line).map(code_of)
        out.loc[idx, "Reporting Code"] = codes.values
        out.loc[idx, "Reporting Account"] = (codes.fillna("") + " " + _strip(line)).str.strip().values

    logger.info("sales attribution applied to %d revenue row(s); %d unmatched",
                int(matched.sum()), int((~matched).sum()))
    return out


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------
def run(cfg: Config, dry_run: bool = False, recompute_basis: bool = False,
        to_db: bool = False, period: str = None, basis_from_db: bool = False,
        gl_from_db: bool = False, overhead: bool = None,
        sales_attribution: bool = True):
    if overhead is not None and overhead != cfg.overhead_enabled:
        cfg = replace(cfg, overhead_enabled=overhead)

    # The database is the record; the workbook is a reference feed. Once the GL
    # fact and the basis both come from MySQL there is nothing left for it to
    # supply, so it is not opened at all — a monthly run no longer depends on a
    # file being present, current, or readable.
    fully_db_driven = gl_from_db and basis_from_db
    if fully_db_driven:
        logger.info("fully DB-driven run: the workbook is not read")
    sheets = {} if fully_db_driven else extract(cfg)

    # Optionally take the GL fact from MySQL for this period instead of the
    # workbook (a fully DB-driven monthly run).
    if gl_from_db:
        if not period:
            raise ValueError("--gl-from-db requires --period MMM-YYYY")
        from load.cost_distribution_gl import read_gl_from_db
        from load.cost_distribution_db import get_cost_engine
        sheets["GL"] = read_gl_from_db(period, get_cost_engine())
        logger.info("loaded GL from distribution for period %s (%d lines)",
                    period, len(sheets["GL"]))

    # Tie the run to a month: apply this period's basis only to this period's GL.
    if period:
        sheets["GL"] = filter_gl_to_period(sheets["GL"], period)

    # Optionally take the reference/basis sheets from the editable MySQL tables
    # for this period instead of the workbook. GL (the monthly fact) still comes
    # from the workbook feed.
    if basis_from_db:
        if not period:
            raise ValueError("--basis-from-db requires --period YYYY-MM")
        from load.cost_distribution_basis import read_basis_from_db
        from load.cost_distribution_db import get_cost_engine
        db_sheets = read_basis_from_db(period, get_cost_engine())
        sheets.update(db_sheets)  # PC/COA/LOGIC/ALLOCATION/FTE/REV from DB
        logger.info("loaded basis from distribution for period %s", period)

    refreshed = None
    if recompute_basis:
        from cost_distribution.basis import attach_all_codes, recompute_allocation, verify_against
        sheets = attach_all_codes(cfg, sheets)
        refreshed = recompute_allocation(cfg, sheets["ALLOCATION"], sheets["FTE"], sheets["REV"])
        verify_against(cfg, refreshed, sheets["ALLOCATION"])
        sheets["ALLOCATION"] = refreshed
    lk = build_lookups(cfg, sheets)
    resolved = resolve_rule(cfg, sheets["GL"], lk)
    children, rejects = distribute(cfg, resolved, lk)
    base = enrich(children, lk)

    # Revenue belongs to whoever earned it, and its reporting line depends on the
    # customer — neither of which the cost side can see. Take both from the sales
    # distribution for this period when it is available. Amounts are untouched,
    # so this sits before validation rather than hiding from it.
    if period and sales_attribution:
        from load.cost_distribution_db import get_cost_engine
        from load.sales_distribution import read_period as read_sales_period
        sales_engine = get_cost_engine()
        if sales_engine is None:
            logger.info("no database to read sales_distribution from — revenue "
                        "keeps the attribution the ledger gave it")
        else:
            sales = read_sales_period(period, sales_engine)
            if len(sales):
                base = apply_sales_attribution(base, sales, sheets.get("RL"))
            else:
                logger.info("no sales_distribution rows for %s — revenue keeps the "
                            "attribution the ledger gave it", period)

    # Step E — sweep administrative overhead onto the revenue-generating depts.
    # Validated against the *base* output so the per-line conservation and
    # direct-row gates still see one row set per GL line.
    overhead = sweep_overhead(cfg, base, lk)
    recon = validate(cfg, resolved, base, rejects, lk, overhead)
    out = pd.concat([base, overhead], ignore_index=True) if len(overhead) else base
    # Validation has seen the full set; what gets stored and exported leaves out
    # the rows that allocate nothing.
    out = drop_empty_allocations(out)
    recon = replace(recon, n_output_rows=len(out))
    if dry_run:
        logger.info("dry-run: validation passed, nothing written")
        return out, rejects, recon

    # Any DB write for this period (snapshot or recompute-persist) requires the
    # period to be open — check before writing anything so a closed period stays
    # fully frozen.
    persist = refreshed is not None and period
    writes_db = to_db or persist
    engine = None
    if writes_db:
        from load.cost_distribution_db import get_cost_engine
        from load.cost_distribution_period import assert_period_open
        engine = get_cost_engine()
        assert_period_open(engine, period, "write distribution")

    # Persist the recomputed ALLOCATION back so the stored basis stays in sync
    # (full replace of this period's rows — no duplicate build-up).
    if persist:
        from load.cost_distribution_basis import persist_allocation
        n = persist_allocation(period, refreshed, engine)
        logger.info("persisted recomputed ALLOCATION to basis_allocation "
                    "for period %s (%d rows)", period, n)

    if to_db:
        from load.cost_distribution_db import load_to_db
        run_id = load_to_db(out, recon, cfg, recompute_basis=recompute_basis,
                            period=period, engine=engine)
        logger.info("loaded snapshot to distribution (run_id=%s, period=%s)",
                    run_id, period)

    # The workbook is written last, from the same frame the snapshot holds: it is
    # a reference copy, not the record, so it must not stand between a validated
    # result and the database.
    _write_reference_workbook(cfg, out, rejects, recon, tolerate=to_db, period=period)
    return out, rejects, recon


def main() -> None:
    parser = argparse.ArgumentParser(description="Automated Cost Distribution ETL")
    parser.add_argument("--dry-run", action="store_true",
                        help="run validation without writing output")
    parser.add_argument("--recompute-basis", action="store_true",
                        help="recompute FTE-*/Revenue-* factors from the FTE/REV sheets")
    parser.add_argument("--to-db", action="store_true",
                        help="also load the snapshot into the distribution DB (MySQL)")
    parser.add_argument("--period", help="monthly basis period, MMM-YYYY e.g. APR-2026")
    parser.add_argument("--basis-from-db", action="store_true",
                        help="read PC/COA/LOGIC/ALLOCATION/FTE/REV from the DB basis "
                             "tables for --period instead of the workbook")
    parser.add_argument("--import-basis", action="store_true",
                        help="seed the DB basis tables for --period from the workbook, then exit")
    parser.add_argument("--reseed-global", action="store_true",
                        help="with --import-basis, also refresh the global policy tables "
                             "(PC/COA/LOGIC) from the workbook")
    parser.add_argument("--verify-basis", action="store_true",
                        help="report whether basis_allocation still agrees with "
                             "basis_fte/basis_rev for --period (read-only), then exit")
    parser.add_argument("--rebuild-rev", action="store_true",
                        help="recompute basis_rev's three percentage columns for --period "
                             "from its Amount column, then exit")
    parser.add_argument("--rebuild-allocation", action="store_true",
                        help="refill basis_allocation for --period from basis_fixed plus "
                             "basis_fte/basis_rev, then exit")
    parser.add_argument("--import-fixed", action="store_true",
                        help="seed the global basis_fixed table from the Fixed rows of "
                             "--period's basis_allocation, then exit")
    parser.add_argument("--fill-codes", action="store_true",
                        help="write the department/account code into basis rows stored "
                             "with only a name (--period limits it to one month; without "
                             "it every month is filled), then exit")
    parser.add_argument("--import-gl", action="store_true",
                        help="seed the gl_entry table for --period from the workbook, then exit")
    parser.add_argument("--import-gl-from-accounting", action="store_true",
                        help="seed gl_entry for --period from accounting.gl (cost accounts "
                             "only) instead of the workbook, then exit")
    parser.add_argument("--gl-from-db", action="store_true",
                        help="read the GL fact from gl_entry for --period instead of the workbook")
    parser.add_argument("--no-overhead", dest="overhead", action="store_false", default=None,
                        help="skip the overhead sweep (leave admin cost on the admin depts)")
    parser.add_argument("--close-period", action="store_true",
                        help="lock --period against further writes, then exit")
    parser.add_argument("--reopen-period", action="store_true",
                        help="unlock --period, then exit")
    parser.add_argument("--note", help="note stored with --close-period")
    parser.add_argument("--input", help="override input workbook path")
    parser.add_argument("--output", help="override output workbook path")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    # Load .env so COST_DB_* (and any path overrides) are available for --to-db.
    try:
        from dotenv import load_dotenv
        import os as _os
        load_dotenv(_os.path.join(_os.path.dirname(__file__), "..", ".env"))
    except ImportError:
        pass

    cfg = load_config()
    if args.input:
        cfg = Config(input_path=args.input, output_path=cfg.output_path)
    if args.output:
        cfg = Config(input_path=cfg.input_path, output_path=args.output)

    # Canonicalise the period to MMM-YYYY (accepts APR-2026 or 2026-04).
    period = normalize_period(args.period) if args.period else None

    if args.close_period or args.reopen_period:
        if not period:
            parser.error("--close-period/--reopen-period require --period MMM-YYYY")
        from load.cost_distribution_db import get_cost_engine
        from load.cost_distribution_period import close_period, reopen_period
        engine = get_cost_engine()
        if args.close_period:
            close_period(engine, period, note=args.note)
            logger.info("closed period %s (locked against writes)", period)
        else:
            existed = reopen_period(engine, period)
            logger.info("reopened period %s%s", period,
                        "" if existed else " (was not closed)")
        return

    if args.import_basis:
        if not period:
            parser.error("--import-basis requires --period MMM-YYYY (e.g. APR-2026)")
        from load.cost_distribution_basis import import_basis_from_workbook
        from load.cost_distribution_db import get_cost_engine
        from load.cost_distribution_period import assert_period_open
        engine = get_cost_engine()
        assert_period_open(engine, period, "seed basis")
        counts = import_basis_from_workbook(cfg, period, engine,
                                            refresh_global=args.reseed_global)
        logger.info("seeded basis for period %s: %s (global refreshed=%s)",
                    period, counts, args.reseed_global)
        return

    if args.verify_basis:
        if not period:
            parser.error("--verify-basis requires --period MMM-YYYY (e.g. JUL-2026)")
        from cost_distribution.basis import (
            attach_all_codes, coa_reporting_conflicts, recompute_allocation, drift_by_method)
        from load.cost_distribution_basis import read_basis_from_db
        from load.cost_distribution_db import get_cost_engine
        db = attach_all_codes(cfg, read_basis_from_db(period, get_cost_engine()))

        # The COA master states each account's reporting line three times over
        # (code, name, label). Renumbering an account into a different line
        # updates some and leaves the rest — 5100 Internal services charges moved
        # from revenue to cost of sales carrying the revenue line's code and
        # label — and the label is what the output reports under. Checked before
        # the ALLOCATION drift because it is a policy error, not a stale figure.
        conflicts = coa_reporting_conflicts(db["COA"], db["RL"])
        for _, r in conflicts.iterrows():
            logger.error("COA %s (%s): %s — states %r, expected %r",
                         r["Code"], r["Account Name"], r["conflict"],
                         r["stated"], r["expected"])
        if len(conflicts):
            raise SystemExit(
                f"{len(conflicts)} COA account(s) disagree with the reporting-line "
                f"master. Fix basis_coa before distributing {period}."
            )
        logger.info("COA reporting lines consistent across %d account(s)", len(db["COA"]))

        refreshed = recompute_allocation(cfg, db["ALLOCATION"], db["FTE"], db["REV"])
        report = drift_by_method(cfg, refreshed, db["ALLOCATION"])
        logger.info("basis check for %s (%d FTE rows, %d REV rows)",
                    period, len(db["FTE"]), len(db["REV"]))
        for _, r in report.iterrows():
            logger.info("  %-8s %-42s depts=%-3d sum=%.6f drift=%.9f %s",
                        r["basis"], r["method"], r["depts"], r["sum_stored"],
                        r["max_drift"], "OK" if r["in_sync"] else "OUT OF SYNC")
        stale = report[~report["in_sync"]]
        if len(stale):
            logger.warning("%d method(s) out of sync with their basis: %s. "
                           "Refresh with --rebuild-allocation --period %s",
                           len(stale), ", ".join(stale["method"]), period)
            raise SystemExit(1)
        logger.info("all %d method(s) agree with their basis", len(report))
        return

    if args.fill_codes:
        from load.cost_distribution_basis import fill_basis_codes
        from load.cost_distribution_db import get_cost_engine
        rep = fill_basis_codes(cfg, get_cost_engine(), period)
        unresolved = rep.pop("unresolved")
        logger.info("codes filled %s: %s", period or "(every period)", rep)
        for table, names in unresolved.items():
            for name, n in names.items():
                logger.warning("  %s: %r (%d row(s)) resolves to no code", table, name, n)
        if unresolved:
            raise SystemExit("some rows have no code — fill them by hand or add the old "
                             "name to Config.dept_aliases")
        return

    if args.import_fixed:
        if not period:
            parser.error("--import-fixed requires --period MMM-YYYY (e.g. JUL-2026)")
        from load.cost_distribution_basis import import_fixed_from_allocation
        from load.cost_distribution_db import get_cost_engine
        n = import_fixed_from_allocation(period, get_cost_engine())
        logger.info("seeded basis_fixed from %s: %d row(s). These carry into every "
                    "month's rebuild until edited.", period, n)
        return

    if args.rebuild_rev:
        if not period:
            parser.error("--rebuild-rev requires --period MMM-YYYY (e.g. SEP-2026)")
        from cost_distribution.basis import attach_codes, recompute_revenue_percentages
        from load.cost_distribution_basis import persist_rev, read_basis_from_db
        from load.cost_distribution_db import get_cost_engine
        from load.cost_distribution_period import assert_period_open
        engine = get_cost_engine()
        assert_period_open(engine, period, "rebuild basis_rev")

        # Written back with each division's department code, so the stored
        # REV is keyed the way the recompute reads it.
        db = read_basis_from_db(period, engine, optional={"ALLOCATION"})
        rev = attach_codes(cfg, "REV", db["REV"], db)
        refreshed = recompute_revenue_percentages(cfg, rev)
        n = persist_rev(period, refreshed, engine)
        logger.info("rebuilt basis_rev for %s: %d row(s) written", period, n)
        return

    if args.rebuild_allocation:
        if not period:
            parser.error("--rebuild-allocation requires --period MMM-YYYY (e.g. JUL-2026)")
        from cost_distribution.basis import (
            attach_all_codes, attach_codes, basis_column, recompute_allocation, verify_against)
        from cost_distribution.periods import date_to_period
        from load.cost_distribution_basis import (
            latest_allocation_period, persist_allocation, read_basis_from_db,
            read_fixed_from_db,
        )
        from load.cost_distribution_db import get_cost_engine
        from load.cost_distribution_period import assert_period_open
        engine = get_cost_engine()
        assert_period_open(engine, period, "rebuild basis_allocation")

        # ALLOCATION is what this step produces, so a month that has none yet is
        # not an error here.
        db = attach_all_codes(cfg, read_basis_from_db(period, engine, optional={"ALLOCATION"}))
        stored = db["ALLOCATION"]

        # Two things the recompute needs beyond FTE/REV: the fixed splits, and
        # the receiving-dept roster (a dept sitting at 0% exists only there and
        # cannot be discovered from FTE/REV). The fixed splits come from the
        # global basis_fixed, so a new month needs no previous month; the roster
        # comes from this period's own ALLOCATION, or the newest earlier one.
        fixed = attach_codes(cfg, "ALLOCATION", read_fixed_from_db(engine), db)
        if fixed.empty:
            if stored.empty:
                raise SystemExit(
                    f"Nothing to rebuild {period} from: basis_fixed is empty and "
                    f"{period} has no basis_allocation. Seed the fixed splits once with "
                    f"--import-fixed --period <a month that has them>."
                )
            logger.warning("basis_fixed is empty — taking the fixed splits from %s's own "
                           "basis_allocation. Seed it with --import-fixed.", period)
            base = stored
        else:
            roster_src = stored
            if roster_src.empty:
                carried = latest_allocation_period(engine, before=period)
                if carried is None:
                    logger.info("no earlier basis_allocation to carry a roster from — the "
                                "receiving departments come from %s's own FTE/REV", period)
                    roster_src = stored
                else:
                    logger.info("carrying the receiving-dept roster from %s", carried)
                    roster_src = attach_codes(cfg, "ALLOCATION", read_basis_from_db(
                        date_to_period(carried), engine)["ALLOCATION"], db)
            # Only the derived methods are taken from the roster source; its own
            # fixed rows are ignored in favour of basis_fixed.
            derived = roster_src[basis_column(cfg, roster_src["Distribution"]) != "Fixed"] \
                if len(roster_src) else roster_src
            base = pd.concat([fixed, derived], ignore_index=True)

        refreshed = recompute_allocation(cfg, base, db["FTE"], db["REV"])
        n = persist_allocation(period, refreshed, engine)
        if len(stored):
            drift = verify_against(cfg, refreshed, stored)
            logger.info("rebuilt basis_allocation for %s: %d rows written "
                        "(max drift vs previously stored %.9f)", period, n, drift)
        else:
            logger.info("rebuilt basis_allocation for %s: %d rows written "
                        "(first build for this period — nothing stored to compare against)",
                        period, n)
        return

    if args.import_gl_from_accounting:
        if not period:
            parser.error("--import-gl-from-accounting requires --period MMM-YYYY")
        from load.cost_distribution_gl import import_gl_from_accounting
        from load.cost_distribution_db import get_cost_engine, get_finance_engine
        from load.cost_distribution_period import assert_period_open
        engine = get_cost_engine()
        assert_period_open(engine, period, "seed gl_entry from accounting")
        rep = import_gl_from_accounting(cfg, period, engine, get_finance_engine())
        logger.info("gl_entry seeded from accounting.gl for %s: %d of %d rows "
                    "(cost %.2f, revenue %.2f; canonicalised %d dept name(s), "
                    "%d account name(s))",
                    rep["period"], rep["imported"], rep["source_rows"],
                    rep["cost"], rep["revenue"], rep["dept_renamed"], rep["account_renamed"])
        for reason, (n, amt) in rep["excluded"].items():
            if n:
                logger.info("  excluded %-22s %5d rows  %18.2f", reason, n, amt)
        return

    if args.import_gl:
        if not period:
            parser.error("--import-gl requires --period MMM-YYYY (e.g. APR-2026)")
        from load.cost_distribution_gl import import_gl_from_workbook
        from load.cost_distribution_db import get_cost_engine
        from load.cost_distribution_period import assert_period_open
        engine = get_cost_engine()
        assert_period_open(engine, period, "seed gl_entry")
        n = import_gl_from_workbook(cfg, period, engine)
        logger.info("seeded gl_entry for period %s: %d lines", period, n)
        return

    run(cfg, dry_run=args.dry_run, recompute_basis=args.recompute_basis,
        to_db=args.to_db, period=period, basis_from_db=args.basis_from_db,
        gl_from_db=args.gl_from_db, overhead=args.overhead)


if __name__ == "__main__":
    main()
