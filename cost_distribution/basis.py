r"""Optional basis recompute — refresh the ALLOCATION split factors from source.

The `ALLOCATION` sheet is authoritative for a normal run, but its `FTE - *` and
`Revenue - *` percentages are *derived*:

- **FTE - \*** — headcount (`HC`) share by `Dept`, within a `Location` scope
  (``FTE - All`` = every employee; the others filter on a Location token). See
  ``Config.fte_scopes``.
- **Revenue - \*** — the matching percentage column on the `REV` sheet, grouped
  by `Div` (which is the receiving `New Dept`). See ``Config.rev_method_column``.

Recomputing keeps the *roster* of receiving departments from the current
`ALLOCATION` (some appear with a 0% share and cannot be derived from `FTE`/`REV`
alone), and only refreshes the percentage values. Use ``recompute_allocation``
to produce a refreshed ALLOCATION frame, and ``verify_against`` to prove the
recomputed factors reproduce the authoritative ones to tolerance.
"""
from __future__ import annotations

import logging
from typing import Dict

import pandas as pd

from cost_distribution.config import Config

logger = logging.getLogger("cost_distribution.basis")


# Values of the ``basis`` column on ALLOCATION / basis_allocation.
BASIS_FTE = "basis_fte"
BASIS_REV = "basis_rev"
BASIS_FIXED = "Fixed"


def _strip(s: pd.Series) -> pd.Series:
    return s.astype("string").str.strip()


def basis_of(cfg: Config, method) -> str:
    """Which source drives a method's percentages — the single rule everything uses.

    Anything not configured as FTE- or revenue-driven is ``Fixed``: a
    hand-maintained split the recompute must leave alone.
    """
    if method in cfg.fte_scopes:
        return BASIS_FTE
    if method in cfg.rev_method_column:
        return BASIS_REV
    return BASIS_FIXED


def basis_column(cfg: Config, methods: pd.Series) -> pd.Series:
    """Vectorised :func:`basis_of` over a column of method names."""
    return _strip(methods).map(lambda m: basis_of(cfg, m))


def _emit_depts(roster: Dict[str, list], method: str, share: pd.Series) -> list:
    """Departments a method must emit: the roster, plus any that carry weight.

    The roster preserves departments that have dropped to 0% — they cannot be
    discovered from FTE/REV. But a department with a **non-zero** share that the
    roster omits must be added, or its share is counted into the denominator and
    then thrown away: the percentages no longer sum to 1 and exactly that much
    cost goes unallocated.

    System Certification Services did this in AUG-2026 — no headcount in July, so
    it was absent from the roster, then 8 of 285 heads in August. FTE - All summed
    to 0.971930, FTE - Surabaya to 0.5, and the run failed reconciliation by
    11,360,000.43.

    A zero share is the opposite case and stays out: ``Revenue - System
    Certification Services`` names 7 of the 13 divisions on purpose, and the other
    six sit at 0.000000 in its REV column. Adding them would pad the table with
    rows the workbook does not have and change nothing.
    """
    present = [d for d in share.index if d is not None and not pd.isna(d)]
    listed = roster.get(method)
    if listed is None:
        return present

    seen = set(listed)
    extra = [d for d in present if d not in seen and float(share.get(d, 0.0)) != 0.0]
    if extra:
        logger.warning("%s: %s in the basis but not in the roster — added, "
                       "otherwise their share of the cost stays unallocated",
                       method, ", ".join(map(str, extra)))
    return list(listed) + extra


def recompute_fte_factors(cfg: Config, fte: pd.DataFrame, roster: Dict[str, list]) -> pd.DataFrame:
    """Return long-form (Distribution, New Dept, Percentage) for every FTE-* method.

    `roster[method]` is the ordered list of receiving departments to emit (taken
    from the current ALLOCATION), so depts with no headcount in scope still
    appear at 0%. Departments with headcount that the roster omits are appended —
    see :func:`_emit_depts`.
    """
    f = fte.copy()
    f["Dept"] = _strip(f["Dept"])
    f["HC"] = pd.to_numeric(f["HC"], errors="raise")

    rows = []
    for method, (column, token) in cfg.fte_scopes.items():
        if token is None:
            scope = f
        else:
            if column not in f.columns:
                raise ValueError(
                    f"FTE scope for {method!r} needs column {column!r}, which the "
                    f"FTE register does not have (has: {list(f.columns)})."
                )
            scope = f[_strip(f[column]).str.contains(token, case=False, na=False, regex=False)]
            if scope.empty:
                logger.warning("FTE scope %r (%s contains %r) matched no employees",
                               method, column, token)
        share = scope.groupby("Dept")["HC"].sum()
        total = share.sum()
        share = share / total if total else share
        for dept in _emit_depts(roster, method, share):
            rows.append({
                "Distribution": method,
                "New Dept": dept,
                "Percentage": float(share.get(dept, 0.0)),
            })
    return pd.DataFrame(rows)


