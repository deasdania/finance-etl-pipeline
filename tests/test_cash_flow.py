"""Cash flow statement — cash_flow.rules and cash_flow.statement."""
from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from cash_flow import rules
from cash_flow.rules import FINANCING, FX, INVESTING, OPERATING
from cash_flow.statement import DIRECT, INDIRECT, backfill_lines, build, capex_shares
from load.cash_flow import months, period_range

BANK, BANK_USD, TRANSFER = "1112-11-000", "1112-12-000", "1112-42-000"
CASH = {BANK, BANK_USD, TRANSFER}
AR, AP, VAT_OUT, VAT_IN = "1121-11-000", "2111-11-000", "2124-11-000", "2124-12-000"
REVENUE, SALARY, DEPRECIATION = "4121-10-000", "6101-00-000", "7102-00-000"
ACCUM_DEPR, EQUIPMENT, WIP = "1211-22-000", "1211-12-000", "1142-14-000"
LEASE_LIAB, FX_GAIN, FX_UNREALISED = "2121-13-000", "8104-00-000", "8105-00-000"


def doc(module, source_id, *lines, purchase_id=None):
    """gl lines of one document; each line is (coa_code, debit, credit)."""
    return [
        {"line_id": f"{source_id}-{i}", "module": module, "type": module + "s",
         "source_id": source_id, "date": date(2026, 9, 15), "account_code": code,
         "coa_code": code, "debit": dr, "credit": cr,
         "purchase_id": purchase_id if code == AP else None}
        for i, (code, dr, cr) in enumerate(lines)
    ]


@pytest.fixture
def ledger():
    """A month small enough to work through by hand (see the expected figures)."""
    return pd.DataFrame(
        # Sale on credit, then a foreign receipt at a better rate than booked.
        doc("sales_invoice", "si1", (AR, 111, 0), (REVENUE, 0, 100), (VAT_OUT, 0, 11))
        + doc("receivable_payment", "rp1", (BANK_USD, 105, 0), (AR, 0, 100), (FX_GAIN, 0, 5))
        # Payroll straight from the bank.
        + doc("cash_out", "co1", (SALARY, 50, 0), (BANK, 0, 50))
        # Depreciation: no cash.
        + doc("manual_journal", "mj1", (DEPRECIATION, 10, 0), (ACCUM_DEPR, 0, 10))
        # Equipment on credit, half of it paid.
        + doc("purchase_invoice", "pi1", (EQUIPMENT, 200, 0), (VAT_IN, 22, 0), (AP, 0, 222))
        + doc("payable_payment", "pp1", (AP, 111, 0), (BANK, 0, 111), purchase_id="pi1")
        # Month-end revaluation of the USD account.
        + doc("manual_journal", "mj2", (BANK_USD, 7, 0), (FX_UNREALISED, 0, 7))
        # Bank to bank through the transfer account: cash on both sides.
        + doc("cash_in", "ci1", (BANK, 30, 0), (TRANSFER, 0, 30))
        # Lease instalment.
        + doc("cash_out", "co2", (LEASE_LIAB, 20, 0), (BANK, 0, 20))
    )


def purchases(ledger):
    return ledger[ledger["module"].isin(["purchase_invoice", "purchase_return"])]


def amounts(cf, method):
    """{(section, line): IDR} for one method."""
    e = cf.entries[cf.entries["method"] == method]
    return {k: v / 100 for k, v in e.groupby(["section", "line"])["amount"].sum().items() if v}


def closing(st):
    return st.iloc[-1]["amount"] / 100


# --- rules --------------------------------------------------------------------
@pytest.mark.parametrize("code, group", [
    ("2121-13-000", "lease_liabilities"),   # longer prefix beats 2121
    ("2121-11-000", "other_liabilities"),
    ("2121-15-000", "tax_payables"),
    ("2124-26-000", "income_tax_payable"),  # beats 2124
    ("2124-23-000", "tax_payables"),
    ("1142-14-000", "fixed_assets"),        # construction in progress
    ("1142-11-000", "other_receivables"),
    ("1211-40-100", "accumulated_depreciation"),
    ("1211-30-200", "right_of_use"),
    ("2311-12-000", "group_loan"),
    ("8101-00-000", "interest_received"),
    ("8106-00-000", "other_income_expense"),
    ("6924-00-000", "operating_costs"),
    ("6201-00-000", "personnel"),
])
def test_group_of_longest_prefix(code, group):
    assert rules.group_of(code).key == group


