"""Cash flow classification — which line of the statement each account feeds.

Pure: no database, no IO. `cash_flow.statement` applies these rules to gl lines.

Cash and cash equivalents are the accounts the chart of accounts itself puts on
that reporting line (petty cash 1111, banks 1112 — including the inter-account
transfer clearing account, so a bank-to-bank transfer nets to nothing). Every
other account belongs to one group below, and the group answers two questions:

``direct``
    When the account is the *counterpart of cash* in a document — what was the
    cash for? A receivable_payment crediting 1121 is a receipt from a customer;
    a cash_out debiting 1211 is a purchase of equipment.

``indirect``
    When the account moves *without* cash, or its cash movement is operating —
    which reconciling line does that movement belong on? P&L accounts carry
    ``None``: they all land in net profit.

Groups match on the dashed ``coa_code`` (the reconciled coa key gl carries) and
the longest prefix wins, so "2121-13" (lease liability) beats "2121" (other
liabilities) regardless of order.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

OPERATING, INVESTING, FINANCING, FX = "operating", "investing", "financing", "fx"

SECTION_TITLES = {
    OPERATING: "Cash flows from operating activities",
    INVESTING: "Cash flows from investing activities",
    FINANCING: "Cash flows from financing activities",
    FX: "Effect of exchange rate changes on cash and cash equivalents",
}

# coa.reporting_line that defines cash. Read from the master, not hard-coded
# prefixes, so a new bank account is picked up the day it is added to coa.
CASH_REPORTING_LINE = "Cash and cash equivalents"

# --- direct method lines ------------------------------------------------------
RECEIPTS_CUSTOMERS = "Receipts from customers"
PAY_SUPPLIERS = "Payments to suppliers and for operating expenses"
PAY_EMPLOYEES = "Payments to and on behalf of employees"
INCOME_TAX = "Income taxes paid"
OTHER_TAXES = "VAT and withholding taxes paid"
INTEREST_RECEIVED = "Interest received, net of tax"
INTEREST_PAID = "Interest paid"
OTHER_OPERATING = "Other operating receipts/(payments)"
PURCHASE_PPE = "Purchase of property and equipment"
DISPOSAL_PPE = "Proceeds from disposal of property and equipment"
LEASE_PAYMENTS = "Payment of lease liabilities"
GROUP_LOAN = "Intercompany loan TUV NORD AG"
EQUITY = "Capital contributions/(dividends paid)"
FX_EFFECT = "Exchange differences on cash and cash equivalents"

# --- indirect method lines ----------------------------------------------------
NET_PROFIT = "Net profit/(loss) for the period"
ADJ_DEPRECIATION = "Depreciation and amortisation"
ADJ_LEASES = "Non-cash movements in leases (IFRS 16)"
ADJ_GROUP_LOAN = "Unrealised FX and other non-cash movements on intercompany loan"
ADJ_FIXED_ASSETS = "Non-cash movements in property and equipment"
ADJ_DEFERRED_TAX = "Deferred tax"
ADJ_EQUITY = "Non-cash equity movements"
ADJ_FX_CASH = "Unrealised FX (gain)/loss on cash and cash equivalents"
ADJ_DISPOSAL = "(Gain)/loss on disposal of property and equipment"
D_TRADE_REC = "(Increase)/decrease in trade receivables"
D_INVENTORIES = "(Increase)/decrease in inventories"
D_OTHER_REC = "(Increase)/decrease in other receivables, prepayments and deposits"
D_TAX_ASSETS = "(Increase)/decrease in prepaid taxes"
D_TRADE_PAY = "Increase/(decrease) in trade payables"
D_EMPLOYEE = "Increase/(decrease) in employee benefit liabilities"
D_TAX_PAY = "Increase/(decrease) in tax payables"
D_OTHER_LIAB = "Increase/(decrease) in other liabilities and customer deposits"

# --- both ---------------------------------------------------------------------
ROUNDING = "Rounding differences"
UNCLASSIFIED = "Unclassified accounts"


@dataclass(frozen=True)
class Group:
    key: str
    prefixes: tuple[str, ...]
    direct: tuple[str, str]
    indirect: Optional[tuple[str, str]]  # None = P&L, lands in net profit

    @property
    def is_pl(self) -> bool:
        return self.indirect is None


GROUPS: tuple[Group, ...] = (
    # --- assets
    Group("trade_receivables", ("1121",), (OPERATING, RECEIPTS_CUSTOMERS), (OPERATING, D_TRADE_REC)),
    Group("inventories", ("1131",), (OPERATING, PAY_SUPPLIERS), (OPERATING, D_INVENTORIES)),
    Group("other_receivables", ("1141", "1142", "1146"), (OPERATING, OTHER_OPERATING), (OPERATING, D_OTHER_REC)),
    Group("prepayments", ("1143",), (OPERATING, PAY_SUPPLIERS), (OPERATING, D_OTHER_REC)),
    Group("income_tax_assets", ("1144",), (OPERATING, INCOME_TAX), (OPERATING, D_TAX_ASSETS)),
    Group("deferred_tax", ("1145",), (OPERATING, INCOME_TAX), (OPERATING, ADJ_DEFERRED_TAX)),
    # 1142-14 "Work In Progress" is construction in progress — fit-outs and lab
    # equipment bought on instalments, capitalised into 1211 when complete — so
    # paying for it is investing, and capitalising it moves nothing.
    Group("fixed_assets", ("1211-11", "1211-12", "1142-14"), (INVESTING, PURCHASE_PPE), (OPERATING, ADJ_FIXED_ASSETS)),
    Group("accumulated_depreciation", ("1211-21", "1211-22", "1211-40"),
          (INVESTING, DISPOSAL_PPE), (OPERATING, ADJ_DEPRECIATION)),
    Group("right_of_use", ("1211-30",), (FINANCING, LEASE_PAYMENTS), (OPERATING, ADJ_LEASES)),
    # --- liabilities
    Group("trade_payables", ("2111",), (OPERATING, PAY_SUPPLIERS), (OPERATING, D_TRADE_PAY)),
    Group("other_liabilities", ("2121", "2123", "2125"), (OPERATING, OTHER_OPERATING), (OPERATING, D_OTHER_LIAB)),
    Group("lease_liabilities", ("2121-13", "2311-15"), (FINANCING, LEASE_PAYMENTS), (OPERATING, ADJ_LEASES)),
    Group("tax_payables", ("2121-15", "2124"), (OPERATING, OTHER_TAXES), (OPERATING, D_TAX_PAY)),
    # PPh 25 instalments are corporate income tax, not a withholding on others.
    Group("income_tax_payable", ("2124-26",), (OPERATING, INCOME_TAX), (OPERATING, D_TAX_PAY)),
    Group("employee_liabilities", ("2122", "2311-13"), (OPERATING, PAY_EMPLOYEES), (OPERATING, D_EMPLOYEE)),
    # The parent's long-term balance, revalued monthly through 9105 — a loan,
    # not trade, so its cash movements are financing.
    Group("group_loan", ("2311-12",), (FINANCING, GROUP_LOAN), (OPERATING, ADJ_GROUP_LOAN)),
    # --- equity
    Group("equity", ("3",), (FINANCING, EQUITY), (OPERATING, ADJ_EQUITY)),
    # --- profit & loss
    Group("revenue", ("4",), (OPERATING, RECEIPTS_CUSTOMERS), None),
    Group("operating_costs", ("5", "64", "65", "66", "67", "68", "69", "7"), (OPERATING, PAY_SUPPLIERS), None),
    Group("personnel", ("61", "62", "63"), (OPERATING, PAY_EMPLOYEES), None),
    Group("interest_received", ("8101", "9106"), (OPERATING, INTEREST_RECEIVED), None),
    Group("interest_paid", ("9102", "9103"), (OPERATING, INTEREST_PAID), None),
    Group("forex", ("8104", "8105", "9104", "9105"), (FX, FX_EFFECT), None),
    Group("disposal_gain", ("8109",), (INVESTING, DISPOSAL_PPE), None),
    Group("other_income_expense", ("8", "9"), (OPERATING, OTHER_OPERATING), None),
)

GROUPS_BY_KEY = {g.key: g for g in GROUPS}

# An account no rule knows. Treated as balance sheet so its movement shows up as
# its own line in both methods rather than vanishing into net profit.
UNKNOWN = Group("unclassified", (), (OPERATING, UNCLASSIFIED), (OPERATING, UNCLASSIFIED))

# Exchange differences inside a settlement are part of what the customer paid or
# what the supplier was paid (A/R-A/P relieve at the booking rate, the
# difference goes to 8104/9104 — transforms/forex.py). Only exchange differences
# booked against cash itself (bank revaluation) are the IAS 7 FX effect.
FX_BY_MODULE = {
    "receivable_payment": (OPERATING, RECEIPTS_CUSTOMERS),
    "payable_payment": (OPERATING, PAY_SUPPLIERS),
}

# A P&L line whose cash is presented outside operating (gain on disposal,
# revaluation of a bank account) is still in net profit, so the indirect method
# backs it out of operating under this label.
RECLASS_LABELS = {
    FX_EFFECT: ADJ_FX_CASH,
    DISPOSAL_PPE: ADJ_DISPOSAL,
}


def group_of(coa_code) -> Group:
    """Longest-prefix match of a dashed coa code; UNKNOWN when nothing matches."""
    if not coa_code:
        return UNKNOWN
    code = str(coa_code)
    best, best_len = UNKNOWN, 0
    for g in GROUPS:
        for p in g.prefixes:
            if code.startswith(p) and len(p) > best_len:
                best, best_len = g, len(p)
    return best


def direct_line(group: Group, module: str, value: int) -> tuple[str, str]:
    """(section, line) a counterpart of cash feeds in the direct method.

    ``value`` is the line's credit − debit: positive is cash coming in.
    """
    if group.key == "forex":
        return FX_BY_MODULE.get(module, group.direct)
    if group.key == "fixed_assets" and value > 0:
        return (INVESTING, DISPOSAL_PPE)
    return group.direct


def reclass_label(direct: tuple[str, str]) -> str:
    """Operating adjustment that backs a non-operating P&L line out of net profit."""
    section, line = direct
    return RECLASS_LABELS.get(line, f"Presented in {section}: {line}")


# --- statement layouts --------------------------------------------------------
# (subheading, lines). Every line is printed even when zero, so two months read
# side by side; a line not listed here (e.g. a generic reclass) is appended to
# its section by the statement builder.
DIRECT_LAYOUT = {
    OPERATING: [(None, [RECEIPTS_CUSTOMERS, PAY_SUPPLIERS, PAY_EMPLOYEES, INCOME_TAX,
                        OTHER_TAXES, INTEREST_RECEIVED, INTEREST_PAID, OTHER_OPERATING,
                        ROUNDING, UNCLASSIFIED])],
    INVESTING: [(None, [PURCHASE_PPE, DISPOSAL_PPE])],
    FINANCING: [(None, [LEASE_PAYMENTS, GROUP_LOAN, EQUITY])],
    FX: [(None, [FX_EFFECT])],
}

INDIRECT_LAYOUT = {
    OPERATING: [
        (None, [NET_PROFIT]),
        ("Adjustments for non-cash items", [
            ADJ_DEPRECIATION, ADJ_LEASES, ADJ_GROUP_LOAN, ADJ_FIXED_ASSETS,
            ADJ_DEFERRED_TAX, ADJ_EQUITY, ADJ_FX_CASH, ADJ_DISPOSAL,
        ]),
        ("Changes in working capital", [
            D_TRADE_REC, D_INVENTORIES, D_OTHER_REC, D_TAX_ASSETS,
            D_TRADE_PAY, D_EMPLOYEE, D_TAX_PAY, D_OTHER_LIAB,
        ]),
        (None, [ROUNDING, UNCLASSIFIED]),
    ],
    INVESTING: DIRECT_LAYOUT[INVESTING],
    FINANCING: DIRECT_LAYOUT[FINANCING],
    FX: DIRECT_LAYOUT[FX],
}

SECTION_ORDER = (OPERATING, INVESTING, FINANCING)
