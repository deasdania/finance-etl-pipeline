"""Tests for the Automated Cost Distribution engine — V.05 behaviour.

Most tests build tiny in-memory sheets so the arithmetic is checkable by hand.
The last one reconciles against the real workbook when it is present.
"""

from __future__ import annotations

import os
from datetime import date

import pandas as pd
import pytest

from cost_distribution import pipeline as P
from dataclasses import replace

from cost_distribution.basis import coa_reporting_conflicts
from cost_distribution.config import Config, OUTPUT_COLUMNS, load_config
from cost_distribution.periods import month_name_id, previous_period

# Two administrative depts (swept) and two revenue depts (receiving).
_ADMIN, _REV = "Administration Indonesia", "Auditing Indonesia"


@pytest.fixture
def cfg():
    return Config(input_path="unused.xlsx")


@pytest.fixture
def sheets():
    """Minimal PC/COA/LOGIC/ALLOCATION/GL covering one direct + one swept line."""
    pc = pd.DataFrame([
        {"Dept Code": "A1", "Dept": "Admin One", "Div": "Admin One", "PC": _ADMIN},
        {"Dept Code": "A2", "Dept": "Admin Two", "Div": "Admin Two", "PC": _ADMIN},
        {"Dept Code": "R1", "Dept": "Rev One", "Div": "Rev One", "PC": _REV},
        {"Dept Code": "R2", "Dept": "Rev Two", "Div": "Rev Two", "PC": _REV},
    ])
    coa = pd.DataFrame([
        {"Code": "6101-00-000", "Account Name": "Salary Expense",
         "Reporting Code": "200", "Reporting Line": "Wages and salaries",
         "Reporting Account": "200 Wages and salaries"},
        {"Code": "7501-00-000", "Account Name": "Allocation Overhead",
         "Reporting Code": "360", "Reporting Line": "Allocation overhead",
         "Reporting Account": "360 Allocation overhead"},
    ])
    logic = pd.DataFrame(columns=["Account Code", "Account Name", "PC", "Distribution", "Code"])
    alloc = pd.DataFrame([
        # Roster spans both admin and revenue depts; the sweep drops the admin half.
        {"Distribution": "FTE - All", "Account Name": None, "New Dept": "Admin One", "Percentage": 0.25},
        {"Distribution": "FTE - All", "Account Name": None, "New Dept": "Admin Two", "Percentage": 0.25},
        {"Distribution": "FTE - All", "Account Name": None, "New Dept": "Rev One", "Percentage": 0.25},
        {"Distribution": "FTE - All", "Account Name": None, "New Dept": "Rev Two", "Percentage": 0.25},
    ])
    gl = pd.DataFrame([
        {"Date": "2026-07-05", "Type": "GJ", "Ref No.": "R-1", "Contact": "x",
         "Description": "d", "Note": None, "Dept": "Admin One", "Project": "N/A",
         "Curr": "IDR", "Debit": 100.0, "Credit": 0.0, "Balance": 100.0,
         "Account Code": "6101-00-000", "Account Name": "Salary Expense"},
        {"Date": "2026-07-06", "Type": "GJ", "Ref No.": "R-2", "Contact": "x",
         "Description": "d", "Note": None, "Dept": "Rev One", "Project": "N/A",
         "Curr": "IDR", "Debit": 50.0, "Credit": 0.0, "Balance": 50.0,
         "Account Code": "6101-00-000", "Account Name": "Salary Expense"},
    ])
    return {"PC": pc, "COA": coa, "LOGIC": logic, "ALLOCATION": alloc, "GL": gl}


def _base(cfg, sheets):
    """Run extract-free: lookups -> resolve -> distribute -> enrich."""
    lk = P.build_lookups(cfg, sheets)
    resolved = P.resolve_rule(cfg, sheets["GL"], lk)
    children, rejects = P.distribute(cfg, resolved, lk)
    return lk, resolved, P.enrich(children, lk), rejects


# The masters the recompute tests resolve their department/account names
# against: every name those tests use, each with its code.
_PC = pd.DataFrame([
    {"Dept Code": c, "Dept": d, "Div": d, "PC": pc}
    for c, d, pc in [("A1", "Admin One", _ADMIN), ("A2", "Admin Two", _ADMIN),
                     ("R1", "Rev One", _REV), ("R2", "Rev Two", _REV),
                     ("R3", "Rev Three", _REV), ("N1", "Newcomer", _REV),
                     ("X1", "Absent Dept", _REV)]])
_COA = pd.DataFrame([
    {"Code": "6101-00-000", "Account Name": "Salary Expense"},
    {"Code": "6201-00-000", "Account Name": "Lab Chemical Material"},
])


def _coded(cfg, alloc=None, fte=None, rev=None):
    """The frames keyed on codes, as every caller of the recompute passes them."""
    from cost_distribution.basis import attach_all_codes
    sheets = {"PC": _PC, "COA": _COA, "LOGIC": pd.DataFrame()}
    for name, frame in (("ALLOCATION", alloc), ("FTE", fte), ("REV", rev)):
        if frame is not None:
            sheets[name] = frame
    return attach_all_codes(cfg, sheets)


def _recompute(cfg, alloc, fte, rev):
    """recompute_allocation over coded frames -> (refreshed, the coded ALLOCATION)."""
    from cost_distribution.basis import recompute_allocation
    s = _coded(cfg, alloc, fte, rev)
    return recompute_allocation(cfg, s["ALLOCATION"], s["FTE"], s["REV"]), s["ALLOCATION"]


# --- period helpers --------------------------------------------------------
@pytest.mark.parametrize("period,expected", [
    ("JUL-2026", "JUN-2026"), ("JAN-2026", "DEC-2025"), ("2026-03", "FEB-2026"),
])
def test_previous_period(period, expected):
    assert previous_period(period) == expected


def test_month_name_id_is_indonesian():
    assert month_name_id("JUN-2026") == "Juni"
    assert month_name_id("DEC-2025") == "Desember"


# --- COA reporting columns -------------------------------------------------
def test_reporting_columns_come_from_coa(cfg, sheets):
    _, resolved, _, _ = _base(cfg, sheets)
    assert set(resolved["Reporting Code"]) == {"200"}
    assert set(resolved["Reporting Account"]) == {"200 Wages and salaries"}
    assert set(resolved["Reporting Account Name"]) == {"Wages and salaries"}


# --- Distribution And Allocation --------------------------------------------
def test_daa_is_the_allocation_method_and_nothing_else(cfg, sheets):
    """The column mirrors basis_allocation.distribution, verbatim.

    It used to append " / <receiving dept>", which restated a column already on
    the row and made the value impossible to join back to the basis table.
    """
    sheets["LOGIC"] = pd.DataFrame([{
        "Account Code": "6101-00-000", "Account Name": "Salary Expense",
        "PC": _ADMIN, "Distribution": "FTE - All", "Code": None,
    }])
    _, _, base, _ = _base(cfg, sheets)

    dist = base[base[P._METHOD].notna()]
    assert len(dist), "expected the LOGIC rule to distribute the admin line"
    assert set(dist["Distribution And Allocation"]) == {"FTE - All"}
    # Joinable straight back to the basis it came from.
    assert set(dist["Distribution And Allocation"]) <= set(sheets["ALLOCATION"]["Distribution"])
    # More than one receiving dept, all carrying the same unqualified label.
    assert dist["New Dept"].nunique() > 1


def test_daa_is_blank_for_a_direct_charge(cfg, sheets):
    """No rule, no method, nothing to name."""
    _, _, base, _ = _base(cfg, sheets)
    direct = base[base[P._METHOD].isna()]
    assert len(direct)
    assert direct["Distribution And Allocation"].isna().all()


def test_reporting_columns_fall_back_when_coa_lacks_them(cfg, sheets):
    """A V.04-shaped COA (no Reporting Code/Account) must still resolve."""
    sheets["COA"] = sheets["COA"].drop(columns=["Reporting Code", "Reporting Account"])
    _, resolved, _, _ = _base(cfg, sheets)
    assert resolved["Reporting Code"].isna().all()
    # Label degrades to the reporting line alone rather than blowing up.
    assert set(resolved["Reporting Account"]) == {"Wages and salaries"}



# --- COA vs the reporting-line master --------------------------------------
def _coa_rl():
    """One account on a real reporting line, plus the RL master behind it."""
    coa = pd.DataFrame([{
        "Code": "5100-00-000", "Account Name": "Internal services charges",
        "Reporting Code": "110",
        "Reporting Line": "Internal services charges (productive hours)",
        "Reporting Account": "110 Internal services charges (productive hours)",
    }])
    rl = pd.DataFrame([
        {"Reporting Line": "002", "reporting_line_name": "Sales revenues third parties outside Germany"},
        {"Reporting Line": "110", "reporting_line_name": "Internal services charges (productive hours)"},
    ])
    return coa, rl


def test_coa_consistent_with_the_reporting_line_master():
    coa, rl = _coa_rl()
    assert coa_reporting_conflicts(coa, rl).empty


def test_coa_renumbered_to_a_new_line_but_left_on_the_old_code():
    """5100 moved from revenue to cost of sales carrying the revenue line's code.

    The name was updated and the code and label were not — the exact half-made
    change this check exists to catch, and the label is what the output reports
    the account under.
    """
    coa, rl = _coa_rl()
    coa.loc[0, "Reporting Code"] = "002"
    coa.loc[0, "Reporting Account"] = "002 Sales revenues third parties outside Germany"

    conflicts = coa_reporting_conflicts(coa, rl)
    assert set(conflicts["conflict"]) == {"label", "name"}
    assert set(conflicts["Code"]) == {"5100-00-000"}
    expected_name = conflicts.loc[conflicts["conflict"] == "name", "expected"].iloc[0]
    assert expected_name == "Sales revenues third parties outside Germany"


def test_coa_reporting_code_absent_from_the_master_is_flagged():
    coa, rl = _coa_rl()
    coa.loc[0, "Reporting Code"] = "999"
    coa.loc[0, "Reporting Account"] = "999 Internal services charges (productive hours)"
    assert list(coa_reporting_conflicts(coa, rl)["conflict"]) == ["unknown_code"]


def test_coa_line_name_differing_only_in_case_is_not_a_conflict():
    """COA and RL are hand-maintained and disagree on capitalisation."""
    coa, rl = _coa_rl()
    coa.loc[0, "Reporting Line"] = "Internal Services Charges (Productive Hours)"
    coa.loc[0, "Reporting Account"] = "110 Internal Services Charges (Productive Hours)"
    assert coa_reporting_conflicts(coa, rl).empty


def test_coa_without_the_rl_master_still_checks_its_own_label():
    """RL is reference-only; its absence must not silence the label check."""
    coa, _ = _coa_rl()
    coa.loc[0, "Reporting Account"] = "002 Sales revenues third parties outside Germany"
    empty_rl = pd.DataFrame(columns=["Reporting Line", "reporting_line_name"])
    assert list(coa_reporting_conflicts(coa, empty_rl)["conflict"]) == ["label"]


