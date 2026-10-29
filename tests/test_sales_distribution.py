"""Rules for the sales distribution — cost_distribution.sales_rules."""
from __future__ import annotations

import pandas as pd
import pytest

from cost_distribution.sales_rules import (
    DEFAULT_CLASSIFICATION, DEFAULT_LOCATION, OUTPUT_COLUMNS,
    classification_of, final_frame, location_of, period_of, resolve, totals, unresolved,
)

_IMS, _AGRI, _MEDAN = "Integrated Management System", "Agrifood Certification Services", "Medan Representative Office"


@pytest.fixture
def masters():
    coa = pd.DataFrame([
        {"code": "4121-10-000", "account_name": "Certificate Of System (D)", "income_type": "Sales revenues"},
        {"code": "4141-10-000", "account_name": "Other Operating Income (D)", "income_type": "Other operating income"},
        {"code": "6101-00-000", "account_name": "Salary Expense", "income_type": None},
    ])
    rl = pd.DataFrame([
        {"reporting_line_name": "Sales revenues third parties outside Germany",
         "income_type": "Sales revenues", "classification": "third parties", "location": "outside Germany"},
        {"reporting_line_name": "Sales revenues intercompany Germany",
         "income_type": "Sales revenues", "classification": "intercompany", "location": "Germany"},
        {"reporting_line_name": "Other operating income third parties",
         "income_type": "Other operating income", "classification": "third parties", "location": "outside Germany"},
        # A cost line — carries no triple, and must not be matchable.
        {"reporting_line_name": "Wages and salaries",
         "income_type": None, "classification": None, "location": None},
    ])
    pc = pd.DataFrame([
        {"dept_code": "D010", "dept": _IMS, "div": _IMS, "pc": "Auditing Indonesia"},
        {"dept_code": "D011", "dept": _AGRI, "div": _AGRI, "pc": "Auditing Indonesia"},
        {"dept_code": "D08", "dept": _MEDAN, "div": _MEDAN, "pc": _MEDAN},
    ])
    location = pd.DataFrame([
        {"contact_id": "TN01023", "contact_name": "CERES GmbH",
         "classification": "General", "country": "Germany"},
        {"contact_id": "TN05689", "contact_name": "TUV NORD System Gmbh",
         "classification": "Interbranch", "country": "Germany"},
    ])
    service = pd.DataFrame([
        {"service_code": "301D0101", "service_name": "CoSys (D) ISO 9000 - QSM",
         "dept_code": "D010"},
    ])
    return {"coa": coa, "rl": rl, "pc": pc, "location": location, "service": service}


def _line(**over):
    base = {
        "type": "sales_invoice",
        "date": "2026-09-02", "ref_no": "2026-16199", "contact": "PT Pelanggan",
        "department": _AGRI, "description": "d", "service_code": "301D0101",
        "service_name": "CoSys (D) ISO 9000 - QSM", "account_code": "41211",
        "account_name": "Certificate Of System (D)", "dept_code": "D011",
        "status": "approved", "created_date": "2026-09-02",
        "subtotal": 1_000_000.0, "vat": 110_000.0,
        "source_id": "INV-1", "source_line_id": "L1",
    }
    base.update(over)
    return base


def run(masters, *lines):
    return resolve(pd.DataFrame(list(lines) or [_line()]), masters["coa"], masters["location"],
                   masters["rl"], masters["pc"], masters["service"])


# --- the ordinary line -------------------------------------------------------
def test_an_ordinary_domestic_sale(masters):
    r = run(masters).iloc[0]
    assert r["income_type"] == "Sales revenues"
    assert (r["classification"], r["location"]) == (DEFAULT_CLASSIFICATION, DEFAULT_LOCATION)
    assert r["reporting_line"] == "Sales revenues third parties outside Germany"
    assert (r["dept"], r["pc"]) == (_AGRI, "Auditing Indonesia")
    assert r["total"] == pytest.approx(1_110_000.0)


def test_the_account_code_comes_back_in_the_chart_of_accounts_form(masters):
    """The invoice stores Zahir's short code; the output carries the dashed one."""
    r = run(masters).iloc[0]
    assert r["account_code"] == "4121-10-000"


def test_period_is_the_first_of_the_invoice_month(masters):
    r = run(masters, _line(date="2026-09-30")).iloc[0]
    assert str(r["period"]) == "2026-09-01"