def recompute_revenue_factors(cfg: Config, rev: pd.DataFrame, roster: Dict[str, list]) -> pd.DataFrame:
    """Return long-form (Distribution, New Dept, Percentage) for every Revenue-* method."""
    r = rev.copy()
    r["Div"] = _strip(r["Div"])

    rows = []
    for method, col in cfg.rev_method_column.items():
        share = r.groupby("Div")[col].sum()
        total = float(share.sum())
        # Renormalise, as the FTE path already does. The REV sheet states its
        # percentages to nine decimals, so a column can sum to 1.000000001 — an
        # error of 1e-9 that, spread over hundreds of millions of rupiah, breaks
        # per-line conservation by a few tenths.
        if total:
            if abs(total - 1.0) > cfg.rev_share_tolerance:
                logger.warning("REV column %r sums to %.9f, not 1 — renormalising, "
                               "but check the source figures", col, total)
            share = share / total
        for dept in _emit_depts(roster, method, share):
            rows.append({
                "Distribution": method,
                "New Dept": dept,
                "Percentage": float(share.get(dept, 0.0)),
            })
    return pd.DataFrame(rows)


def _roster_from(alloc: pd.DataFrame, methods) -> Dict[str, list]:
    a = alloc.copy()
    a["Distribution"] = _strip(a["Distribution"])
    a["New Dept"] = _strip(a["New Dept"])
    out = {}
    for m in methods:
        roster = list(a.loc[a["Distribution"] == m, "New Dept"])
        # A method the frame does not mention has no roster to preserve. Leaving
        # it out (rather than mapping it to an empty list, which would emit no
        # rows at all) lets the recompute fall back to the departments the FTE /
        # REV data itself names — how a month with no previous ALLOCATION starts.
        if roster:
            out[m] = roster
    return out


def recompute_allocation(cfg: Config, alloc: pd.DataFrame, fte: pd.DataFrame,
                         rev: pd.DataFrame) -> pd.DataFrame:
    """Return a refreshed ALLOCATION: FTE-*/Revenue-* recomputed, rest unchanged.

    Lab Distribution and the remaining fixed-percentage methods pass through
    untouched; only the headcount- and revenue-driven factors are recomputed.
    """
    a = alloc.copy()
    a["Distribution"] = _strip(a["Distribution"])
    a["New Dept"] = _strip(a["New Dept"])

    fte_methods = list(cfg.fte_scopes)
    rev_methods = list(cfg.rev_method_column)
    recomputed_methods = set(fte_methods) | set(rev_methods)

    fte_roster = _roster_from(a, fte_methods)
    rev_roster = _roster_from(a, rev_methods)

    fte_long = recompute_fte_factors(cfg, fte, fte_roster)
    rev_long = recompute_revenue_factors(cfg, rev, rev_roster)

    passthrough = a[~a["Distribution"].isin(recomputed_methods)].copy()
    refreshed = pd.concat([passthrough, fte_long, rev_long], ignore_index=True)
    # Stamp every row with its source, so the stored basis is self-describing.
    refreshed["Basis"] = basis_column(cfg, refreshed["Distribution"])
    # Spell out which basis each method came from, so the result can be checked
    # against the basis map without reading config.
    present = set(a["Distribution"].dropna())
    logger.info("basis_fte  -> %s", sorted(present & set(fte_methods)) or "none")
    logger.info("basis_rev  -> %s", sorted(present & set(rev_methods)) or "none")
    logger.info("fixed (unchanged) -> %s", sorted(present - recomputed_methods) or "none")
    unknown = recomputed_methods - present
    if unknown:
        logger.warning("configured basis methods absent from ALLOCATION: %s", sorted(unknown))
    logger.info("recomputed basis for %d methods (%d of %d rows)",
                len(present & recomputed_methods),
                len(fte_long) + len(rev_long), len(refreshed))
    return refreshed