def test_group_of_unknown():
    assert rules.group_of(None) is rules.UNKNOWN
    assert rules.group_of("") is rules.UNKNOWN


def test_settlement_fx_follows_the_settlement():
    fx = rules.GROUPS_BY_KEY["forex"]
    assert rules.direct_line(fx, "receivable_payment", 5) == (OPERATING, rules.RECEIPTS_CUSTOMERS)
    assert rules.direct_line(fx, "payable_payment", -5) == (OPERATING, rules.PAY_SUPPLIERS)
    assert rules.direct_line(fx, "manual_journal", 5) == (FX, rules.FX_EFFECT)


def test_fixed_asset_credit_is_a_disposal():
    fa = rules.GROUPS_BY_KEY["fixed_assets"]
    assert rules.direct_line(fa, "cash_out", -1) == (INVESTING, rules.PURCHASE_PPE)
    assert rules.direct_line(fa, "cash_in", 1) == (INVESTING, rules.DISPOSAL_PPE)


# --- capex look-through -------------------------------------------------------
def test_capex_share_excludes_vat(ledger):
    assert capex_shares(purchases(ledger)) == {"pi1": pytest.approx(200 / 222)}


def test_capex_share_counts_construction_in_progress():
    lines = pd.DataFrame(doc("purchase_invoice", "pi2", (WIP, 100, 0), (SALARY, 100, 0), (AP, 0, 200)))
    assert capex_shares(lines) == {"pi2": pytest.approx(0.5)}


def test_no_capex_share_without_fixed_assets():
    lines = pd.DataFrame(doc("purchase_invoice", "pi3", (SALARY, 100, 0), (AP, 0, 100)))
    assert capex_shares(lines) == {}


# --- the statement ------------------------------------------------------------
def test_direct_method(ledger):
    cf = build(ledger, CASH, capex_shares(purchases(ledger)), opening=1_000_00)
    assert amounts(cf, DIRECT) == {
        (OPERATING, rules.RECEIPTS_CUSTOMERS): 105,   # A/R 100 + realised FX 5
        (OPERATING, rules.PAY_EMPLOYEES): -50,
        (OPERATING, rules.PAY_SUPPLIERS): -11,        # the VAT share of the payment
        (INVESTING, rules.PURCHASE_PPE): -100,        # 200/222 of 111
        (FINANCING, rules.LEASE_PAYMENTS): -20,
        (FX, rules.FX_EFFECT): 7,
    }
    assert closing(cf.direct) == 1_000 - 69


def test_indirect_method(ledger):
    cf = build(ledger, CASH, capex_shares(purchases(ledger)), opening=1_000_00)
    assert amounts(cf, INDIRECT) == {
        # 100 revenue + 5 realised + 7 unrealised − 50 salary − 10 depreciation
        (OPERATING, rules.NET_PROFIT): 52,
        (OPERATING, rules.ADJ_DEPRECIATION): 10,
        (OPERATING, rules.ADJ_FX_CASH): -7,
        (OPERATING, rules.D_TRADE_REC): -11,          # 111 billed, 100 collected
        (OPERATING, rules.D_TAX_PAY): -11,            # 11 output − 22 input VAT
        (OPERATING, rules.D_TRADE_PAY): 11,           # VAT part of A/P: 22 booked, 11 paid
        (INVESTING, rules.PURCHASE_PPE): -100,
        (FINANCING, rules.LEASE_PAYMENTS): -20,
        (FX, rules.FX_EFFECT): 7,
    }
    assert closing(cf.indirect) == 1_000 - 69


def test_both_methods_reconcile(ledger):
    cf = build(ledger, CASH, capex_shares(purchases(ledger)))
    assert cf.ok, cf.checks
    assert cf.checks["direct total = movement on cash accounts"]["expected"] == -69_00


def test_equipment_bought_on_credit_moves_nothing_until_paid(ledger):
    """The invoice's fixed asset and its capex A/P cancel: no adjustment line."""
    cf = build(ledger, CASH, capex_shares(purchases(ledger)))
    assert (OPERATING, rules.ADJ_FIXED_ASSETS) not in amounts(cf, INDIRECT)


def test_without_look_through_the_payment_is_operating(ledger):
    cf = build(ledger, CASH, capex_share={})
    direct = amounts(cf, DIRECT)
    assert (INVESTING, rules.PURCHASE_PPE) not in direct
    assert direct[(OPERATING, rules.PAY_SUPPLIERS)] == -111
    assert cf.ok


