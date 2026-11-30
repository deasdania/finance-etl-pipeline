r"""Optional basis recompute — refresh the ALLOCATION split factors from source.

The `ALLOCATION` sheet is authoritative for a normal run, but its `FTE - *` and
`Revenue - *` percentages are *derived*:

- **FTE - \*** — headcount (`HC`) share by `Dept Code`, within a `Location`
  scope (``FTE - All`` = every employee; the others filter on a Location token).
  See ``Config.fte_scopes``.
- **Revenue - \*** — the matching percentage column on the `REV` sheet, grouped
  by `Dept Code` (the receiving department). See ``Config.rev_method_column``.

Every frame passed in must already carry its codes — see :func:`attach_codes`.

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


def _norm(s: pd.Series) -> pd.Series:
    """Name-matching key: trimmed, internal whitespace collapsed, casefolded."""
    return _strip(s).str.replace(r"\s+", " ", regex=True).str.casefold()


def norm_key(value) -> str:
    """:func:`_norm` for one value — the key the name-to-code maps are built on."""
    return _norm(pd.Series([value])).iloc[0]


# ---------------------------------------------------------------------------
# Codes are the keys; names are labels
# ---------------------------------------------------------------------------
# Department and account names change — seven departments were renamed on
# 2026-10-01 — while their codes do not. Every join in the engine therefore runs
# on `Dept Code` / `New Dept Code` / `Account Code`. A row stored with only a
# name (the workbook feed, rows written before the code columns existed) has its
# code resolved here, once, and from then on the name is only what is shown.

# Per sheet: (code column, name column it is resolved from).
DEPT_KEYS = {
    "ALLOCATION": ("New Dept Code", "New Dept"),
    "FTE": ("Dept Code", "Dept"),
    "REV": ("Dept Code", "Div"),
}


def dept_name_to_code(cfg: Config, pc: pd.DataFrame) -> Dict[str, str]:
    """norm(department name) -> Dept Code: the PC master's names plus cfg.dept_aliases.

    A current name always wins over an alias, so a former name that has since
    been given to another department resolves to that department.
    """
    if "Dept Code" not in pc.columns:
        raise ValueError(
            "The PC master has no 'Dept Code' column. Departments are keyed on "
            "their code, so the master must carry it."
        )
    out = {k: v for k, v in zip(_norm(pc["Dept"]), _strip(pc["Dept Code"]))
           if not pd.isna(k) and not pd.isna(v)}
    for old, new in cfg.dept_aliases.items():
        code = out.get(norm_key(new))
        if code is not None:
            out.setdefault(norm_key(old), code)
    return out


def _name_code_pairs(m: pd.DataFrame, code_col: str) -> Dict[str, str]:
    """norm(name) -> code for the names that mean exactly one code in ``m``."""
    if m is None or m.empty or code_col not in m.columns or "Account Name" not in m.columns:
        return {}
    p = pd.DataFrame({"name": _norm(m["Account Name"]),
                      "code": _strip(m[code_col])}).dropna().drop_duplicates()
    unique = p.groupby("name")["code"].nunique()
    p = p[p["name"].isin(unique[unique == 1].index)]
    return dict(zip(p["name"], p["code"]))


def account_name_to_code(cfg: Config, coa: pd.DataFrame,
                         logic: pd.DataFrame | None = None) -> Dict[str, str]:
    """norm(account name) -> Account Code.

    COA is the master of what each code is called, so it decides; LOGIC only
    fills in names COA does not know. The V.05 workbook's LOGIC states
    "Depreciation Of Leasing Car Vehicle" under 7201 as well as 7202, where COA
    gives that name to 7202 alone. A name that means two codes within one
    master is left out rather than guessed.
    """
    out = {**_name_code_pairs(logic, "Account Code"), **_name_code_pairs(coa, "Code")}
    for old, new in cfg.account_name_aliases.items():
        code = out.get(norm_key(new))
        if code is not None:
            out.setdefault(norm_key(old), code)
    return out


def _weight(sheet: str, df: pd.DataFrame) -> pd.Series:
    """Whether a row carries anything — an unresolved row that does is an error."""
    cols = {"ALLOCATION": ["Percentage"], "FTE": ["HC"],
            "REV": ["Amount", "Percentage All", "Percentage HO",
                    "Percentage Certification Services"]}[sheet]
    present = [c for c in cols if c in df.columns]
    if not present:
        return pd.Series(False, index=df.index)
    vals = df[present].apply(pd.to_numeric, errors="coerce").fillna(0.0)
    return (vals != 0).any(axis=1)


def attach_codes(cfg: Config, sheet: str, df: pd.DataFrame,
                 masters: Dict[str, pd.DataFrame]) -> pd.DataFrame:
    """Return ``df`` keyed on codes, with its names restated from the master.

    ``sheet`` is ALLOCATION (also used for basis_fixed), FTE or REV. A filled
    code column is taken as is; a blank one is resolved from the name beside it.
    The name is then rewritten to the PC master's name for that code, so a
    renamed department reads its current name everywhere. Lab Distribution rows
    get an ``Account Code`` the same way, from their ``Account Name``.

    A row that resolves to no code and still carries weight raises — joined on
    a blank code it would allocate to nobody. A weightless one (a 0% roster
    entry for a department that no longer exists) is dropped with a warning.
    """
    if df is None:
        return df
    code_col, name_col = DEPT_KEYS[sheet]
    out = df.copy()
    pc = masters["PC"]
    by_name = dept_name_to_code(cfg, pc)
    if code_col not in out.columns:
        out[code_col] = pd.NA
    out[code_col] = _strip(out[code_col]).replace("", pd.NA)
    if sheet == "ALLOCATION" and "Account Code" not in out.columns:
        out["Account Code"] = pd.NA
    if out.empty:
        return out

    missing = out[code_col].isna()
    if missing.any() and name_col in out.columns:
        out.loc[missing, code_col] = _norm(out.loc[missing, name_col]).map(by_name)

    unresolved = out[code_col].isna()
    if unresolved.any():
        heavy = unresolved & _weight(sheet, out)
        if heavy.any():
            names = out.loc[heavy, name_col].astype("string").value_counts()
            raise ValueError(
                f"{sheet}: {int(heavy.sum())} row(s) name a department that has no "
                f"code — {', '.join(f'{n!r} ({c})' for n, c in names.items())}. "
                f"Fill {code_col!r} on those rows, or add the old name to "
                f"Config.dept_aliases."
            )
        logger.warning("%s: dropped %d 0%% row(s) for department(s) with no code: %s",
                       sheet, int(unresolved.sum()),
                       ", ".join(sorted(set(out.loc[unresolved, name_col].dropna().astype(str)))))
        out = out[~unresolved].copy()

    code_to_name = dict(zip(_strip(pc["Dept Code"]), _strip(pc["Dept"])))
    if name_col in out.columns:
        out[name_col] = out[code_col].map(code_to_name).fillna(_strip(out[name_col]))
    else:
        out[name_col] = out[code_col].map(code_to_name)

    if sheet == "ALLOCATION":
        is_lab = _strip(out["Distribution"]) == cfg.lab_distribution_method
        if "Account Code" not in out.columns:
            out["Account Code"] = pd.NA
        out["Account Code"] = _strip(out["Account Code"]).replace("", pd.NA)
        if "Account Name" not in out.columns:
            out["Account Name"] = pd.NA

        # "All Account" says the split holds for every account. Only Lab
        # Distribution keys on the account, so for every other method the label
        # is a statement of intent the join never reads — but on a Lab row it
        # names no account, matches nothing, and would send the line to rejects.
        wildcard = is_lab & (_norm(out["Account Name"]) == norm_key(cfg.all_accounts_label))
        if wildcard.any():
            raise ValueError(
                f"{cfg.lab_distribution_method} splits by account, so "
                f"{cfg.all_accounts_label!r} is not a valid Account Name for it "
                f"({int(wildcard.sum())} row(s): "
                f"{', '.join(map(str, out.loc[wildcard, name_col].head(5)))}). Name the "
                f"accounts, or use a method that applies to all of them."
            )

        need = is_lab & out["Account Code"].isna()
        if need.any():
            by_acct = account_name_to_code(cfg, masters.get("COA", pd.DataFrame()),
                                           masters.get("LOGIC", pd.DataFrame()))
            out.loc[need, "Account Code"] = _norm(out.loc[need, "Account Name"]).map(by_acct)
            lost = is_lab & out["Account Code"].isna()
            if lost.any():
                names = sorted(set(out.loc[lost, "Account Name"].dropna().astype(str)))
                raise ValueError(
                    f"{cfg.lab_distribution_method} splits by account, but "
                    f"{int(lost.sum())} row(s) name an account with no code: "
                    f"{', '.join(map(repr, names))}. Fill 'Account Code' on those rows."
                )
        # Only Lab Distribution keys on the account; every other method applies
        # to whatever the LOGIC rule routed to it, whatever the row says.
        out.loc[~is_lab, "Account Code"] = pd.NA
        coa = masters.get("COA")
        if coa is not None and len(coa) and "Account Name" in out.columns:
            acct_name = dict(zip(_strip(coa["Code"]), _strip(coa["Account Name"])))
            out.loc[is_lab, "Account Name"] = (out.loc[is_lab, "Account Code"].map(acct_name)
                                               .fillna(out.loc[is_lab, "Account Name"]))
        out = _collapse_duplicates(out)
    return out


def attach_all_codes(cfg: Config, sheets: Dict[str, pd.DataFrame]) -> Dict[str, pd.DataFrame]:
    """:func:`attach_codes` over every basis sheet present in ``sheets``."""
    out = dict(sheets)
    for sheet in DEPT_KEYS:
        if sheet in out and out[sheet] is not None:
            out[sheet] = attach_codes(cfg, sheet, out[sheet], sheets)
    return out


_ALLOC_KEY = ["Distribution", "Account Code", "New Dept Code"]


def _collapse_duplicates(alloc: pd.DataFrame) -> pd.DataFrame:
    """Keep one ALLOCATION row per (method, account, department).

    Keyed on codes, two rows for one key are one statement made twice: the V.05
    workbook lists account 6917 under two spellings of its name with the same
    split, SEP-2026's basis held "MD's Secretary" twice in three methods (each
    copy joined and paid, so those methods summed to 1.0035), and JUL-2026's
    held "Comp., Transf. & Improvement" in FTE - Head Office at both 0% and
    1.4286%. A department is never meant to receive one method twice, so:

    - a 0% copy beside a non-zero one is a roster marker and is dropped;
    - copies that agree are counted once;
    - two different non-zero percentages are a contradiction, and raise.
    """
    key = alloc[_ALLOC_KEY].astype("string").fillna("")
    dup = key.duplicated(keep=False)
    if not dup.any():
        return alloc
    pct = pd.to_numeric(alloc["Percentage"], errors="coerce").fillna(0.0).round(12)
    frame = pd.concat([key, pct.rename("_p")], axis=1)
    paying = frame.groupby(_ALLOC_KEY)["_p"].transform(lambda p: (p != 0).any())
    marker = dup & paying & (pct == 0)
    frame = frame[~marker]
    disagree = frame[frame.duplicated(_ALLOC_KEY, keep=False)].groupby(_ALLOC_KEY)["_p"].nunique()
    disagree = disagree[disagree > 1]
    if len(disagree):
        raise ValueError(
            f"ALLOCATION states {len(disagree)} (method, account, department) key(s) "
            f"twice with different percentages — keep one: "
            f"{[tuple(k) for k in disagree.index[:10]]}"
        )
    repeated = frame.duplicated(_ALLOC_KEY, keep="first")
    dropped = marker | repeated.reindex(alloc.index, fill_value=False)
    logger.warning("ALLOCATION: %d row(s) restate a (method, account, department) "
                   "already listed — counted once: %s", int(dropped.sum()),
                   sorted({tuple(k) for k in key[dropped].itertuples(index=False)})[:10])
    return alloc[~dropped].copy()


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


def _emit_depts(roster: Dict[str, list], method: str, share: pd.Series,
                names: Dict[str, str]) -> list:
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
                       method, ", ".join(f"{d} {names.get(d, '')}".strip() for d in extra))
    return list(listed) + extra


def _rows(method: str, depts: list, share: pd.Series, names: Dict[str, str]) -> list:
    return [{"Distribution": method, "New Dept Code": code,
             "New Dept": names.get(code, code),
             "Percentage": float(share.get(code, 0.0))} for code in depts]


def recompute_fte_factors(cfg: Config, fte: pd.DataFrame, roster: Dict[str, list],
                          names: Dict[str, str] | None = None) -> pd.DataFrame:
    """Return long-form (Distribution, New Dept Code, New Dept, Percentage) per FTE-* method.

    `roster[method]` is the ordered list of receiving departments to emit (taken
    from the current ALLOCATION), so depts with no headcount in scope still
    appear at 0%. Departments with headcount that the roster omits are appended —
    see :func:`_emit_depts`.
    """
    f = fte.copy()
    f["Dept Code"] = _strip(f["Dept Code"])
    f["HC"] = pd.to_numeric(f["HC"], errors="raise")
    names = {**dict(zip(f["Dept Code"], _strip(f.get("Dept", f["Dept Code"])))), **(names or {})}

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
        share = scope.groupby("Dept Code")["HC"].sum()
        total = share.sum()
        share = share / total if total else share
        rows += _rows(method, _emit_depts(roster, method, share, names), share, names)
    return pd.DataFrame(rows, columns=["Distribution", "New Dept Code", "New Dept", "Percentage"])


def recompute_revenue_factors(cfg: Config, rev: pd.DataFrame, roster: Dict[str, list],
                              names: Dict[str, str] | None = None) -> pd.DataFrame:
    """Return long-form (Distribution, New Dept Code, New Dept, Percentage) per Revenue-* method."""
    r = rev.copy()
    r["Dept Code"] = _strip(r["Dept Code"])
    names = {**dict(zip(r["Dept Code"], _strip(r.get("Div", r["Dept Code"])))), **(names or {})}

    rows = []
    for method, col in cfg.rev_method_column.items():
        share = r.groupby("Dept Code")[col].sum()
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
        rows += _rows(method, _emit_depts(roster, method, share, names), share, names)
    return pd.DataFrame(rows, columns=["Distribution", "New Dept Code", "New Dept", "Percentage"])


def _roster_from(alloc: pd.DataFrame, methods) -> Dict[str, list]:
    a = alloc.copy()
    a["Distribution"] = _strip(a["Distribution"])
    a["New Dept Code"] = _strip(a["New Dept Code"])
    out = {}
    for m in methods:
        # Once per department, in roster order: a department listed twice would
        # be emitted, joined and paid twice.
        roster = list(dict.fromkeys(a.loc[a["Distribution"] == m, "New Dept Code"].dropna()))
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
    a["New Dept Code"] = _strip(a["New Dept Code"])
    names = dict(zip(a["New Dept Code"], _strip(a["New Dept"])))

    fte_methods = list(cfg.fte_scopes)
    rev_methods = list(cfg.rev_method_column)
    recomputed_methods = set(fte_methods) | set(rev_methods)

    fte_roster = _roster_from(a, fte_methods)
    rev_roster = _roster_from(a, rev_methods)

    fte_long = recompute_fte_factors(cfg, fte, fte_roster, names)
    rev_long = recompute_revenue_factors(cfg, rev, rev_roster, names)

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
        d["New Dept Code"] = _strip(d["New Dept Code"])
        return d.groupby(["Distribution", "New Dept Code"])["Percentage"].sum()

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
        d["New Dept Code"] = _strip(d["New Dept Code"])
        return d.groupby(["Distribution", "New Dept Code"])["Percentage"].sum()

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