# --- overhead weights ------------------------------------------------------
def test_overhead_weights_exclude_swept_depts_and_renormalise(cfg, sheets):
    lk = P.build_lookups(cfg, sheets)
    w = P.overhead_weights(cfg, lk)
    assert set(w.index) == {"R1", "R2"}                 # admin depts dropped
    assert w.to_dict() == {"R1": 0.5, "R2": 0.5}        # 0.25/0.5 renormalised
    assert w.sum() == pytest.approx(1.0)


def test_overhead_weights_absorb_rounding_residual(cfg, sheets):
    """Three equal receivers round to 0.3333 each; the 0.0001 gap must be closed."""
    sheets["PC"] = pd.concat([sheets["PC"], pd.DataFrame([
        {"Dept Code": "R3", "Dept": "Rev Three", "Div": "Rev Three", "PC": _REV}])],
        ignore_index=True)
    sheets["ALLOCATION"] = pd.DataFrame([
        {"Distribution": "FTE - All", "Account Name": None, "New Dept": d, "Percentage": 1 / 3}
        for d in ("Rev One", "Rev Two", "Rev Three")])
    lk = P.build_lookups(cfg, sheets)
    w = P.overhead_weights(cfg, lk)
    assert w.sum() == pytest.approx(1.0, abs=1e-12)
    assert sorted(w.round(4)) == [0.3333, 0.3333, 0.3334]


def test_overhead_weights_missing_basis_method_raises(cfg, sheets):
    sheets["ALLOCATION"] = sheets["ALLOCATION"].iloc[0:0]
    lk = P.build_lookups(cfg, sheets)
    with pytest.raises(ValueError, match="FTE - All"):
        P.overhead_weights(cfg, lk)


# --- overhead sweep --------------------------------------------------------
def test_sweep_reverses_admin_cost_and_charges_receivers(cfg, sheets):
    lk, _, base, _ = _base(cfg, sheets)
    oh = P.sweep_overhead(cfg, base, lk)

    assert len(oh) == 3                                  # 1 reversal + 2 receivers
    assert oh["Allocation"].sum() == pytest.approx(0.0)  # zero-sum

    rev = oh[oh["Percentage"] == 1.0]
    assert rev["New Dept"].tolist() == ["Admin One"]
    assert rev["Allocation"].iloc[0] == pytest.approx(-100.0)   # the whole admin cost
    assert rev["Credit"].iloc[0] == pytest.approx(100.0)
    assert rev["Debit"].iloc[0] == pytest.approx(0.0)

    recv = oh[oh["Percentage"] != 1.0].set_index("New Dept")
    assert recv["Allocation"].to_dict() == {"Rev One": 50.0, "Rev Two": 50.0}
    assert (recv["Amount"] == 100.0).all()               # every receiver carries the pool


def test_sweep_metadata_matches_the_workbook_convention(cfg, sheets):
    lk, _, base, _ = _base(cfg, sheets)
    oh = P.sweep_overhead(cfg, base, lk)
    row = oh.iloc[0]
    assert row["Code"] == cfg.overhead_account_code
    assert row["Account"] == "7501-00-000 Allocation Overhead"
    assert row["Reporting Code"] == "360"                # from COA, not the legacy 660
    assert row["Description"] == "Allocation Overhead 0726"
    assert str(row["Date"]) == "2026-07-01"              # anchored at the 1st
    assert pd.isna(row[P._GL_ID])                        # derived, not a GL line
    # Receiving depts get their Div/PC from the master, like any other row.
    assert set(oh["PC"]) == {_ADMIN, _REV}


def test_sweep_label_names_the_split_it_actually_uses(cfg, sheets):
    """The sweep is labelled for the receiving profit centres, not for the
    ALLOCATION method it starts from.

    Its weights are `overhead_basis_method`'s roster with every swept PC removed
    and the rest renormalised — a different split from the one that method
    stores, so naming it after that method would describe a split the block does
    not use. Not the month either: `period` and `Date` already carry that.
    """
    lk, _, base, _ = _base(cfg, sheets)
    oh = P.sweep_overhead(cfg, base, lk)
    assert set(oh["Distribution And Allocation"]) == {cfg.overhead_label}
    assert cfg.overhead_label != cfg.overhead_basis_method


def test_the_sweep_never_charges_back_to_a_swept_department(cfg, sheets):
    """What makes the label true: no `overhead_sweep_pc` department receives."""
    lk, _, base, _ = _base(cfg, sheets)
    oh = P.sweep_overhead(cfg, base, lk)
    receiving = oh[oh["Percentage"] != 1]
    assert len(receiving)
    assert cfg.overhead_sweep_pc not in set(receiving["PC"])


def test_sweep_disabled_returns_nothing(cfg, sheets):
    lk, _, base, _ = _base(cfg, sheets)
    off = Config(input_path=cfg.input_path, overhead_enabled=False)
    assert len(P.sweep_overhead(off, base, lk)) == 0


def test_sweep_skips_period_with_no_admin_cost(cfg, sheets):
    """GL touching only revenue depts leaves nothing to sweep."""
    sheets["GL"] = sheets["GL"].iloc[[1]].reset_index(drop=True)
    lk, _, base, _ = _base(cfg, sheets)
    assert len(P.sweep_overhead(cfg, base, lk)) == 0


def test_validate_accepts_the_zero_sum_sweep(cfg, sheets):
    lk, resolved, base, rejects = _base(cfg, sheets)
    oh = P.sweep_overhead(cfg, base, lk)
    recon = P.validate(cfg, resolved, base, rejects, lk, oh)
    assert recon.ok
    assert recon.n_overhead == 3
    assert recon.overhead_pool == pytest.approx(100.0)
    assert recon.allocated_total == pytest.approx(recon.source_total)
    assert recon.n_output_rows == len(base) + 3


def test_validate_rejects_a_sweep_that_moves_the_total(cfg, sheets):
    lk, resolved, base, rejects = _base(cfg, sheets)
    oh = P.sweep_overhead(cfg, base, lk)
    oh.loc[oh.index[0], "Allocation"] += 1.0          # break the zero-sum property
    with pytest.raises(ValueError, match="not zero-sum"):
        P.validate(cfg, resolved, base, rejects, lk, oh)


# --- a swept department that nets negative ---------------------------------
def _with_credited_admin_dept(sheets):
    """Admin Two carries only an internal service charge credited to it.

    5100 is cost of sales, so the credit is a cost *reduction*: Amount -40. That
    takes the department's whole balance negative, which is what the sweep has to
    cope with — its reversal row comes out positive.
    """
    sheets["COA"] = pd.concat([sheets["COA"], pd.DataFrame([
        {"Code": "5100-00-000", "Account Name": "Internal services charges",
         "Reporting Code": "110",
         "Reporting Line": "Internal services charges (productive hours)",
         "Reporting Account": "110 Internal services charges (productive hours)"},
    ])], ignore_index=True)
    sheets["GL"] = pd.concat([sheets["GL"], pd.DataFrame([
        {"Date": "2026-07-07", "Type": "GJ", "Ref No.": "R-3", "Contact": "x",
         "Description": "d", "Note": None, "Dept": "Admin Two", "Project": "N/A",
         "Curr": "IDR", "Debit": 0.0, "Credit": 40.0, "Balance": -40.0,
         "Account Code": "5100-00-000", "Account Name": "Internal services charges"},
    ])], ignore_index=True)
    return sheets


def test_credit_to_a_swept_dept_reduces_the_pool(cfg, sheets):
    """A cost reduction in an administrative dept lowers what is charged out."""
    lk, _, base, _ = _base(cfg, _with_credited_admin_dept(sheets))
    oh = P.sweep_overhead(cfg, base, lk)

    assert oh["Allocation"].sum() == pytest.approx(0.0)   # still zero-sum

    rev = oh[oh["Percentage"] == 1.0].set_index("New Dept")["Allocation"]
    # Admin One's cost is reversed out; Admin Two's credit is reversed back in.
    assert rev.to_dict() == pytest.approx({"Admin One": -100.0, "Admin Two": 40.0})

    recv = oh[oh["Percentage"] != 1.0].set_index("New Dept")
    # 100 of cost less the 40 credited = 60 charged out, not 100.
    assert recv["Allocation"].to_dict() == pytest.approx({"Rev One": 30.0, "Rev Two": 30.0})
    assert (recv["Amount"] == 60.0).all()


def test_pool_is_the_charged_out_side_not_the_negative_rows(cfg, sheets):
    """The reported pool must not skip a swept dept whose reversal is positive.

    Counting "the negative rows" reads Admin Two's +40 reversal as if it were a
    charge-out and reports 100 — the pool before its credit.
    """
    lk, resolved, base, rejects = _base(cfg, _with_credited_admin_dept(sheets))
    oh = P.sweep_overhead(cfg, base, lk)
    recon = P.validate(cfg, resolved, base, rejects, lk, oh)

    assert recon.ok
    assert recon.overhead_pool == pytest.approx(60.0)
    assert recon.overhead_pool == pytest.approx(
        float(oh.loc[oh["Percentage"] != 1.0, "Allocation"].sum()))


# --- output contract -------------------------------------------------------
def test_final_frame_uses_the_workbook_headers(cfg, sheets):
    _, _, base, _ = _base(cfg, sheets)
    final = P._final_frame(base)
    assert len(final.columns) == len(OUTPUT_COLUMNS) == 22
    assert list(final.columns)[:1] == ["date"]                    # not "Date"
    assert "Dept_div" in final.columns and "Div" not in final.columns
    assert list(final.columns).index("Reporting Code") == 9
    assert list(final.columns).index("Reporting Account") == 11


# --- basis map: which method derives from which source ---------------------
def test_basis_map_covers_every_method_exactly_once(cfg):
    """FTE-driven and REV-driven maps must not overlap; the rest are Fixed."""
    fte, rev = set(cfg.fte_scopes), set(cfg.rev_method_column)
    assert not (fte & rev)
    assert fte == {"FTE - All", "FTE - Head Office", "FTE - Laboratory",
                   "FTE - Surabaya", "FTE - Medan",
                   "Head Office : Tower G", "Head Office : Tower B"}
    assert rev == {"Revenue HO", "Revenue", "Revenue - System Certification Services"}


def test_basis_of_labels_every_method(cfg):
    from cost_distribution.basis import basis_of
    assert basis_of(cfg, "FTE - Laboratory") == "basis_fte"
    assert basis_of(cfg, "Head Office : Tower B") == "basis_fte"
    assert basis_of(cfg, "Revenue HO") == "basis_rev"
    assert basis_of(cfg, "Revenue - System Certification Services") == "basis_rev"
    assert basis_of(cfg, "Lab Distribution") == "Fixed"
    assert basis_of(cfg, "PE Product Distribution") == "Fixed"
    # Unknown / renamed methods fall back to Fixed rather than blowing up.
    assert basis_of(cfg, "Something New") == "Fixed"


def test_recompute_stamps_the_basis_column(cfg, sheets):
    sheets["ALLOCATION"] = pd.concat([sheets["ALLOCATION"], pd.DataFrame([
        {"Distribution": "Lab Distribution", "Account Name": "Lab Chemical Material",
         "New Dept": "Rev One", "Percentage": 1.0}])], ignore_index=True)
    fte = pd.DataFrame([{"HC": 1, "Dept": "Rev One", "Location": "Head Office",
                         "Location Detail": "Head Office : Tower G"}])
    rev = pd.DataFrame([{"Div": "Rev One", "Percentage HO": 1.0,
                         "Percentage Certification Services": 1.0, "Percentage All": 1.0}])
    out, _ = _recompute(cfg, sheets["ALLOCATION"], fte, rev)
    labels = dict(zip(out["Distribution"], out["Basis"]))
    assert labels["FTE - All"] == "basis_fte"
    assert labels["Lab Distribution"] == "Fixed"
    assert out["Basis"].notna().all()


