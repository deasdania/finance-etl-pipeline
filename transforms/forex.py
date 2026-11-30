from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Tuple


# ============================================================
# REALIZED FOREX
# ============================================================
# On a foreign-currency settlement the invoice was booked at one rate and the
# cash settles at another; the difference is a realized forex gain/loss. The
# source often carries that difference on the Bank Administrative account
# (6924), so on FX documents we reclassify it to the realized forex accounts
# (normalized gl codes). A debit is a loss, a credit is a gain.
REALIZE_FOREX_GAIN_CODE = "8104"
REALIZE_FOREX_GAIN_NAME = "Realize Forex Gain"
REALIZE_FOREX_LOSS_CODE = "9104"
REALIZE_FOREX_LOSS_NAME = "Realize Forex Loss"

# Bank fee the bank deducts on a settlement. On non-FX (IDR) documents the
# balancing difference stays here; on FX documents it is a forex diff instead.
BANK_CHARGE_CODE = "6924"
BANK_CHARGE_NAME = "Bank Administrative"

# Where the auto-balancing residual goes — the counterpart of Zahir's
# "Auto Balance with Rounding Journal" control account, which is set to Various
# Expense. One account for every module and either direction, so our rounding
# lands where the ERP's does instead of being spread over the forex and bank-fee
# accounts and distorting their reconciliation.
#
# This is only for the residual *we* compute. Rounding that Zahir states itself
# arrives as an `others[]` line (usually 8106 Various Income) and is passed
# through on the account the payload names, exactly like any other `others` row.
#
# coa 9107-00-000 -> normalized gl code 9107.
ROUNDING_CODE = "9107"
ROUNDING_NAME = "Various Expense"


def _to_decimal(value: Any) -> Decimal:
    if value is None or value == "":
        return Decimal("0")
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return Decimal("0")


def is_fx_settlement(cash: Dict[str, Any]) -> bool:
    """True when the payment settles in a foreign currency (rate != 1).

    Detected from the cash side: a non-IDR currency code or an exchange rate
    that is neither 1 (base currency) nor 0/absent.
    """
    cash = cash or {}
    currency = ((cash.get("currency") or {}).get("code") or "").upper()
    rate = _to_decimal(cash.get("exchange_rate"))
    return currency not in ("", "IDR") or rate not in (Decimal("0"), Decimal("1"))


def forex_account(is_debit: bool) -> Tuple[str, str]:
    """Resolve (account_code, coa_name) for a realized forex difference.

    A debit posting is a realized loss; a credit posting is a realized gain.
    """
    if is_debit:
        return REALIZE_FOREX_LOSS_CODE, REALIZE_FOREX_LOSS_NAME
    return REALIZE_FOREX_GAIN_CODE, REALIZE_FOREX_GAIN_NAME


# ============================================================
# REALIZED DIFFERENCE ON A SETTLEMENT
# ============================================================
# A foreign invoice is booked at one rate and settled at another, so the ledger
# has to relieve A/R-A/P by what was *booked* and post the gap to realized
# forex. Zahir states both figures on every settled line:
#
#     line.amount / amount_origin          the foreign amount at TODAY's rate
#     line.payable.amount / amount_origin  the same debt at the rate it was BOOKED
#
# so the booked rate is payable.amount / payable.amount_origin, and the amount
# to relieve is this payment's foreign value carried at that rate. Relieving by
# `line.amount` instead — what this pipeline used to do — buries the difference
# in Foreign A/R and Foreign A/P and leaves the forex accounts empty.
#
# Partial payments fall out of this for free: the relief follows the foreign
# amount actually paid, not the whole bill.

def realized_difference(line: Dict[str, Any], settled: Decimal) -> Tuple[Decimal, Decimal]:
    """Return ``(relief, difference)`` for one settled line.

    ``settled`` is the base-currency value the payment side carries for this
    line. ``relief`` is what should come off A/R-A/P; ``difference`` is
    ``settled - relief``, the realized gain or loss, and the two always add back
    to ``settled`` so the entry balances exactly as it did before.

    Both are zero unless the line *and* the debt behind it are genuinely stated
    in a foreign currency. Zahir reuses the ``*_origin`` fields on base-currency
    rows by repeating the rupiah figure in both, and reading that as a rate of 1
    turns a EUR line settling an IDR bill into a spurious multi-million "loss".
    """
    line = line or {}
    payable = line.get("payable") or {}
    booked, booked_origin = _to_decimal(payable.get("amount")), _to_decimal(payable.get("amount_origin"))
    origin = _to_decimal(line.get("amount_origin"))

    foreign_debt = booked_origin != 0 and booked != booked_origin
    foreign_line = origin != 0 and settled != origin
    if not (foreign_debt and foreign_line):
        return settled, Decimal("0")

    booked_rate = booked / booked_origin
    relief = (origin * booked_rate).quantize(Decimal("0.01"))
    return relief, settled - relief