# --- the counterparty master is an exceptions list ---------------------------
def test_an_unlisted_contact_takes_the_default(masters):
    """Most customers are not in the master, and that is the ordinary case."""
    r = run(masters, _line(contact="Someone Not In The Master")).iloc[0]
    assert (r["classification"], r["location"]) == ("third parties", "outside Germany")
    assert r["reporting_line"] == "Sales revenues third parties outside Germany"


def test_an_interbranch_german_contact_changes_the_reporting_line(masters):
    r = run(masters, _line(contact="TUV NORD System Gmbh")).iloc[0]
    assert (r["classification"], r["location"]) == ("intercompany", "Germany")
    assert r["reporting_line"] == "Sales revenues intercompany Germany"


def test_contact_matching_ignores_case_and_spacing(masters):
    r = run(masters, _line(contact="  tuv  nord   system gmbh ")).iloc[0]
    assert r["classification"] == "intercompany"


@pytest.mark.parametrize("stated,expected", [
    ("General", "third parties"), ("Interbranch", "intercompany"),
    ("interbranch", "intercompany"), (None, None), ("Nonsense", None),
])
def test_classification_vocabulary(stated, expected):
    assert classification_of(stated) == expected


@pytest.mark.parametrize("country,expected", [
    ("Germany", "Germany"), ("Indonesia", "outside Germany"),
    ("Singapore", "outside Germany"), (None, None),
])
def test_location_is_germany_or_not(country, expected):
    assert location_of(country) == expected


# --- income type drives the other half of the reporting line -----------------
def test_other_operating_income_lands_on_its_own_line(masters):
    r = run(masters, _line(account_code="41411")).iloc[0]
    assert r["income_type"] == "Other operating income"
    assert r["reporting_line"] == "Other operating income third parties"


def test_a_cost_account_has_no_income_type_and_is_reported(masters):
    """A cost line has no business here; it must surface, not resolve."""
    out = run(masters, _line(account_code="610100"))
    assert pd.isna(out.iloc[0]["income_type"])
    assert pd.isna(out.iloc[0]["reporting_line"])
    bad = unresolved(out)
    assert set(bad["column"]) == {"income_type", "reporting_line"}


def test_a_cost_reporting_line_cannot_be_matched(masters):
    """basis_rl rows without the triple are cost lines and must stay unreachable."""
    out = run(masters)
    assert "Wages and salaries" not in set(out["reporting_line"].dropna())


# --- the representative office rule -----------------------------------------
def test_a_representative_office_sale_moves_to_the_service_department(masters):
    """An office is a place, not a profit centre; the service says who earned it."""
    r = run(masters, _line(department=_MEDAN, dept_code="D08")).iloc[0]
    assert r["dept"] == _IMS
    assert r["dept_div"] == _IMS
    assert r["pc"] == "Auditing Indonesia"      # not "Medan Representative Office"
    assert r["dept_code"] == "D010"             # rewritten to match the department
    # The invoice's own wording is preserved for audit.
    assert r["department"] == _MEDAN


def test_an_ordinary_department_is_never_overridden_by_the_service(masters):
    """The service catalogue disagrees with the invoice on most lines; the
    invoice's department code wins everywhere except the offices."""
    r = run(masters, _line(department=_AGRI, dept_code="D011", service_code="301D0101")).iloc[0]
    assert r["dept"] == _AGRI                   # not the service's _IMS


def test_an_office_sale_with_an_unknown_service_is_reported_not_guessed(masters):
    out = run(masters, _line(department=_MEDAN, dept_code="D08", service_code="999X9999"))
    assert pd.isna(out.iloc[0]["dept"])
    assert "dept" in set(unresolved(out)["column"])


def test_without_a_service_master_office_sales_are_left_alone(masters):
    """Better on the office and visible than silently moved somewhere wrong."""
    out = resolve(pd.DataFrame([_line(department=_MEDAN, dept_code="D08")]),
                  masters["coa"], masters["location"], masters["rl"], masters["pc"],
                  service=None)
    assert out.iloc[0]["dept"] == _MEDAN


# --- unknown department ------------------------------------------------------
def test_an_unknown_department_code_is_reported(masters):
    out = run(masters, _line(dept_code="D999"))
    assert pd.isna(out.iloc[0]["dept"])
    assert "dept" in set(unresolved(out)["column"])


def test_a_clean_run_reports_nothing(masters):
    assert unresolved(run(masters)).empty