def test_tower_scopes_use_location_detail(cfg):
    """`Location` only reaches "Head Office" — the towers need the detail column."""
    for method in ("Head Office : Tower G", "Head Office : Tower B"):
        column, token = cfg.fte_scopes[method]
        assert column == "Location Detail"
        assert token == method


def test_fte_factors_are_headcount_share_within_scope(cfg):
    fte = pd.DataFrame([
        {"HC": 3, "Dept Code": "R1", "Dept": "Rev One", "Location": "Head Office",
         "Location Detail": "Head Office : Tower G"},
        {"HC": 1, "Dept Code": "R2", "Dept": "Rev Two", "Location": "Head Office",
         "Location Detail": "Head Office : Tower G"},
        {"HC": 9, "Dept Code": "R2", "Dept": "Rev Two", "Location": "Laboratory",
         "Location Detail": "Laboratory"},          # out of the Tower G scope
    ])
    from cost_distribution.basis import recompute_fte_factors
    roster = {"Head Office : Tower G": ["R1", "R2", "X1"]}
    out = recompute_fte_factors(cfg, fte, roster, {"X1": "Absent Dept"})
    got = dict(zip(out["New Dept Code"], out["Percentage"]))
    assert got == {"R1": 0.75, "R2": 0.25, "X1": 0.0}
    assert list(out["New Dept"].unique()) == ["Rev One", "Rev Two", "Absent Dept"]


def test_headcount_is_shared_by_code_whatever_the_name_says(cfg):
    """Two spellings of one department are one department.

    OCT-2026's register still called D0042 "Corporate Services" for some heads
    after the 2026-10-01 rename to "General Affair"; keyed on the name, that was
    two receivers splitting one department's share.
    """
    fte = pd.DataFrame([
        {"HC": 1, "Dept Code": "R1", "Dept": "Rev One", "Location": "Head Office",
         "Location Detail": "x"},
        {"HC": 1, "Dept Code": "R1", "Dept": "Rev One (former name)",
         "Location": "Head Office", "Location Detail": "x"},
        {"HC": 2, "Dept Code": "R2", "Dept": "Rev Two", "Location": "Head Office",
         "Location Detail": "x"},
    ])
    from cost_distribution.basis import recompute_fte_factors
    out = recompute_fte_factors(cfg, fte, {}).query("Distribution == 'FTE - All'")
    assert dict(zip(out["New Dept Code"], out["Percentage"])) == {"R1": 0.5, "R2": 0.5}


def test_fte_scope_on_missing_column_raises(cfg):
    fte = pd.DataFrame([{"HC": 1, "Dept Code": "R1", "Dept": "Rev One",
                         "Location": "Head Office"}])
    from cost_distribution.basis import recompute_fte_factors
    with pytest.raises(ValueError, match="Location Detail"):
        recompute_fte_factors(cfg, fte, {"Head Office : Tower G": ["R1"]})


def _fte_rev(cfg, sheets, headcount):
    """FTE register with `headcount` employees in Rev One, 1 in Rev Two."""
    fte = pd.DataFrame(
        [{"HC": 1, "Dept": "Rev One", "Location": "Head Office",
          "Location Detail": "Head Office"}] * headcount
        + [{"HC": 1, "Dept": "Rev Two", "Location": "Head Office",
            "Location Detail": "Head Office"}])
    rev = pd.DataFrame([
        {"Div": "Rev One", "Percentage HO": 0.5,
         "Percentage Certification Services": 0.5, "Percentage All": 0.5},
        {"Div": "Rev Two", "Percentage HO": 0.5,
         "Percentage Certification Services": 0.5, "Percentage All": 0.5}])
    return fte, rev


def test_drift_report_flags_a_stale_method(cfg, sheets):
    """Editing the FTE register must show up as drift until ALLOCATION is rebuilt."""
    from cost_distribution.basis import recompute_allocation, drift_by_method
    # ALLOCATION stored on a 1:1 split...
    sheets["ALLOCATION"] = pd.DataFrame([
        {"Distribution": "FTE - All", "Account Name": None, "New Dept": "Rev One", "Percentage": 0.5},
        {"Distribution": "FTE - All", "Account Name": None, "New Dept": "Rev Two", "Percentage": 0.5},
    ])
    # ...while the register now says 3:1.
    fte, rev = _fte_rev(cfg, sheets, headcount=3)
    refreshed, stored = _recompute(cfg, sheets["ALLOCATION"], fte, rev)
    report = drift_by_method(cfg, refreshed, stored).set_index("method")

    assert not report.loc["FTE - All", "in_sync"]
    assert report.loc["FTE - All", "max_drift"] == pytest.approx(0.25)   # 0.5 vs 0.75
    assert report.loc["FTE - All", "basis"] == "basis_fte"


def test_drift_report_is_clean_once_rebuilt(cfg, sheets):
    from cost_distribution.basis import recompute_allocation, drift_by_method
    sheets["ALLOCATION"] = pd.DataFrame([
        {"Distribution": "FTE - All", "Account Name": None, "New Dept": "Rev One", "Percentage": 0.5},
        {"Distribution": "FTE - All", "Account Name": None, "New Dept": "Rev Two", "Percentage": 0.5},
    ])
    fte, rev = _fte_rev(cfg, sheets, headcount=3)
    rebuilt, _ = _recompute(cfg, sheets["ALLOCATION"], fte, rev)
    # Comparing the rebuilt basis against itself is what "in sync" means.
    report = drift_by_method(cfg, rebuilt, rebuilt).set_index("method")
    assert report["in_sync"].all()
    assert report.loc["FTE - All", "sum_stored"] == pytest.approx(1.0)


def test_fixed_methods_never_drift(cfg, sheets):
    """A hand-maintained split must pass through the recompute untouched."""
    from cost_distribution.basis import recompute_allocation, drift_by_method
    sheets["ALLOCATION"] = pd.concat([sheets["ALLOCATION"], pd.DataFrame([
        {"Distribution": "Corporate Services", "Account Name": None,
         "New Dept": "Rev One", "Percentage": 1.0}])], ignore_index=True)
    fte, rev = _fte_rev(cfg, sheets, headcount=3)
    refreshed, stored = _recompute(cfg, sheets["ALLOCATION"], fte, rev)
    report = drift_by_method(cfg, refreshed, stored).set_index("method")
    assert report.loc["Corporate Services", "basis"] == "Fixed"
    assert report.loc["Corporate Services", "max_drift"] == 0.0


@pytest.mark.skipif(not os.path.exists(load_config().input_path),
                    reason="V.05 workbook not present")
def test_recompute_reproduces_the_workbook_allocation():
    """Every derived method must rebuild from FTE/REV to the workbook's factors."""
    from cost_distribution.basis import attach_all_codes, recompute_allocation, verify_against
    cfg = load_config()
    xl = pd.ExcelFile(cfg.input_path, engine="openpyxl")
    s = attach_all_codes(cfg, {n: xl.parse(n) for n in
                               ("PC", "COA", "LOGIC", "ALLOCATION", "FTE", "REV")})
    alloc, fte, rev = s["ALLOCATION"], s["FTE"], s["REV"]
    refreshed = recompute_allocation(cfg, alloc, fte, rev)
    assert verify_against(cfg, refreshed, alloc) == pytest.approx(0.0, abs=1e-9)
    assert len(refreshed) == len(alloc)
    # Fixed methods survive untouched.
    fixed = refreshed[~refreshed["Distribution"].isin(
        set(cfg.fte_scopes) | set(cfg.rev_method_column))]
    assert set(fixed["Distribution"]) == {
        "Lab Distribution", "Corporate Services",
        "Surabaya Distribution", "PE Product Distribution"}


# --- GL sourced from accounting.gl -----------------------------------------
@pytest.fixture
def accounting_engine():
    """In-memory stand-in for the accounting DB's ``gl`` table."""
    import sqlalchemy as sa
    engine = sa.create_engine("sqlite:///:memory:")
    md = sa.MetaData()
    gl = sa.Table(
        "gl", md,
        sa.Column("date", sa.Date), sa.Column("type", sa.String(50)),
        sa.Column("ref_no", sa.String(100)), sa.Column("contact", sa.String(200)),
        sa.Column("description", sa.Text), sa.Column("note", sa.Text),
        sa.Column("department", sa.String(200)), sa.Column("dept_code", sa.String(50)),
        sa.Column("project", sa.String(200)),
        sa.Column("currency", sa.String(10)),
        sa.Column("debit", sa.Numeric(28, 12)), sa.Column("credit", sa.Numeric(28, 12)),
        sa.Column("coa_code", sa.String(50)), sa.Column("coa_name", sa.String(200)),
        sa.Column("reporting", sa.String(50)), sa.Column("status", sa.String(20)),
    )
    dept = sa.Table(
        "department", md,
        sa.Column("dept_code", sa.String(50), primary_key=True),
        sa.Column("dept_name", sa.String(200)),
    )
    md.create_all(engine)
    with engine.begin() as conn:
        # The master is what names a department; the callback's own name is not
        # trusted, so the importer resolves through this table.
        conn.execute(dept.insert(), [
            {"dept_code": "R1", "dept_name": "Rev One"},
            {"dept_code": "R2", "dept_name": "Rev Two"},
            {"dept_code": "A1", "dept_name": "Admin One"},
        ])

    def row(**kw):
        base = dict(date=date(2026, 7, 5), type="GJ", ref_no="R-1", contact="c",
                    description="d", note=None, department="Rev One",
                    dept_code="R1", project="N/A",
                    currency="IDR", debit=100.0, credit=0.0, coa_code="6101-00-000",
                    coa_name="Salary Expense", reporting="Profit & Loss",
                    status="approved")
        base.update(kw)
        return base

    with engine.begin() as conn:
        conn.execute(gl.insert(), [
            row(),                                                   # kept
            row(debit=50.0, coa_code="5220-10-000", coa_name="Product Testing"),  # kept
            row(debit=7.0, coa_code="7501-00-000", coa_name="Allocation Overhead"),  # kept
            row(debit=999.0, coa_code="1112-11-000", coa_name="HSBC",
                reporting="Balance Sheet"),                          # dropped: not P&L
            row(debit=0.0, credit=888.0, coa_code="4111-10-000",
                coa_name="Certificate"),                             # kept: revenue
            row(debit=777.0, coa_code="9104-00-000", coa_name="Forex Loss"),      # dropped: 9xxx
            row(debit=666.0, status="draft"),                        # dropped: status
            row(debit=11.0, department="CERTIFICATION SERVICES"),    # kept + dept renamed
            row(debit=13.0, coa_code="6918-00-000",
                coa_name="Internal Events, Meeting and Briefing"),   # kept + account renamed
            row(date=date(2026, 8, 3), debit=555.0),                 # dropped: other month
        ])
    yield engine
    engine.dispose()