def drift_by_method(cfg: Config, refreshed: pd.DataFrame,
                    authoritative: pd.DataFrame) -> pd.DataFrame:
    """Per-method comparison of stored factors against what FTE/REV imply.

    One row per distribution method: where its percentages come from, how far the
    stored `ALLOCATION` has drifted from a fresh recompute, and whether the set
    still sums to 1. `Fixed` methods are reported too — their drift is 0 by
    construction, which is itself worth showing.
    """
    def keyed(df):
        d = df.copy()
        d["Distribution"] = _strip(d["Distribution"])
        d["New Dept"] = _strip(d["New Dept"])
        return d.groupby(["Distribution", "New Dept"])["Percentage"].sum()

    ref, auth = keyed(refreshed), keyed(authoritative)
    joined = pd.concat([auth.rename("stored"), ref.rename("recomputed")], axis=1).fillna(0.0)
    joined["drift"] = (joined["stored"] - joined["recomputed"]).abs()

    rows = []
    for method, grp in joined.groupby(level="Distribution"):
        rows.append({
            "method": method,
            "basis": basis_of(cfg, method),
            "depts": len(grp),
            "sum_stored": round(float(grp["stored"].sum()), 9),
            "max_drift": float(grp["drift"].max()),
            "in_sync": bool(grp["drift"].max() <= cfg.tolerance),
        })
    out = pd.DataFrame(rows).sort_values(["basis", "method"]).reset_index(drop=True)
    return out


def verify_against(cfg: Config, refreshed: pd.DataFrame, authoritative: pd.DataFrame) -> float:
    """Max abs percentage diff between recomputed and authoritative ALLOCATION.

    Returns the max absolute difference (0.0 = exact match). Logs any breaches.
    """
    def key(df):
        d = df.copy()
        d["Distribution"] = _strip(d["Distribution"])
        d["New Dept"] = _strip(d["New Dept"])
        return d.groupby(["Distribution", "New Dept"])["Percentage"].sum()

    ref, auth = key(refreshed), key(authoritative)
    joined = pd.concat([auth.rename("auth"), ref.rename("ref")], axis=1).fillna(0.0)
    diff = (joined["auth"] - joined["ref"]).abs()
    worst = float(diff.max()) if len(diff) else 0.0
    breaches = diff[diff > cfg.tolerance]
    if len(breaches):
        logger.warning("basis recompute differs on %d keys (max %.6f)", len(breaches), worst)
    else:
        logger.info("basis recompute verified: max abs diff %.9f", worst)
    return worst


# ---------------------------------------------------------------------------
# COA <-> RL referential check
# ---------------------------------------------------------------------------
def _same_line_name(a, b) -> bool:
    """Two reporting-line names that differ only in case or spacing are one name."""
    if pd.isna(a) or pd.isna(b):
        return pd.isna(a) and pd.isna(b)
    return " ".join(str(a).split()).casefold() == " ".join(str(b).split()).casefold()