def test_bank_transfer_is_not_a_cash_flow(ledger):
    cf = build(ledger, CASH, capex_shares(purchases(ledger)))
    assert not (cf.entries["doc"] == "cash_ins|ci1").any()


def test_unbalanced_document_lands_on_rounding(ledger):
    off = pd.DataFrame(doc("cash_out", "co3", (SALARY, 10.01, 0), (BANK, 0, 10)))
    cf = build(pd.concat([ledger, off]), CASH, capex_shares(purchases(ledger)))
    assert amounts(cf, DIRECT)[(OPERATING, rules.ROUNDING)] == pytest.approx(0.01)
    assert amounts(cf, INDIRECT)[(OPERATING, rules.ROUNDING)] == pytest.approx(0.01)
    assert cf.ok


def test_unmatched_account_fails_the_check(ledger):
    stray = pd.DataFrame(doc("cash_out", "co4", (None, 5, 0), (BANK, 0, 5)))
    cf = build(pd.concat([ledger, stray]), CASH, capex_shares(purchases(ledger)))
    assert amounts(cf, DIRECT)[(OPERATING, rules.UNCLASSIFIED)] == -5
    assert not cf.checks["no unclassified accounts"]["ok"]
    assert cf.checks["direct total = movement on cash accounts"]["ok"]


def test_every_layout_line_is_printed(ledger):
    cf = build(ledger, CASH, capex_shares(purchases(ledger)))
    labels = set(cf.indirect["label"])
    for section in rules.SECTION_ORDER:
        for _, lines in rules.INDIRECT_LAYOUT[section]:
            assert set(lines) <= labels


# --- revenue backfill ---------------------------------------------------------
def revenue_rows(*rows):
    return pd.DataFrame([{"period": date(2026, m, 1), "coa_code": code,
                          "account_name": "Certificate Of System (D)", "amount": amount, "vat": vat}
                         for m, code, amount, vat in rows])


def test_backfill_is_a_balanced_month_end_journal():
    lines = backfill_lines(revenue_rows((2, REVENUE, 100, 11)))
    assert set(lines["date"]) == {date(2026, 2, 28)}
    legs = {r.coa_code: (r.debit, r.credit) for r in lines.itertuples()}
    assert legs == {AR: (111, 0), REVENUE: (0, 100), VAT_OUT: (0, 11)}


def test_backfill_skips_zero_rows_and_zero_vat():
    lines = backfill_lines(revenue_rows((1, REVENUE, 0, 0), (2, REVENUE, 100, 0)))
    assert sorted(lines["coa_code"]) == [AR, REVENUE]


def test_backfill_completes_profit_and_receivables(ledger):
    """Revenue the ledger lacks: profit and A/R move, cash does not."""
    rows = revenue_rows((9, REVENUE, 1000, 110))
    before = build(ledger, CASH, capex_shares(purchases(ledger)))
    after = build(pd.concat([ledger, backfill_lines(rows)], ignore_index=True),
                  CASH, capex_shares(purchases(ledger)))
    b, a = amounts(before, INDIRECT), amounts(after, INDIRECT)
    assert a[(OPERATING, rules.NET_PROFIT)] - b[(OPERATING, rules.NET_PROFIT)] == 1000
    assert a[(OPERATING, rules.D_TRADE_REC)] - b[(OPERATING, rules.D_TRADE_REC)] == -1110
    assert a[(OPERATING, rules.D_TAX_PAY)] - b[(OPERATING, rules.D_TAX_PAY)] == 110
    assert amounts(after, DIRECT) == amounts(before, DIRECT)
    assert after.ok


# --- periods ------------------------------------------------------------------
def test_months():
    assert months("JAN-2026", "MAR-2026") == [date(2026, 1, 1), date(2026, 2, 1), date(2026, 3, 1)]


def test_period_range_single_month():
    assert period_range("feb-2026") == (date(2026, 2, 1), date(2026, 2, 28), "FEB-2026")


def test_period_range_year_to_date():
    assert period_range("SEP-2026", "JAN-2026") == (
        date(2026, 1, 1), date(2026, 9, 30), "JAN-2026_to_SEP-2026")


def test_period_range_rejects_reversed_range():
    with pytest.raises(ValueError):
        period_range("JAN-2026", "SEP-2026")