@pytest.fixture
def cost_engine():
    import sqlalchemy as sa
    from models.cost_distribution import CostDistributionBase
    engine = sa.create_engine("sqlite:///:memory:")
    CostDistributionBase.metadata.create_all(engine)
    yield engine
    engine.dispose()


def test_import_gl_from_accounting_keeps_the_pl_base(cfg, accounting_engine, cost_engine):
    from load.cost_distribution_gl import import_gl_from_accounting
    rep = import_gl_from_accounting(cfg, "JUL-2026", cost_engine, accounting_engine)

    assert rep["imported"] == 6                     # 4 cost + 1 dept-renamed + 1 revenue
    assert rep["cost"] == pytest.approx(100 + 50 + 7 + 11 + 13)
    assert rep["revenue"] == pytest.approx(888)     # reported apart from cost, not netted
    assert rep["source_rows"] == 9                  # August row is outside the period query
    # The alias map no longer fires: the department master resolves the name
    # from the code before any alias would apply.
    assert rep["dept_renamed"] == 0
    assert rep["account_renamed"] == 1

    ex = rep["excluded"]
    assert ex["not_profit_and_loss"][0] == 1        # balance sheet
    assert ex["status_not_allowed"][0] == 1         # draft
    assert ex["outside_cost_accounts"][0] == 1      # 9xxx forex loss only


def test_import_gl_from_accounting_canonicalises_names(cfg, accounting_engine, cost_engine):
    from load.cost_distribution_gl import import_gl_from_accounting, read_gl_from_db
    import_gl_from_accounting(cfg, "JUL-2026", cost_engine, accounting_engine)
    gl = read_gl_from_db("JUL-2026", cost_engine)

    # The department master names the row, keyed on its code — the callback's
    # own department name is not trusted, because Zahir keeps sending the
    # pre-rename one.
    assert "CERTIFICATION SERVICES" not in set(gl["Dept"])
    assert set(gl["Dept"]) == {"Rev One"}
    assert "Internal Events, Meeting and Briefing" not in set(gl["Account Name"])
    assert "Internal Events" in set(gl["Account Name"])
    # Balance restates the signed amount, the shape the pipeline expects.
    assert (gl["Balance"] == gl["Debit"] - gl["Credit"]).all()


def test_import_gl_from_accounting_replaces_the_period(cfg, accounting_engine, cost_engine):
    """Re-importing must not accumulate duplicate rows."""
    from load.cost_distribution_gl import import_gl_from_accounting
    first = import_gl_from_accounting(cfg, "JUL-2026", cost_engine, accounting_engine)
    again = import_gl_from_accounting(cfg, "JUL-2026", cost_engine, accounting_engine)
    assert first["imported"] == again["imported"]
    from sqlalchemy import text as _t
    with cost_engine.connect() as c:
        assert c.execute(_t("SELECT COUNT(*) FROM gl_entry")).scalar() == again["imported"]


def test_import_gl_from_accounting_empty_period_raises(cfg, accounting_engine, cost_engine):
    from load.cost_distribution_gl import import_gl_from_accounting
    with pytest.raises(ValueError, match="no rows"):
        import_gl_from_accounting(cfg, "JAN-2026", cost_engine, accounting_engine)


# --- automatic created_at / updated_at -------------------------------------
_STAMPED_TABLES = ["basis_pc", "basis_coa", "basis_logic", "basis_rl",
                   "basis_allocation", "basis_fte", "basis_rev", "gl_entry"]


def test_stamp_columns_are_not_null_with_a_server_default(cost_engine):
    """Every basis table must be able to stamp itself, without the caller's help."""
    from sqlalchemy import inspect
    insp = inspect(cost_engine)
    for table in _STAMPED_TABLES:
        cols = {c["name"]: c for c in insp.get_columns(table)}
        for name in ("created_at", "updated_at"):
            assert name in cols, f"{table}.{name} missing"
            assert not cols[name]["nullable"], f"{table}.{name} should be NOT NULL"
            assert cols[name]["default"] is not None, f"{table}.{name} needs a server default"


def test_insert_without_stamps_is_filled_by_the_database(cost_engine):
    """A hand-written INSERT that omits the stamps must still get them."""
    from sqlalchemy import text as _t
    with cost_engine.begin() as c:
        c.execute(_t("INSERT INTO basis_pc (dept_code, dept, div, pc) "
                     "VALUES ('ZZ9', 'Test', 'Test', 'Test')"))
        row = c.execute(_t("SELECT created_at, updated_at FROM basis_pc "
                           "WHERE dept_code='ZZ9'")).first()
    assert row[0] is not None and row[1] is not None


def test_orm_update_restamps_updated_at(cost_engine):
    """On backends without the trigger, the ORM's onupdate still moves the stamp."""
    from sqlalchemy.orm import sessionmaker
    from models.cost_distribution import BasisPC
    from datetime import datetime, timedelta
    Session = sessionmaker(bind=cost_engine, future=True)
    old = datetime(2020, 1, 1)
    with Session() as s:
        s.add(BasisPC(dept_code="ZZ8", dept="T", div="T", pc="T",
                      created_at=old, updated_at=old))
        s.commit()
        row = s.query(BasisPC).filter_by(dept_code="ZZ8").one()
        row.div = "changed"
        s.commit()
        s.refresh(row)
        assert row.updated_at > old
        assert row.created_at == old        # creation time is never rewritten
        assert datetime.utcnow() - row.updated_at < timedelta(minutes=5)


# --- period lock -----------------------------------------------------------
def _snapshot(cfg, cost_engine, period=None):
    """Minimal APR-2026 output + recon, loaded through the real DB path."""
    from load.cost_distribution_db import load_to_db
    out = pd.DataFrame([{
        "Date": date(2026, 4, 3), "Code": "6101-00-000", "Account Name": "Salary",
        "Dept": "Rev One", "New Dept": "Rev One", "Div": "Rev One", "PC": "X",
        "Debit": 10.0, "Credit": 0.0, "Amount": 10.0, "Percentage": 1.0,
        "Allocation": 10.0, "period": "APR-2026", "gl_line_id": 0, "_method": None,
    }])
    recon = P.Recon(source_total=10.0, allocated_total=10.0, variance=0.0,
                    n_gl_lines=1, n_output_rows=1, n_direct=1, n_distributed=0,
                    n_rejects=0, n_overhead=0, overhead_pool=0.0, ok=True)
    return load_to_db(out, recon, cfg, engine=cost_engine, period=period)


def test_snapshot_load_refuses_a_closed_period_even_without_period_arg(cfg, cost_engine):
    """The lock must gate on the months written, not on the --period argument.

    Invoked with period=None the caller-level check sees nothing to check, so
    the guard has to live where the rows are known.
    """
    from load.cost_distribution_period import close_period, PeriodClosedError
    from sqlalchemy import text as _t
    close_period(cost_engine, "APR-2026")

    with pytest.raises(PeriodClosedError, match="2026-04-01"):
        _snapshot(cfg, cost_engine, period=None)

    # Nothing partially written — the whole load rolls back.
    with cost_engine.connect() as c:
        assert c.execute(_t("SELECT COUNT(*) FROM distribution")).scalar() == 0
        assert c.execute(_t("SELECT COUNT(*) FROM distribution_run")).scalar() == 0


def test_snapshot_load_allows_an_open_period(cfg, cost_engine):
    from sqlalchemy import text as _t
    assert _snapshot(cfg, cost_engine, period="APR-2026")
    with cost_engine.connect() as c:
        assert c.execute(_t("SELECT COUNT(*) FROM distribution")).scalar() == 1


def test_reopening_restores_writability(cfg, cost_engine):
    from load.cost_distribution_period import close_period, reopen_period, PeriodClosedError
    close_period(cost_engine, "APR-2026")
    with pytest.raises(PeriodClosedError):
        _snapshot(cfg, cost_engine, period=None)
    assert reopen_period(cost_engine, "APR-2026") is True
    assert _snapshot(cfg, cost_engine, period=None)


# --- reconciliation against the real workbook ------------------------------
@pytest.mark.skipif(not os.path.exists(load_config().input_path),
                    reason="V.05 workbook not present")
def test_reconciles_to_the_v05_workbook():
    """Full run must reproduce the workbook's Distribution sheet, to the cent."""
    # The workbook books its revenue block as a positive debit, so the
    # credit-balance rule (a later policy) is switched off to compare like
    # with like — this test is about the engine, not the sign convention.
    cfg = replace(load_config(), credit_balance_prefixes=())
    # The workbook predates the sales distribution, and the comparison is the
    # engine's alone — no database to read revenue attribution from.
    out, rejects, recon = P.run(cfg, dry_run=True, period="JUL-2026",
                                sales_attribution=False)
    wb = pd.read_excel(cfg.input_path, cfg.sheet_distribution)
    wb = wb[wb["date"].notna()]

    assert recon.ok and not len(rejects)
    assert list(P._final_frame(out).columns) == list(wb.columns)
    assert round(float(out["Allocation"].sum()), 2) == round(float(wb["Allocation"].sum()), 2)

    # The workbook keeps a row for every receiving department whether or not it
    # got anything; the engine leaves the empty ones out (see
    # drop_empty_allocations). Parity is therefore on the rows that carry money,
    # plus the lines the engine protects: 10 GL lines allocate nothing at all,
    # and their single empty row is kept so the line still appears in the
    # snapshot rather than vanishing from it.
    wb_paying = wb[wb["Allocation"].round(2) != 0]
    assert len(wb) == 3047 and len(wb_paying) == 2402
    kept_empty = out[out["Allocation"].round(2) == 0]
    assert len(kept_empty) == 10
    assert kept_empty[P._GL_ID].nunique() == 10, "each is a line with nothing else"
    assert len(out) == len(wb_paying) + len(kept_empty)

    # The overhead block: same pool, still zero-sum.
    oh = out[out[P._GL_ID].isna()]
    assert recon.overhead_pool == pytest.approx(4019660640.52, abs=0.01)
    assert float(oh["Allocation"].sum()) == pytest.approx(0.0, abs=0.01)
    # Every (line, receiving dept) figure agrees with the workbook.
    def by_dept(df, col):
        return df.groupby(df[col].astype(str).str.strip())["Allocation"].sum().round(2)
    ours, theirs = by_dept(out, "New Dept"), by_dept(wb, "New Dept")
    assert ours.index.equals(theirs.index)
    assert (ours - theirs).abs().max() < 0.01


# --- revenue alongside cost ------------------------------------------------
def _with_revenue(sheets):
    """Add a revenue account and a revenue GL line to the fixture."""
    sheets["COA"] = pd.concat([sheets["COA"], pd.DataFrame([
        {"Code": "4125-10-000", "Account Name": "CTS Lab", "Reporting Code": "002",
         "Reporting Line": "Sales revenues", "Reporting Account": "002 Sales revenues"}])],
        ignore_index=True)
    sheets["GL"] = pd.concat([sheets["GL"], pd.DataFrame([
        {"Date": "2026-07-07", "Type": "SI", "Ref No.": "INV-9", "Contact": "x",
         "Description": "sale", "Note": None, "Dept": "Rev One", "Project": "N/A",
         "Curr": "IDR", "Debit": 0.0, "Credit": 400.0, "Balance": -400.0,
         "Account Code": "4125-10-000", "Account Name": "CTS Lab"}])],
        ignore_index=True)
    return sheets