def coa_reporting_conflicts(coa: pd.DataFrame, rl: pd.DataFrame) -> pd.DataFrame:
    """COA rows whose reporting line disagrees with itself or with the RL master.

    Three ways an account can be wrong, all of them the same mistake half-made:
    an account is renumbered into a different reporting line, and only some of
    the three columns that state that line are updated.

    ``label``
        ``Reporting Account`` is not ``"<Reporting Code> <Reporting Line>"``. It
        is the label the distribution output carries, so a stale one reports the
        account under its previous line however correct the rest of the row is.
    ``unknown_code``
        ``Reporting Code`` names no line in the RL master.
    ``name``
        The code is a real line, but ``Reporting Line`` is not that line's name
        — the account has been given one line's code and another's name.

    The name comparison ignores case and spacing: the COA and RL sheets are
    maintained by hand and disagree on capitalisation for a handful of lines
    ("Travel Costs" / "Travel costs"), which is not the mistake this looks for.

    Returns one row per conflict with the expected value, empty when the master
    is consistent. RL is reference-only and may be absent; without it the two
    checks that need it are skipped rather than raising.
    """
    if coa.empty:
        return pd.DataFrame(columns=["Code", "Account Name", "conflict", "stated", "expected"])

    code = _strip(coa["Code"])
    rep_code = _strip(coa["Reporting Code"])
    rep_line = _strip(coa["Reporting Line"])
    rep_acct = _strip(coa["Reporting Account"])
    name = _strip(coa["Account Name"])

    rows = []

    # 1) The label must be the two columns beside it, spelled out.
    expected_label = rep_code.str.cat(rep_line, sep=" ", na_rep="")
    bad = rep_acct.notna() & (rep_acct != expected_label)
    for i in coa.index[bad]:
        rows.append({"Code": code[i], "Account Name": name[i], "conflict": "label",
                     "stated": rep_acct[i], "expected": expected_label[i]})

    # 2)+3) Against the RL master, when it is seeded.
    if not rl.empty:
        line_name = dict(zip(_strip(rl["Reporting Line"]), _strip(rl["reporting_line_name"])))
        for i in coa.index:
            stated_code = rep_code[i]
            if pd.isna(stated_code):
                continue
            if stated_code not in line_name:
                rows.append({"Code": code[i], "Account Name": name[i],
                             "conflict": "unknown_code", "stated": stated_code,
                             "expected": "a Reporting Line in the RL master"})
            elif pd.notna(rep_line[i]) and not _same_line_name(rep_line[i], line_name[stated_code]):
                rows.append({"Code": code[i], "Account Name": name[i],
                             "conflict": "name", "stated": rep_line[i],
                             "expected": line_name[stated_code]})

    return pd.DataFrame(rows, columns=["Code", "Account Name", "conflict", "stated", "expected"])


# ---------------------------------------------------------------------------
# REV percentages from the Amount column
# ---------------------------------------------------------------------------
def recompute_revenue_percentages(cfg: Config, rev: pd.DataFrame) -> pd.DataFrame:
    """Return ``rev`` with its percentage columns computed from ``Amount``.

    Each column is a division's share of the revenue earned inside its scope
    (``cfg.rev_scopes``): ``Percentage All`` over every division, ``Percentage
    HO`` over the head-office ones, ``Percentage Certification Services`` over
    Auditing Indonesia's. A division outside a scope gets 0 — it takes no part
    in that split, which is what keeps the column summing to exactly 1.

    These three were typed in by hand until now, which is why they could drift
    from the Amount beside them. They are derived, so they should be derived.

    A scope whose revenue is zero is **left exactly as stored** rather than
    written to zeros: an all-zero column makes its ALLOCATION method sum to 0,
    and the month's cost on that method then goes unallocated and fails
    reconciliation — the same way the Tower methods did in SEP-2026. A month
    with no Amount at all is returned untouched for the same reason.
    """
    out = rev.copy()
    amount = pd.to_numeric(out.get("Amount"), errors="coerce").fillna(0.0)
    if float(amount.abs().sum()) == 0:
        logger.warning("REV has no Amount — percentages left as they were stored")
        return out

    for column, (scope_col, scope_value) in cfg.rev_scopes.items():
        if column not in out.columns:
            logger.warning("REV has no column %r to write — skipped", column)
            continue
        if scope_col is None:
            in_scope = pd.Series(True, index=out.index)
        elif scope_col not in out.columns:
            logger.warning("REV scope for %r needs column %r, which it does not have "
                           "(has: %s) — left as stored", column, scope_col, list(out.columns))
            continue
        else:
            in_scope = _strip(out[scope_col]).str.casefold() == str(scope_value).strip().casefold()

        total = float(amount.where(in_scope, 0.0).sum())
        if total == 0:
            logger.warning("REV scope %r (%s == %r) earned nothing — %r left as stored, "
                           "because an all-zero column leaves its method's cost unallocated",
                           column, scope_col, scope_value, column)
            continue

        out[column] = (amount / total).where(in_scope, 0.0)
        logger.info("REV %-34s %2d division(s), base %.2f",
                    column, int(in_scope.sum()), total)
    return out