# --- output contract ---------------------------------------------------------
def test_final_frame_is_the_stored_column_set(masters):
    out = final_frame(run(masters))
    assert list(out.columns) == OUTPUT_COLUMNS


def test_totals_add_up(masters):
    out = run(masters, _line(), _line(source_line_id="L2", subtotal=500_000.0, vat=55_000.0))
    t = totals(out)
    assert t == {"subtotal": 1_500_000.0, "vat": 165_000.0, "total": 1_665_000.0}


def test_period_of_anchors_every_date_to_the_first():
    s = period_of(pd.Series(["2026-09-01", "2026-09-30", "2026-10-05"]))
    assert [str(x) for x in s] == ["2026-09-01", "2026-09-01", "2026-10-01"]


# --- the service catalogue holds a code, not a name ---------------------------
def test_office_sale_takes_every_name_from_the_pc_master(masters):
    """The catalogue supplies the code; basis_pc supplies all three names.

    The sheet's own department column is unreliable — for the labs it names the
    service ("CTS Lab (Sample Analysis )") — so it must never reach the output.
    """
    masters["service"] = pd.DataFrame([
        {"service_code": "306D0401", "service_name": "CTS (Lab Sample)", "dept_code": "D041"},
    ])
    masters["pc"] = pd.concat([masters["pc"], pd.DataFrame([
        {"dept_code": "D041", "dept": "CTS Laboratory", "div": "CTS Laboratory",
         "pc": "TES Indonesia Lab 1"},
    ])], ignore_index=True)

    r = run(masters, _line(department=_MEDAN, dept_code="D08", service_code="306D0401")).iloc[0]
    assert (r["dept"], r["dept_div"], r["pc"]) == ("CTS Laboratory", "CTS Laboratory", "TES Indonesia Lab 1")
    assert r["dept_code"] == "D041"


def test_office_sale_whose_service_has_no_code_is_reported(masters):
    """A catalogue row the PC master could not resolve must not resolve here."""
    masters["service"] = pd.DataFrame([
        {"service_code": "311D0707", "service_name": "Digital Transformation", "dept_code": None},
    ])
    out = run(masters, _line(department=_MEDAN, dept_code="D08", service_code="311D0707"))
    assert pd.isna(out.iloc[0]["dept"])
    assert "dept" in set(unresolved(out)["column"])


# --- returns ----------------------------------------------------------------
def test_a_return_keeps_its_negative_sign_through_the_rules(masters):
    """A return reverses revenue; the rules resolve it like any other line."""
    r = run(masters, _line(type="sales_return", ref_no="2026-16199 - RETUR",
                           subtotal=-1_000_000.0, vat=-110_000.0)).iloc[0]
    assert r["type"] == "sales_return"
    assert r["total"] == pytest.approx(-1_110_000.0)
    assert r["reporting_line"] == "Sales revenues third parties outside Germany"


def test_a_sale_and_its_return_net_to_nothing(masters):
    out = run(masters,
              _line(),
              _line(type="sales_return", source_line_id="L1_rev",
                    subtotal=-1_000_000.0, vat=-110_000.0))
    assert totals(out) == {"subtotal": 0.0, "vat": 0.0, "total": 0.0}


def test_resolve_supplies_the_provenance_column_when_absent(masters):
    """A caller reading one feed need not set `type`; the frame stays valid."""
    line = _line()
    del line["type"]
    out = final_frame(resolve(pd.DataFrame([line]), masters["coa"], masters["location"],
                              masters["rl"], masters["pc"], masters["service"]))
    assert list(out.columns) == OUTPUT_COLUMNS
    assert pd.isna(out.iloc[0]["type"])


# --- a closed period is locked ------------------------------------------------
def test_writing_a_closed_period_is_refused(monkeypatch):
    """A period signed off for audit must not move because something re-ran it.

    The check sits in load_to_db rather than in the CLI so a caller reaching the
    loader directly is held to the same lock as the cost pipeline's writers.
    """
    import load.sales_distribution as sd
    from load.cost_distribution_period import PeriodClosedError

    def closed(engine, period, action):
        raise PeriodClosedError(f"Period {period} is closed; refusing to {action}.")

    monkeypatch.setattr("load.cost_distribution_period.assert_period_open", closed)
    with pytest.raises(PeriodClosedError, match="refusing to write sales_distribution"):
        sd.load_to_db("AUG-2026", pd.DataFrame(), engine=None)