def test_revenue_amount_is_credit_minus_debit(cfg, sheets):
    """A credit-balance account reads positive, the mirror of how cost reads."""
    _, resolved, _, _ = _base(cfg, _with_revenue(sheets))
    rev = resolved[resolved["Account Code"] == "4125-10-000"].iloc[0]
    assert rev["Amount"] == pytest.approx(400.0)          # credit - debit
    cost = resolved[resolved["Account Code"] == "6101-00-000"].iloc[0]
    assert cost["Amount"] == pytest.approx(100.0)         # debit - credit, unchanged


def test_revenue_reversal_stays_negative(cfg, sheets):
    """A credit note reduces revenue, so it must not be forced positive."""
    sheets = _with_revenue(sheets)
    sheets["GL"].loc[sheets["GL"]["Ref No."] == "INV-9", "Credit"] = -400.0
    _, resolved, _, _ = _base(cfg, sheets)
    rev = resolved[resolved["Account Code"] == "4125-10-000"].iloc[0]
    assert rev["Amount"] == pytest.approx(-400.0)


def test_revenue_is_charged_direct_to_its_department(cfg, sheets):
    """No LOGIC rule covers revenue, so it stays with the dept that earned it."""
    _, _, base, _ = _base(cfg, _with_revenue(sheets))
    rev = base[base["Code"] == "4125-10-000"]
    assert len(rev) == 1
    assert rev.iloc[0]["New Dept"] == "Rev One"
    assert rev.iloc[0]["Percentage"] == 1.0
    assert pd.isna(rev.iloc[0][P._METHOD])


def test_sweep_pool_is_a_net_position_not_a_cost_total(cfg, sheets):
    """A revenue-generating department's pool is unaffected: only admin depts
    are swept, so revenue elsewhere never enters the pool at all."""
    sheets = _with_revenue(sheets)          # revenue sits on Rev One
    lk, _, base, _ = _base(cfg, sheets)
    oh = P.sweep_overhead(cfg, base, lk)
    swept = oh[oh["Percentage"] == 1.0]
    assert swept["New Dept"].tolist() == ["Admin One"]
    assert swept["Allocation"].iloc[0] == pytest.approx(-100.0)
    assert oh["Allocation"].sum() == pytest.approx(0.0)


def test_is_credit_balance_follows_config(cfg):
    codes = pd.Series(["4125-10-000", "5211-00-000", "6101-00-000", None])
    flags = P.is_credit_balance(cfg, codes).tolist()
    assert flags == [True, False, False, False]


def test_admin_revenue_nets_against_cost_before_the_sweep(cfg, sheets):
    """Revenue earned by an admin dept settles its own cost first.

    Admin One carries 100 of cost and earns 30; only the net 70 is pushed out to
    the revenue-generating departments.
    """
    sheets = _with_revenue(sheets)
    sheets["GL"].loc[sheets["GL"]["Ref No."] == "INV-9", ["Dept", "Credit"]] = ["Admin One", 30.0]
    lk, _, base, _ = _base(cfg, sheets)
    oh = P.sweep_overhead(cfg, base, lk)

    reversal = oh[oh["Percentage"] == 1.0]
    assert reversal["New Dept"].tolist() == ["Admin One"]
    assert reversal["Allocation"].iloc[0] == pytest.approx(-70.0)   # 100 cost - 30 revenue

    recv = oh[oh["Percentage"] != 1.0].set_index("New Dept")["Allocation"]
    assert recv.to_dict() == {"Rev One": 35.0, "Rev Two": 35.0}
    assert oh["Allocation"].sum() == pytest.approx(0.0)


def test_admin_revenue_exceeding_cost_reverses_the_sweep(cfg, sheets):
    """Earning more than it spends leaves an admin dept in credit, and the
    sweep hands that surplus out as a negative charge rather than breaking."""
    sheets = _with_revenue(sheets)
    sheets["GL"].loc[sheets["GL"]["Ref No."] == "INV-9", ["Dept", "Credit"]] = ["Admin One", 250.0]
    lk, _, base, _ = _base(cfg, sheets)
    oh = P.sweep_overhead(cfg, base, lk)

    reversal = oh[oh["Percentage"] == 1.0]
    assert reversal["Allocation"].iloc[0] == pytest.approx(150.0)   # -(100 - 250)
    recv = oh[oh["Percentage"] != 1.0].set_index("New Dept")["Allocation"]
    assert recv.to_dict() == {"Rev One": -75.0, "Rev Two": -75.0}
    assert oh["Allocation"].sum() == pytest.approx(0.0)


def test_a_fixed_rule_routes_every_bucket_to_one_department(cfg, sheets):
    """The Bank Administrative shape: same account, any bucket, one destination."""
    sheets["LOGIC"] = pd.DataFrame([
        {"Account Code": "6924-00-000", "Account Name": "Bank Administrative",
         "PC": bucket, "Distribution": "Bank Administrative", "Code": "6924/Bank"}
        for bucket in (_ADMIN, _REV)])
    sheets["ALLOCATION"] = pd.concat([sheets["ALLOCATION"], pd.DataFrame([
        {"Distribution": "Bank Administrative", "Account Name": None,
         "New Dept": "Rev Two", "Percentage": 1.0}])], ignore_index=True)
    sheets["COA"] = pd.concat([sheets["COA"], pd.DataFrame([
        {"Code": "6924-00-000", "Account Name": "Bank Administrative",
         "Reporting Code": "024", "Reporting Line": "Other operating costs",
         "Reporting Account": "024 Other operating costs"}])], ignore_index=True)
    # Two source departments, in different buckets.
    sheets["GL"] = pd.concat([sheets["GL"], pd.DataFrame([
        {"Date": "2026-07-08", "Type": "GJ", "Ref No.": "B-1", "Contact": "x",
         "Description": "bank", "Note": None, "Dept": dept, "Project": "N/A",
         "Curr": "IDR", "Debit": amount, "Credit": 0.0, "Balance": amount,
         "Account Code": "6924-00-000", "Account Name": "Bank Administrative"}
        for dept, amount in (("Admin One", 20.0), ("Rev One", 5.0))])],
        ignore_index=True)

    _, _, base, rejects = _base(cfg, sheets)
    assert not len(rejects)
    bank = base[base["Code"] == "6924-00-000"]
    assert len(bank) == 2
    assert set(bank["New Dept"]) == {"Rev Two"}          # both, whatever the bucket
    assert bank["Allocation"].sum() == pytest.approx(25.0)
    assert set(bank["Dept"]) == {"Admin One", "Rev One"}  # origin still recorded


# --- department code beats a stale name ------------------------------------
def _pc_with_codes(sheets):
    """The fixture's PC master already carries codes; this just names the intent."""
    assert "Dept Code" in sheets["PC"].columns
    return sheets


def test_bucket_prefers_the_department_code_over_a_renamed_name(cfg, sheets):
    """A row whose stored name no longer matches its code follows the code."""
    sheets = _pc_with_codes(sheets)
    # The line says "Rev One" but carries Admin One's code.
    sheets["GL"].loc[0, "Dept"] = "Rev One"
    sheets["GL"]["Dept Code"] = ["A1", "R1"]
    lk = P.build_lookups(cfg, sheets)
    resolved = P.resolve_rule(cfg, sheets["GL"], lk)
    assert resolved.loc[0, P._BUCKET] == _ADMIN        # from the code, not the name


def test_bucket_falls_back_to_the_name_when_no_code_is_supplied(cfg, sheets):
    """The sales_detail feed carries no code; it must still resolve."""
    sheets = _pc_with_codes(sheets)
    sheets["GL"]["Dept Code"] = [None, None]
    lk = P.build_lookups(cfg, sheets)
    resolved = P.resolve_rule(cfg, sheets["GL"], lk)
    assert resolved.loc[0, P._BUCKET] == _ADMIN        # "Admin One" by name
    assert resolved.loc[1, P._BUCKET] == _REV


def test_bucket_resolves_a_name_the_pc_master_no_longer_knows(cfg, sheets):
    """The case the code exists for: the name has been retired outright."""
    sheets = _pc_with_codes(sheets)
    sheets["GL"].loc[0, "Dept"] = "Admin One (Old Wording)"
    sheets["GL"]["Dept Code"] = ["A1", "R1"]
    lk = P.build_lookups(cfg, sheets)
    resolved = P.resolve_rule(cfg, sheets["GL"], lk)
    assert resolved.loc[0, P._BUCKET] == _ADMIN        # unresolvable by name alone


def test_pc_master_without_codes_is_refused(cfg, sheets):
    """Departments are keyed on their code, so a master without one has no key."""
    sheets["PC"] = sheets["PC"].drop(columns=["Dept Code"])
    with pytest.raises(ValueError, match="Dept Code"):
        P.build_lookups(cfg, sheets)


def test_dept_aliases_agree_with_the_department_master():
    """The workbook fallback must rename to the same department the code means.

    The master says D01 is "System Certification Services" and D010 is
    "Integrated Management System" — two different departments. An alias that
    sends the old wording to the wrong one moves money silently.
    """
    cfg = Config(input_path="unused.xlsx")
    assert cfg.dept_aliases["CERTIFICATION SERVICES"] == "System Certification Services"
    assert cfg.dept_aliases[
        "Automotive (System Certification Services Technical Ops)"] == "Automotive"
    # An alias must never point at a name that is itself an alias key.
    assert not (set(cfg.dept_aliases.values()) & set(cfg.dept_aliases))


def test_receiving_pc_follows_the_code_not_a_stale_name(cfg, sheets):
    """The reported bug: a stale department name put cost in another PC.

    Zahir renamed D010, but its callbacks still emit the old name — which is the
    *current* name of a different department, D01. Resolving the receiving
    department by name therefore sent D010's cost into D01's profit centre.
    """
    sheets["PC"] = pd.DataFrame([
        # Two departments; the second's name is the first's former name.
        {"Dept Code": "D010", "Dept": "Integrated Management System",
         "Div": "IMS", "PC": "Auditing Indonesia"},
        {"Dept Code": "D01", "Dept": "System Certification Services",
         "Div": "SCS", "PC": "System Certification Services"},
    ])
    sheets["GL"] = pd.DataFrame([{
        "Date": "2026-07-05", "Type": "GJ", "Ref No.": "R-1", "Contact": "x",
        "Description": "d", "Note": None, "Project": "N/A", "Curr": "IDR",
        "Debit": 100.0, "Credit": 0.0, "Balance": 100.0,
        "Account Code": "6101-00-000", "Account Name": "Salary Expense",
        # The code says D010; the name is stale and reads as D01's.
        "Dept Code": "D010", "Dept": "System Certification Services",
    }])
    # The fixture's ALLOCATION names departments this master does not have.
    sheets["ALLOCATION"] = sheets["ALLOCATION"].iloc[0:0]
    _, _, base, _ = _base(cfg, sheets)
    row = base.iloc[0]
    assert row["New Dept Code"] == "D010"
    assert row["PC"] == "Auditing Indonesia"              # not D01's PC
    assert row["New Dept"] == "Integrated Management System"   # shown by its code
    assert row["Div"] == "IMS"


def test_distributed_row_resolves_its_receiving_code_from_allocation(cfg, sheets):
    """ALLOCATION names its receiving departments, so the code is looked up."""
    _, _, base, _ = _base(cfg, sheets)
    recv = base[base[P._METHOD].notna()]
    if len(recv):
        assert recv["New Dept Code"].notna().all()


def test_sweep_rows_carry_a_department_code(cfg, sheets):
    """The sweep invents its rows, so there is no code to inherit from a GL line.

    The department name it uses is one taken from the PC master, so the master
    resolves it straight back — leaving the block coded like every other row.
    """
    lk, _, base, _ = _base(cfg, sheets)
    oh = P.sweep_overhead(cfg, base, lk)
    assert len(oh)
    assert oh["Dept Code"].notna().all()
    assert oh["New Dept Code"].notna().all()
    assert (oh["Dept Code"] == oh["New Dept Code"]).all()   # same department
    assert pd.isna(oh[P._GL_ID]).all()                      # still derived rows

    # The code must name the department the row claims, and its PC.
    reversal = oh[oh["Percentage"] == 1.0].iloc[0]
    assert reversal["Dept Code"] == "A1"                    # Admin One in the fixture
    assert reversal["PC"] == _ADMIN


# --- fixed split factors live in their own global table ---------------------
def _seed_allocation(engine, period_date, rows):
    """Write ALLOCATION rows for one period straight into basis_allocation."""
    from sqlalchemy.orm import sessionmaker
    from models.cost_distribution import BasisAllocation
    from cost_distribution.periods import now_jakarta
    Session = sessionmaker(bind=engine, future=True)
    now = now_jakarta()
    with Session() as s:
        s.bulk_insert_mappings(BasisAllocation, [
            {**r, "period": period_date, "created_at": now, "updated_at": now}
            for r in rows
        ])
        s.commit()


_JUL_FIXED = [
    {"distribution": "Lab Distribution", "basis": "Fixed",
     "account_name": "Salary Expense", "new_dept": "Rev One", "percentage": 0.6},
    {"distribution": "Lab Distribution", "basis": "Fixed",
     "account_name": "Salary Expense", "new_dept": "Rev Two", "percentage": 0.4},
    {"distribution": "Corporate Services", "basis": "Fixed",
     "account_name": None, "new_dept": "Rev One", "percentage": 1.0},
]
_JUL_DERIVED = [
    {"distribution": "FTE - All", "basis": "basis_fte",
     "account_name": None, "new_dept": d, "percentage": p}
    for d, p in [("Admin One", 0.25), ("Admin Two", 0.25),
                 ("Rev One", 0.5), ("Rev Two", 0.0)]
]


def test_import_fixed_takes_only_the_fixed_rows(cost_engine):
    from load.cost_distribution_basis import import_fixed_from_allocation, read_fixed_from_db

    _seed_allocation(cost_engine, date(2026, 7, 1), _JUL_FIXED + _JUL_DERIVED)
    n = import_fixed_from_allocation("JUL-2026", cost_engine)

    assert n == len(_JUL_FIXED)
    fixed = read_fixed_from_db(cost_engine)
    assert set(fixed["Distribution"]) == {"Lab Distribution", "Corporate Services"}
    assert set(fixed["Basis"]) == {"Fixed"}
    # Lab Distribution is the one method that splits per account.
    lab = fixed[fixed["Distribution"] == "Lab Distribution"]
    assert set(lab["Account Name"]) == {"Salary Expense"}
    assert lab["Percentage"].sum() == pytest.approx(1.0)


def test_import_fixed_replaces_rather_than_appends(cost_engine):
    from load.cost_distribution_basis import import_fixed_from_allocation, read_fixed_from_db

    _seed_allocation(cost_engine, date(2026, 7, 1), _JUL_FIXED + _JUL_DERIVED)
    import_fixed_from_allocation("JUL-2026", cost_engine)
    import_fixed_from_allocation("JUL-2026", cost_engine)

    assert len(read_fixed_from_db(cost_engine)) == len(_JUL_FIXED)


def test_import_fixed_without_fixed_rows_raises(cost_engine):
    from load.cost_distribution_basis import import_fixed_from_allocation

    _seed_allocation(cost_engine, date(2026, 8, 1), _JUL_DERIVED)
    with pytest.raises(ValueError, match="No Fixed rows"):
        import_fixed_from_allocation("AUG-2026", cost_engine)


def test_latest_allocation_period_carries_the_previous_month(cost_engine):
    from load.cost_distribution_basis import latest_allocation_period

    _seed_allocation(cost_engine, date(2026, 7, 1), _JUL_FIXED)
    assert latest_allocation_period(cost_engine, before="AUG-2026") == date(2026, 7, 1)
    # Nothing earlier than the first month itself.
    assert latest_allocation_period(cost_engine, before="JUL-2026") is None


def test_a_month_with_no_previous_allocation_rebuilds_from_fixed(cfg):
    """The whole point: fixed splits plus this month's FTE, no prior month.

    With no roster to carry, the receiving departments come from the headcount
    register itself.
    """
    from cost_distribution.basis import recompute_allocation

    fixed = pd.DataFrame([
        {"Distribution": "Lab Distribution", "Account Name": "Salary Expense",
         "New Dept": "Rev One", "Percentage": 0.6, "Basis": "Fixed"},
        {"Distribution": "Lab Distribution", "Account Name": "Salary Expense",
         "New Dept": "Rev Two", "Percentage": 0.4, "Basis": "Fixed"},
    ])
    fte = pd.DataFrame([
        {"Dept": "Rev One", "HC": 3, "Location": "Head Office", "Location Detail": "Tower B"},
        {"Dept": "Rev Two", "HC": 1, "Location": "Head Office", "Location Detail": "Tower B"},
    ])
    rev = pd.DataFrame(columns=["Div", "Percentage Certification Services",
                                "Percentage HO", "Percentage All"])

    refreshed, _ = _recompute(cfg, fixed, fte, rev)

    # Fixed rows pass through untouched...
    lab = refreshed[refreshed["Distribution"] == "Lab Distribution"]
    assert len(lab) == 2
    assert lab["Percentage"].sum() == pytest.approx(1.0)
    # ...and FTE - All is derived from the register, 3:1.
    fte_all = refreshed[refreshed["Distribution"] == "FTE - All"].set_index("New Dept")
    assert fte_all.loc["Rev One", "Percentage"] == pytest.approx(0.75)
    assert fte_all.loc["Rev Two", "Percentage"] == pytest.approx(0.25)
    assert set(refreshed[refreshed["Distribution"] == "FTE - All"]["Basis"]) == {"basis_fte"}


def test_a_carried_roster_keeps_departments_that_drop_to_zero(cfg):
    """A dept with no headcount this month must still appear, at 0%.

    That is the one thing FTE alone cannot say, so the roster is carried from the
    previous month's ALLOCATION.
    """
    from cost_distribution.basis import recompute_allocation

    carried_roster = pd.DataFrame([
        {"Distribution": "FTE - All", "Account Name": None, "New Dept": d,
         "Percentage": 0.25, "Basis": "basis_fte"}
        for d in ("Admin One", "Admin Two", "Rev One", "Rev Two")
    ])
    fte = pd.DataFrame([
        {"Dept": "Rev One", "HC": 3, "Location": "Head Office", "Location Detail": "Tower B"},
        {"Dept": "Rev Two", "HC": 1, "Location": "Head Office", "Location Detail": "Tower B"},
    ])
    rev = pd.DataFrame(columns=["Div", "Percentage Certification Services",
                                "Percentage HO", "Percentage All"])

    refreshed, _ = _recompute(cfg, carried_roster, fte, rev)

    fte_all = refreshed[refreshed["Distribution"] == "FTE - All"].set_index("New Dept")
    assert list(fte_all.index) == ["Admin One", "Admin Two", "Rev One", "Rev Two"]
    assert fte_all.loc["Admin One", "Percentage"] == 0.0
    assert fte_all.loc["Rev One", "Percentage"] == pytest.approx(0.75)


def test_a_department_new_to_the_basis_is_added_to_the_roster(cfg):
    """A dept with headcount but no roster row must still receive its share.

    AUG-2026: System Certification Services had no headcount in July, so it was
    missing from the roster it inherited, and its 8 of 285 heads were divided into
    the denominator and then dropped — FTE - All summed to 0.97193 and the run
    failed reconciliation.
    """
    from cost_distribution.basis import recompute_allocation

    roster = pd.DataFrame([
        {"Distribution": "FTE - All", "Account Name": None, "New Dept": d,
         "Percentage": 0.5, "Basis": "basis_fte"}
        for d in ("Rev One", "Rev Two")
    ])
    fte = pd.DataFrame([
        {"Dept": "Rev One", "HC": 5, "Location": "Head Office", "Location Detail": "Tower B"},
        {"Dept": "Rev Two", "HC": 5, "Location": "Head Office", "Location Detail": "Tower B"},
        # New this month, and absent from the roster.
        {"Dept": "Newcomer", "HC": 10, "Location": "Head Office", "Location Detail": "Tower B"},
    ])
    rev = pd.DataFrame(columns=["Div", "Percentage Certification Services",
                                "Percentage HO", "Percentage All"])

    fte_all = (_recompute(cfg, roster, fte, rev)[0]
               .query("Distribution == 'FTE - All'").set_index("New Dept"))

    assert "Newcomer" in fte_all.index
    assert fte_all.loc["Newcomer", "Percentage"] == pytest.approx(0.5)
    assert fte_all["Percentage"].sum() == pytest.approx(1.0), "shares must still sum to 1"


def test_a_zero_share_department_stays_out_of_the_roster(cfg):
    """The opposite case: a method that names a subset on purpose keeps it.

    ``Revenue - System Certification Services`` covers 7 of the 13 divisions; the
    other six sit at 0.000000 in its column and must not be padded in.
    """
    from cost_distribution.basis import recompute_allocation

    roster = pd.DataFrame([
        {"Distribution": "Revenue", "Account Name": None, "New Dept": "Rev One",
         "Percentage": 1.0, "Basis": "basis_rev"},
    ])
    rev = pd.DataFrame([
        {"Div": "Rev One", "Percentage Certification Services": 0.0,
         "Percentage HO": 0.0, "Percentage All": 1.0},
        {"Div": "Rev Two", "Percentage Certification Services": 0.0,
         "Percentage HO": 0.0, "Percentage All": 0.0},
    ])
    fte = pd.DataFrame(columns=["Dept", "HC", "Location", "Location Detail"])

    revenue = (_recompute(cfg, roster, fte, rev)[0]
               .query("Distribution == 'Revenue'"))

    assert list(revenue["New Dept"]) == ["Rev One"]


# --- the database is the record, the workbook a reference copy ---------------
def test_a_fully_db_driven_run_never_opens_the_workbook(cfg, sheets, monkeypatch):
    """With GL and basis both from MySQL the file has nothing left to supply.

    A monthly run must not depend on a workbook being present, current, or even
    readable.
    """
    from load import cost_distribution_basis, cost_distribution_db, cost_distribution_gl

    def boom(*a, **k):
        raise AssertionError("the workbook must not be read on a fully DB-driven run")

    empty_fte = pd.DataFrame(columns=["Dept", "HC", "Location", "Location Detail"])
    empty_rev = pd.DataFrame(columns=["Div", "Percentage Certification Services",
                                      "Percentage HO", "Percentage All"])

    monkeypatch.setattr(P, "extract", boom)
    monkeypatch.setattr(cost_distribution_db, "get_cost_engine", lambda: None)
    monkeypatch.setattr(cost_distribution_gl, "read_gl_from_db",
                        lambda period, engine: sheets["GL"])
    monkeypatch.setattr(cost_distribution_basis, "read_basis_from_db",
                        lambda period, engine, optional=None: {
                            "PC": sheets["PC"], "COA": sheets["COA"],
                            "LOGIC": sheets["LOGIC"], "ALLOCATION": sheets["ALLOCATION"],
                            "FTE": empty_fte, "REV": empty_rev})

    no_file = replace(cfg, input_path="/nonexistent/never-read.xlsx")
    out, rejects, recon = P.run(no_file, dry_run=True, period="JUL-2026",
                                gl_from_db=True, basis_from_db=True)

    assert recon.ok
    assert recon.allocated_total == pytest.approx(recon.source_total)


def test_a_workbook_that_cannot_be_written_does_not_fail_a_saved_run(cfg, sheets, tmp_path):
    """The reference copy must not stand between a validated result and the DB.

    AUG-2026: openpyxl died with [Errno 60] mid-save and took the whole run down,
    snapshot included, though every figure had already validated.
    """
    lk, resolved, base, rejects = _base(cfg, sheets)
    recon = P.validate(cfg, resolved, base, rejects, lk, P.sweep_overhead(cfg, base, lk))

    blocker = tmp_path / "not-a-directory"
    blocker.write_text("x")
    unwritable = replace(cfg, output_path=str(blocker / "Distribution_output.xlsx"))

    # Snapshot written -> the file is a missing reference copy, not a failed run.
    assert P._write_reference_workbook(unwritable, base, rejects, recon,
                                       tolerate=True, period="JUL-2026") is False

    # Nothing else written -> the run produced nothing, so it must still fail.
    with pytest.raises(OSError):
        P._write_reference_workbook(unwritable, base, rejects, recon,
                                    tolerate=False, period="JUL-2026")


def test_the_workbook_is_written_when_it_can_be(cfg, sheets, tmp_path):
    lk, resolved, base, rejects = _base(cfg, sheets)
    recon = P.validate(cfg, resolved, base, rejects, lk, P.sweep_overhead(cfg, base, lk))
    out_path = tmp_path / "out" / "Distribution_output.xlsx"

    assert P._write_reference_workbook(replace(cfg, output_path=str(out_path)),
                                       base, rejects, recon, tolerate=True) is True
    assert out_path.exists()


# --- "All Account": the split holds for every account ------------------------
def _alloc_with(rows):
    return pd.DataFrame(rows, columns=["Distribution", "Account Name", "New Dept", "Percentage"])


def test_all_account_distributes_exactly_like_a_blank_account_name(cfg, sheets):
    """The label states intent; it must not change a single figure.

    Only Lab Distribution keys on the account name, so for every other method the
    column is documentation — blank and "All Account" have to allocate identically.
    """
    blank = dict(sheets)
    blank["ALLOCATION"] = _alloc_with([
        ("FTE - All", None, "Admin One", 0.25), ("FTE - All", None, "Admin Two", 0.25),
        ("FTE - All", None, "Rev One", 0.25), ("FTE - All", None, "Rev Two", 0.25),
    ])
    labelled = dict(sheets)
    labelled["ALLOCATION"] = _alloc_with([
        ("FTE - All", "All Account", "Admin One", 0.25),
        ("FTE - All", "All Account", "Admin Two", 0.25),
        ("FTE - All", "All Account", "Rev One", 0.25),
        ("FTE - All", "All Account", "Rev Two", 0.25),
    ])

    _, _, base_blank, _ = _base(cfg, blank)
    _, _, base_labelled, _ = _base(cfg, labelled)

    assert base_blank["Allocation"].sum() == pytest.approx(base_labelled["Allocation"].sum())
    assert (sorted(zip(base_blank["New Dept"], base_blank["Allocation"]))
            == sorted(zip(base_labelled["New Dept"], base_labelled["Allocation"])))


def test_all_account_on_lab_distribution_is_rejected(cfg, sheets):
    """Lab Distribution splits per account, so the wildcard there is a mistake.

    Left to the join it would look for an account literally called "All Account",
    match nothing, and quietly send those lines to rejects.
    """
    bad = dict(sheets)
    bad["ALLOCATION"] = _alloc_with([
        ("Lab Distribution", "All Account", "Rev One", 1.0),
    ])
    with pytest.raises(ValueError, match="not a valid Account Name"):
        P.build_lookups(cfg, bad)


# --- the output leaves out rows that allocate nothing -------------------------
def _alloc_frame(rows):
    import pandas as pd
    return pd.DataFrame(rows, columns=["gl_line_id", "Percentage", "Allocation"])


def test_rows_that_allocate_nothing_are_left_out():
    from cost_distribution.pipeline import drop_empty_allocations
    out = drop_empty_allocations(_alloc_frame([
        (1, 0.6, 600.0), (1, 0.4, 400.0), (1, 0.0, 0.0),
    ]))
    assert len(out) == 2
    assert out["Allocation"].sum() == 1000.0


def test_a_rounded_to_zero_percentage_that_still_carries_money_survives():
    """Only a row that is empty on *both* counts goes."""
    from cost_distribution.pipeline import drop_empty_allocations
    out = drop_empty_allocations(_alloc_frame([(1, 1.0, 999.0), (1, 0.0, 0.01)]))
    assert len(out) == 2


def test_a_gl_line_never_disappears_from_the_snapshot():
    """Where every row of a line is empty the lot is kept, so the line stays
    accounted for and traceable back to the ledger."""
    from cost_distribution.pipeline import drop_empty_allocations
    out = drop_empty_allocations(_alloc_frame([(7, 0.0, 0.0), (7, 0.0, 0.0)]))
    assert len(out) == 2
    assert set(out["gl_line_id"]) == {7}


def test_an_overhead_row_has_no_line_to_protect_it():
    """Sweep rows carry no gl_line_id; an empty one is simply dropped."""
    import pandas as pd
    from cost_distribution.pipeline import drop_empty_allocations
    out = drop_empty_allocations(_alloc_frame([
        (None, 0.5, 50.0), (None, 0.0, 0.0),
    ]))
    assert len(out) == 1
    assert out.iloc[0]["Allocation"] == 50.0


def test_nothing_is_dropped_when_every_row_pays():
    from cost_distribution.pipeline import drop_empty_allocations
    frame = _alloc_frame([(1, 0.5, 50.0), (1, 0.5, 50.0)])
    assert len(drop_empty_allocations(frame)) == 2


# --- REV percentages are derived from Amount, not typed in --------------------
def _rev_frame(rows):
    return pd.DataFrame(rows, columns=[
        "Div", "PC", "Location", "Amount",
        "Percentage All", "Percentage HO", "Percentage Certification Services"])


def _rev_fixture():
    return _rev_frame([
        ("IMS",        "Auditing Indonesia",  "Head Office", 800.0, 0, 0, 0),
        ("Inspection", "PTE ID Inspection",   "Head Office", 200.0, 0, 0, 0),
        ("CTS Lab",    "TES Indonesia Lab 1", "Laboratory", 1000.0, 0, 0, 0),
    ])


def test_each_revenue_percentage_is_a_share_of_its_own_scope():
    from cost_distribution.basis import recompute_revenue_percentages
    out = recompute_revenue_percentages(load_config(), _rev_fixture())

    # All: over every division.
    assert list(out["Percentage All"]) == [0.4, 0.1, 0.5]
    # HO: over the head-office two only, so the lab gets nothing.
    assert list(out["Percentage HO"]) == [0.8, 0.2, 0.0]
    # Certification Services: Auditing Indonesia only.
    assert list(out["Percentage Certification Services"]) == [1.0, 0.0, 0.0]


@pytest.mark.parametrize("column", [
    "Percentage All", "Percentage HO", "Percentage Certification Services"])
def test_every_percentage_column_sums_to_one(column):
    from cost_distribution.basis import recompute_revenue_percentages
    out = recompute_revenue_percentages(load_config(), _rev_fixture())
    assert out[column].sum() == pytest.approx(1.0)


def test_a_month_with_no_revenue_is_left_exactly_as_stored():
    """Writing zeros would make the method's ALLOCATION sum to 0, and that
    month's cost on it would go unallocated — the Tower B/G failure."""
    from cost_distribution.basis import recompute_revenue_percentages
    rev = _rev_frame([
        ("IMS",     "Auditing Indonesia",  "Head Office", 0.0, 0.6, 0.6, 1.0),
        ("CTS Lab", "TES Indonesia Lab 1", "Laboratory",  0.0, 0.4, 0.0, 0.0),
    ])
    out = recompute_revenue_percentages(load_config(), rev)
    assert list(out["Percentage All"]) == [0.6, 0.4], "stored values must survive"


def test_a_scope_that_earned_nothing_keeps_its_stored_column():
    """Only the empty scope is skipped; the others are still recomputed."""
    from cost_distribution.basis import recompute_revenue_percentages
    rev = _rev_frame([
        # Nobody in Auditing Indonesia earned anything this month.
        ("IMS",     "Auditing Indonesia",  "Head Office",    0.0, 0, 0, 0.7),
        ("CTS Lab", "TES Indonesia Lab 1", "Laboratory",  1000.0, 0, 0, 0.3),
    ])
    out = recompute_revenue_percentages(load_config(), rev)
    assert list(out["Percentage Certification Services"]) == [0.7, 0.3]  # untouched
    assert list(out["Percentage All"]) == [0.0, 1.0]                     # recomputed


# --- revenue takes its department and reporting line from sales ---------------
def _revenue_out():
    """Two revenue rows as the cost engine resolves them: one raised by a
    representative office, one ordinary."""
    return pd.DataFrame([
        {"Ref No.": "INV-1", "Code": "4121-10-000", "Allocation": 100.0,
         "Dept": "Medan Representative Office", "New Dept": "Medan Representative Office",
         "Div": "Medan Representative Office", "PC": "Medan Representative Office",
         "New Dept Code": "D08", "Reporting Code": "002",
         "Reporting Account Name": "Sales revenues third parties outside Germany",
         "Reporting Account": "002 Sales revenues third parties outside Germany"},
        {"Ref No.": "INV-2", "Code": "4111-10-000", "Allocation": 50.0,
         "Dept": "CTS Laboratory", "New Dept": "CTS Laboratory",
         "Div": "CTS Laboratory", "PC": "TES Indonesia Lab 1",
         "New Dept Code": "D041", "Reporting Code": "005",
         "Reporting Account Name": "Sales revenues intercompany Germany",
         "Reporting Account": "005 Sales revenues intercompany Germany"},
        # A cost row, which must be left completely alone.
        {"Ref No.": "JV-9", "Code": "6601-00-000", "Allocation": 70.0,
         "Dept": "Head Quarter", "New Dept": "CTS Laboratory", "Div": "CTS Laboratory",
         "PC": "TES Indonesia Lab 1", "New Dept Code": "D041", "Reporting Code": "300",
         "Reporting Account Name": "Rent", "Reporting Account": "300 Rent"},
    ])


def _sales_rows():
    return pd.DataFrame([
        {"ref_no": "INV-1", "account_code": "4121-10-000", "subtotal": 100.0,
         "dept": "Integrated Management System", "dept_div": "Integrated Management System",
         "pc": "Auditing Indonesia", "dept_code": "D010",
         "reporting_line": "Sales revenues third parties outside Germany"},
        {"ref_no": "INV-2", "account_code": "4111-10-000", "subtotal": 50.0,
         "dept": "CTS Laboratory", "dept_div": "CTS Laboratory",
         "pc": "TES Indonesia Lab 1", "dept_code": "D041",
         "reporting_line": "Sales revenues intercompany outside Germany"},
    ])


def _rl_rows():
    return pd.DataFrame([
        {"reporting_line_name": "Sales revenues third parties outside Germany",
         "Reporting Line": "002"},
        {"reporting_line_name": "Sales revenues intercompany outside Germany",
         "Reporting Line": "006"},
    ])


def test_a_representative_office_sale_is_credited_to_the_earning_department():
    out = P.apply_sales_attribution(_revenue_out(), _sales_rows(), _rl_rows())
    row = out.iloc[0]
    assert row["New Dept"] == "Integrated Management System"
    assert row["PC"] == "Auditing Indonesia"
    assert row["New Dept Code"] == "D010"
    # The invoice's own wording survives for audit.
    assert row["Dept"] == "Medan Representative Office"


def test_the_reporting_line_follows_the_customer_not_the_account():
    """COA keys on the account alone, so every 4111-xx reads 'intercompany
    Germany'; a sale to Malaysia is intercompany *outside* Germany."""
    out = P.apply_sales_attribution(_revenue_out(), _sales_rows(), _rl_rows())
    row = out.iloc[1]
    assert row["Reporting Account Name"] == "Sales revenues intercompany outside Germany"
    assert row["Reporting Code"] == "006"
    assert row["Reporting Account"] == "006 Sales revenues intercompany outside Germany"


def test_cost_rows_are_left_untouched():
    before = _revenue_out()
    out = P.apply_sales_attribution(before, _sales_rows(), _rl_rows())
    assert out.iloc[2].equals(before.iloc[2])


def test_amounts_are_never_touched():
    before = _revenue_out()
    out = P.apply_sales_attribution(before, _sales_rows(), _rl_rows())
    assert out["Allocation"].sum() == before["Allocation"].sum()


def test_a_revenue_row_with_no_counterpart_keeps_what_it_had():
    sales = _sales_rows().iloc[1:]          # INV-1 is missing
    out = P.apply_sales_attribution(_revenue_out(), sales, _rl_rows())
    assert out.iloc[0]["New Dept"] == "Medan Representative Office"


def test_no_sales_rows_at_all_changes_nothing():
    before = _revenue_out()
    assert P.apply_sales_attribution(before, pd.DataFrame(), _rl_rows()).equals(before)


# --- codes are the keys, names only labels -----------------------------------
def test_a_renamed_account_still_follows_its_logic_rule(cfg, sheets):
    """LOGIC used to key on the account name too, so a renamed account fell
    through to a direct charge. The code alone now finds the rule."""
    sheets["LOGIC"] = pd.DataFrame([{
        "Account Code": "6101-00-000", "Account Name": "Salary Expense",
        "PC": _ADMIN, "Distribution": "FTE - All", "Code": None}])
    sheets["GL"].loc[0, "Account Name"] = "Salaries (renamed in Zahir)"
    _, resolved, base, _ = _base(cfg, sheets)
    assert resolved.loc[0, P._METHOD] == "FTE - All"
    assert base[base[P._GL_ID] == 0]["New Dept Code"].nunique() == 4


def test_lab_distribution_joins_on_the_account_code(cfg, sheets):
    """A Lab split stated under an account's old name still applies to it."""
    sheets["LOGIC"] = pd.DataFrame([{
        "Account Code": "6101-00-000", "Account Name": "Salary Expense",
        "PC": _ADMIN, "Distribution": "Lab Distribution", "Code": None}])
    sheets["ALLOCATION"] = pd.DataFrame([
        {"Distribution": "Lab Distribution", "Account Code": "6101-00-000",
         "Account Name": "Salary Expense (old wording)", "New Dept": d, "Percentage": p}
        for d, p in (("Rev One", 0.6), ("Rev Two", 0.4))])
    sheets["GL"].loc[0, "Account Name"] = "Salary Expense, renamed"
    _, _, base, rejects = _base(cfg, sheets)
    assert not len(rejects)
    line = base[base[P._GL_ID] == 0].set_index("New Dept Code")["Allocation"]
    assert line.to_dict() == {"R1": pytest.approx(60.0), "R2": pytest.approx(40.0)}


def test_an_allocation_row_under_a_former_name_reaches_its_department(cfg, sheets):
    """The JUL/AUG-2026 failure: basis rows still said "QHSE" after D0021 was
    renamed, so their cost landed on no department and no profit centre — and
    an administrative department was charged overhead instead of being swept."""
    cfg = replace(cfg, dept_aliases={"Admin One (old)": "Admin One"})
    sheets["ALLOCATION"].loc[0, "New Dept"] = "Admin One (old)"
    lk, _, base, _ = _base(cfg, sheets)
    assert "A1" in set(lk.alloc_other["New Dept Code"])
    assert set(lk.alloc_other["New Dept"]) >= {"Admin One"}     # current name shown
    assert set(P.overhead_weights(cfg, lk).index) == {"R1", "R2"}  # A1 still swept


def test_a_department_that_resolves_to_no_code_is_refused(cfg, sheets):
    sheets["ALLOCATION"].loc[0, "New Dept"] = "Nobody Knows Me"
    with pytest.raises(ValueError, match="Nobody Knows Me"):
        P.build_lookups(cfg, sheets)


def test_a_zero_share_department_with_no_code_is_dropped(cfg, sheets):
    sheets["ALLOCATION"] = pd.concat([sheets["ALLOCATION"], pd.DataFrame([
        {"Distribution": "FTE - All", "Account Name": None,
         "New Dept": "Long Gone", "Percentage": 0.0}])], ignore_index=True)
    lk = P.build_lookups(cfg, sheets)
    assert "Long Gone" not in set(lk.alloc_other["New Dept"])


def test_a_department_stated_twice_is_paid_once(cfg, sheets):
    """SEP-2026 held MD's Secretary twice in three methods — 1.0035 a method."""
    sheets["ALLOCATION"] = pd.concat([sheets["ALLOCATION"], sheets["ALLOCATION"].iloc[[2]]],
                                     ignore_index=True)
    lk, _, base, _ = _base(cfg, sheets)
    assert lk.alloc_other["Percentage"].sum() == pytest.approx(1.0)


def test_a_zero_copy_beside_a_paying_one_is_a_roster_marker(cfg, sheets):
    """JUL-2026: the same department at 0% and at 1.4286% in one method."""
    sheets["ALLOCATION"] = pd.concat([sheets["ALLOCATION"], pd.DataFrame([
        {"Distribution": "FTE - All", "Account Name": None, "New Dept": "Rev One",
         "Percentage": 0.0}])], ignore_index=True)
    lk = P.build_lookups(cfg, sheets)
    rev_one = lk.alloc_other[lk.alloc_other["New Dept Code"] == "R1"]
    assert rev_one["Percentage"].tolist() == [0.25]


def test_two_different_shares_for_one_department_are_refused(cfg, sheets):
    sheets["ALLOCATION"] = pd.concat([sheets["ALLOCATION"], pd.DataFrame([
        {"Distribution": "FTE - All", "Account Name": None, "New Dept": "Rev One",
         "Percentage": 0.1}])], ignore_index=True)
    with pytest.raises(ValueError, match="different percentages"):
        P.build_lookups(cfg, sheets)


def test_a_stored_code_wins_over_the_name_beside_it(cfg, sheets):
    """Once a row carries its code, what its name says no longer matters."""
    sheets["ALLOCATION"]["New Dept Code"] = ["A1", "A2", "R1", "R2"]
    sheets["ALLOCATION"]["New Dept"] = ["x", "y", "z", "System Certification Services"]
    lk = P.build_lookups(cfg, sheets)
    assert lk.alloc_other["New Dept"].tolist() == ["Admin One", "Admin Two", "Rev One", "Rev Two"]


def test_a_misnamed_logic_rule_gives_way_to_the_coa_name(cfg, sheets):
    """The V.05 workbook states 7201 under two names and two methods; the row
    naming the account as COA does is the rule."""
    sheets["COA"] = pd.concat([sheets["COA"], pd.DataFrame([{
        "Code": "7201-00-000", "Account Name": "Depreciation Of Leasing Off. Building",
        "Reporting Code": "300", "Reporting Line": "Depreciation",
        "Reporting Account": "300 Depreciation"}])], ignore_index=True)
    sheets["LOGIC"] = pd.DataFrame([
        {"Account Code": "7201-00-000", "Account Name": "Depreciation Of Leasing Off. Building",
         "PC": _ADMIN, "Distribution": "FTE - All", "Code": None},
        {"Account Code": "7201-00-000", "Account Name": "Depreciation Of Leasing Car Vehicle",
         "PC": _ADMIN, "Distribution": "Revenue HO", "Code": None}])
    lk = P.build_lookups(cfg, sheets)
    assert lk.rule["_method"].tolist() == ["FTE - All"]


def test_fill_basis_codes_writes_codes_and_leaves_stored_ones_alone(cfg, cost_engine):
    from sqlalchemy.orm import sessionmaker
    from models.cost_distribution import BasisFTE, BasisPC, BasisCOA
    from load.cost_distribution_basis import fill_basis_codes, read_basis_from_db
    cfg = replace(cfg, dept_aliases={"Rev One (old)": "Rev One"})
    Session = sessionmaker(bind=cost_engine, future=True)
    with Session() as s:
        s.add_all([BasisPC(dept_code=c, dept=d, div=d, pc=_REV)
                   for c, d in (("R1", "Rev One"), ("R2", "Rev Two"))])
        s.add(BasisCOA(code="6101-00-000", account_name="Salary Expense"))
        s.add_all([BasisFTE(period=date(2026, 10, 1), hc=1, dept=d, dept_code=c)
                   for d, c in (("Rev One (old)", None), ("Rev Two", "R1"), ("Who", None))])
        s.commit()
    _seed_allocation(cost_engine, date(2026, 10, 1), [
        {"distribution": "Lab Distribution", "basis": "Fixed",
         "account_name": "Salary Expense", "new_dept": "Rev Two", "percentage": 1.0}])

    rep = fill_basis_codes(cfg, cost_engine, "OCT-2026")

    assert rep["basis_fte"] == 1
    assert rep["unresolved"]["basis_fte"] == {"Who": 1}
    assert rep["basis_allocation"] == 1
    assert rep["basis_allocation.account_code"] == 1
    with Session() as s:
        codes = {r.dept: r.dept_code for r in s.query(BasisFTE)}
    assert codes == {"Rev One (old)": "R1", "Rev Two": "R1", "Who": None}   # R1 kept as stored
    assert fill_basis_codes(cfg, cost_engine, "OCT-2026")["basis_fte"] == 0  # idempotent
