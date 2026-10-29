"""Tests for ETL sales modules wrappers and config routing."""

from __future__ import annotations

import json
from decimal import Decimal

import pytest

from load.module_loader_config import MODULE_LOADER_CONFIG
from load.sales_base_loader import process_source_records
from load.sales_module_loader import process_records_by_module
from transforms.coa_master import resolve_account, set_coa_master, unresolved_codes
from transforms.manual_journal import transform_manual_journal_source_record
from transforms.payable_payment import transform_payable_payment_source_record
from transforms.purchase_invoice import transform_purchase_invoice_source_record
from transforms.purchase_return import transform_purchase_return_source_record
from transforms.receivable_payment import transform_receivable_payment_source_record
from transforms.sales_invoice import transform_sales_invoice_source_record
from transforms.sales_return import transform_sales_return_source_record


def _make_manual_journal_source_record(overrides=None):
    data = {
        "end_point": "manual_journals",
        "data": {
            "id": "MJ-1",
            "number": "PROV.2026-06-01",
            "date": "2026-06-01",
            "description": "Depreciation - June 2026",
            "status": "approved",
            "department": {"code": "A00", "name": "Head Quarter"},
            "project": {"code": "N/A", "name": "N/A"},
            "created": {"user": {"name": "Muhammad Ghifari"}, "time": "2026-06-05T06:50:53+00:00"},
            "line_items": [
                {
                    "id": "mj-line-1",
                    "account": {"code": "7102", "name": "Depreciation Of Own Assets"},
                    "department": {"name": "Board of Directors"},
                    "currency": {"code": "IDR"},
                    "exchange_rate": 1,
                    "debit_origin": 100000,
                    "debit": 100000,
                    "credit_origin": 0,
                    "credit": 0,
                },
                {
                    "id": "mj-line-2",
                    "account": {"code": "211000", "name": "Accumulated Depreciation"},
                    "currency": {"code": "IDR"},
                    "exchange_rate": 1,
                    "debit_origin": 0,
                    "debit": 0,
                    "credit_origin": 100000,
                    "credit": 100000,
                },
            ],
        },
    }

    payload = data if overrides is None else {**data, **overrides}
    return {
        "callback_id": 1000,
        "body": json.dumps(payload),
        "created_at": "2026-06-01 06:50:53",
    }


def _make_sales_invoice_source_record(overrides=None):
    data = {
        "end_point": "sales_invoices",
        "data": {
            "id": "INV-1",
            "number": "SI-001",
            "date": "2026-03-10",
            "customer": {"name": "PT Customer"},
            "currency": {"code": "IDR"},
            "exchange_rate": 1,
            "status": "posted",
            "payments": [
                {
                    "id": "pay-1",
                    "amount": 111000,
                    "account": {"id": "ar-1", "code": "110101", "name": "Accounts Receivable"},
                }
            ],
            "line_items": [
                {
                    "id": "line-1",
                    "description": "Item A",
                    "subtotal_after_discount": 100000,
                    "account": {"code": "410100", "name": "Sales Revenue"},
                    "taxes": [
                        {"id": "tax-1", "code": "PPN 11%", "name": "PPN 11%", "amount": 11000}
                    ],
                }
            ],
        },
    }

    payload = data if overrides is None else {**data, **overrides}
    return {
        "callback_id": 1001,
        "body": json.dumps(payload),
        "created_at": "2026-03-10 10:00:00",
    }


def _make_receivable_payment_source_record(overrides=None):
    data = {
        "end_point": "receivable_payments",
        "data": {
            "id": "RP-1",
            "number": "RP-001",
            "date": "2026-03-11",
            "customer": {"name": "PT Customer"},
            "currency": {"code": "IDR"},
            "exchange_rate": 1,
            "status": "posted",
            "cash": {
                "amount": 100000,
                "account": {"id": "cash-1", "code": "110201", "name": "Bank"},
            },
            "line_items": [
                {
                    "id": "line-1",
                    "invoice": {"id": "INV-1", "number": "SI-001", "date": "2026-03-10"},
                    "payable": {
                        "account": {"code": "110101", "name": "Accounts Receivable"},
                        "amount": 100000,
                    },
                    "payment": {"amount": 100000},
                    "discount": {"amount": 0},
                }
            ],
        },
    }

    payload = data if overrides is None else {**data, **overrides}
    return {
        "callback_id": 1002,
        "body": json.dumps(payload),
        "created_at": "2026-03-11 11:00:00",
    }


def _make_sales_return_source_record(overrides=None):
    data = {
        "end_point": "sales_returns",
        "data": {
            "id": "SR-1",
            "number": "SR-001",
            "date": "2026-03-12",
            "customer": {"name": "PT Customer"},
            "currency": {"code": "IDR"},
            "exchange_rate": 1,
            "status": "posted",
            "parent_memo": {"id": "INV-1", "number": "SI-001", "date": "2026-03-10"},
            "line_items": [
                {
                    "id": "line-1",
                    "description": "Returned item",
                    "subtotal_after_discount": 100000,
                    "account": {"code": "410100", "name": "Sales Revenue"},
                    "taxes": [
                        {"id": "tax-1", "code": "PPN 11%", "name": "PPN 11%", "amount": 11000}
                    ],
                }
            ],
            "payments": [
                {
                    "id": "pay-1",
                    "amount": 111000,
                    "account": {"code": "110101", "name": "Accounts Receivable"},
                }
            ],
        },
    }

    payload = data if overrides is None else {**data, **overrides}
    return {
        "callback_id": 1003,
        "body": json.dumps(payload),
        "created_at": "2026-03-12 12:00:00",
    }


def _make_purchase_invoice_source_record(overrides=None):
    data = {
        "end_point": "purchase_invoices",
        "data": {
            "id": "PI-1",
            "number": "PI-001",
            "date": "2026-03-13",
            "vendor": {"name": "PT Vendor"},
            "currency": {"code": "IDR"},
            "exchange_rate": 1,
            "status": "posted",
            "payments": [
                {
                    "id": "pay-1",
                    "amount": 111000,
                    "account": {"id": "ap-1", "code": "210101", "name": "Accounts Payable"},
                }
            ],
            "line_items": [
                {
                    "id": "line-1",
                    "description": "Raw material",
                    "subtotal_after_discount": 100000,
                    "account": {"code": "510100", "name": "Purchases"},
                    "taxes": [
                        {"id": "tax-1", "code": "PPN 11%", "name": "PPN 11%", "amount": 11000}
                    ],
                }
            ],
        },
    }

    payload = data if overrides is None else {**data, **overrides}
    return {
        "callback_id": 1004,
        "body": json.dumps(payload),
        "created_at": "2026-03-13 13:00:00",
    }


def _make_payable_payment_source_record(overrides=None):
    data = {
        "end_point": "payable_payments",
        "data": {
            "id": "PP-1",
            "number": "PP-001",
            "date": "2026-03-14",
            "vendor": {"name": "PT Vendor"},
            "currency": {"code": "IDR"},
            "exchange_rate": 1,
            "status": "posted",
            "cash": {
                "amount": 100000,
                "account": {"id": "cash-1", "code": "110201", "name": "Bank"},
            },
            "line_items": [
                {
                    "id": "line-1",
                    "invoice": {"id": "PI-1", "number": "PI-001", "date": "2026-03-13"},
                    "payable": {
                        "account": {"code": "210101", "name": "Accounts Payable"},
                        "amount": 100000,
                    },
                    "payment": {"amount": 100000},
                    "discount": {"amount": 0},
                }
            ],
        },
    }

    payload = data if overrides is None else {**data, **overrides}
    return {
        "callback_id": 1005,
        "body": json.dumps(payload),
        "created_at": "2026-03-14 14:00:00",
    }


def _make_purchase_return_source_record(overrides=None):
    data = {
        "end_point": "purchase_returns",
        "data": {
            "id": "PR-1",
            "number": "PR-001",
            "date": "2026-03-15",
            "vendor": {"name": "PT Vendor"},
            "currency": {"code": "IDR"},
            "exchange_rate": 1,
            "status": "posted",
            "parent_memo": {"id": "PI-1", "number": "PI-001", "date": "2026-03-13"},
            "line_items": [
                {
                    "id": "line-1",
                    "description": "Returned material",
                    "subtotal_after_discount": 100000,
                    "account": {"code": "510100", "name": "Purchases"},
                    "taxes": [
                        {"id": "tax-1", "code": "PPN 11%", "name": "PPN 11%", "amount": 11000}
                    ],
                }
            ],
            "payments": [
                {
                    "id": "pay-1",
                    "amount": 111000,
                    "account": {"code": "210101", "name": "Accounts Payable"},
                }
            ],
        },
    }

    payload = data if overrides is None else {**data, **overrides}
    return {
        "callback_id": 1006,
        "body": json.dumps(payload),
        "created_at": "2026-03-15 15:00:00",
    }


# --- sales_invoice: foreign currency ------------------------------------------
def _sales_invoice_in_usd():
    """2026-16801 in miniature: a USD invoice at 17,796.

    Zahir states the line in the transaction currency (USD 1,901 + USD 209.11 tax)
    and the payment in base currency (Rp 37,551,517.56). Read literally the two
    sides differ by a factor of the exchange rate.
    """
    rec = _make_sales_invoice_source_record()
    payload = json.loads(rec["body"])
    data = payload["data"]
    data["currency"] = {"code": "USD"}
    data["exchange_rate"] = 17796
    data["payments"] = [{
        "id": "pay-1", "amount": 37551517.56, "exchange_rate": 17796,
        "account": {"id": "ar-1", "code": "112111", "name": "Domestic A/R"},
    }]
    data["line_items"] = [{
        "id": "line-1", "description": "CoSys (IB) FSSC",
        "subtotal_before_discount": 1901, "subtotal_after_discount": 1901,
        "account": {"code": "41111", "name": "Certificate Of System (IB)"},
        "product": {"code": "311D0736", "name": "CoSys (IB) FSSC"},
        "taxes": [{"id": "tax-1", "code": "PPN 11%", "name": "PPN 11%", "amount": 209.11}],
    }]
    rec["body"] = json.dumps(payload)
    return rec


def test_a_foreign_currency_invoice_balances_in_base_currency():
    """The line side must be converted, or the entry is rejected as unbalanced.

    sales_invoice was the only line-item transform that skipped this, which is
    why every USD and EUR invoice failed to load.
    """
    rows = transform_sales_invoice_source_record(_sales_invoice_in_usd())

    debit = sum(r["debit"] for r in rows)
    credit = sum(r["credit"] for r in rows)
    assert debit == credit, "a converted entry must balance"
    assert debit == Decimal("37551517.56")

    revenue = [r for r in rows if r["account_code"] == "41111"][0]
    assert revenue["credit"] == Decimal("1901") * Decimal("17796")   # 33,830,196
    tax = [r for r in rows if str(r["source_line_id"]).endswith("_tax")][0]
    assert tax["credit"] == Decimal("209.11") * Decimal("17796")


def test_a_base_currency_invoice_is_unchanged_by_the_conversion():
    """Rate 1 must leave an IDR invoice exactly as it was."""
    rows = transform_sales_invoice_source_record(_sales_invoice_with_product())
    revenue = [r for r in rows if r["account_code"] == "410100"][0]
    assert revenue["credit"] == Decimal("100000")


# --- sales_invoice: the service each line sold -------------------------------
def _sales_invoice_with_product():
    """Two service lines, so the pair cannot pass by accident on a single row."""
    rec = _make_sales_invoice_source_record()
    payload = json.loads(rec["body"])
    lines = payload["data"]["line_items"]
    lines[0]["product"] = {"id": "p-1", "code": "306D0401", "name": "CTS (Lab Sample)"}
    lines[0]["subtotal_before_discount"] = 100000
    lines.append({
        "id": "line-2",
        "description": "Item B",
        "subtotal_before_discount": 50000,
        "subtotal_after_discount": 50000,
        "account": {"code": "412910", "name": "Travel Reimbursement (D)"},
        "product": {"id": "p-2", "code": "309D0101", "name": "Travel R (D)"},
        "taxes": [],
    })
    payload["data"]["payments"][0]["amount"] = 161000
    rec["body"] = json.dumps(payload)
    return rec


def _by_account(rows, code):
    return [r for r in rows if r["account_code"] == code]


def test_sales_invoice_line_carries_its_service():
    rows = transform_sales_invoice_source_record(_sales_invoice_with_product())

    rev = _by_account(rows, "410100")[0]
    assert (rev["service_code"], rev["service_name"]) == ("306D0401", "CTS (Lab Sample)")

    other = _by_account(rows, "412910")[0]
    assert (other["service_code"], other["service_name"]) == ("309D0101", "Travel R (D)")


def test_sales_invoice_tax_row_inherits_the_line_service():
    """A tax belongs to the line item that bore it, so it names the same service."""
    rows = transform_sales_invoice_source_record(_sales_invoice_with_product())
    tax = [r for r in rows if str(r["source_line_id"]).endswith("_tax")]
    assert tax, "expected a tax row"
    assert all(r["service_code"] == "306D0401" for r in tax)


def test_sales_invoice_receivable_row_has_no_service():
    """The A/R row is raised from payments[] and settles the document, not a service."""
    rows = transform_sales_invoice_source_record(_sales_invoice_with_product())
    ar = _by_account(rows, "110101")
    assert ar
    assert all(r["service_code"] is None and r["service_name"] is None for r in ar)


def test_sales_invoice_without_a_product_leaves_the_service_blank():
    """Older payloads carry no `product`; the columns stay empty rather than guess."""
    rows = transform_sales_invoice_source_record(_make_sales_invoice_source_record())
    assert all(r["service_code"] is None for r in rows)


def test_service_columns_are_loadable_for_sales_invoice():
    """The loader must accept and refresh them, or the transform writes into a void."""
    cfg = MODULE_LOADER_CONFIG["sales_invoice"]
    assert {"service_code", "service_name"} <= set(cfg["allowed_columns"])
    assert {"service_code", "service_name"} <= set(cfg["update_columns"])


class TestTransformSourceRecord:
    def test_sales_invoice_source_record(self):
        source_record = _make_sales_invoice_source_record()
        rows = transform_sales_invoice_source_record(source_record)

        assert rows
        assert all(row["type"] == "sales_invoices" for row in rows)
        assert all(row["raw_callback_id"] == "1001" for row in rows)
        assert all(row["raw_created_at"] == "2026-03-10 10:00:00" for row in rows)

    def test_receivable_payment_source_record(self):
        source_record = _make_receivable_payment_source_record()
        rows = transform_receivable_payment_source_record(source_record)

        assert rows
        assert all(row["type"] == "receivable_payments" for row in rows)
        assert any(row.get("sales_ref_no") == "SI-001" for row in rows)
        assert all(row["raw_callback_id"] == "1002" for row in rows)

    def test_sales_return_source_record(self):
        source_record = _make_sales_return_source_record()
        rows = transform_sales_return_source_record(source_record)

        assert rows
        assert all(row["type"] == "sales_returns" for row in rows)
        assert any(row.get("sales_ref_no") == "SI-001" for row in rows)
        assert all(row["raw_callback_id"] == "1003" for row in rows)

    def test_manual_journal_source_record(self):
        source_record = _make_manual_journal_source_record()
        rows = transform_manual_journal_source_record(source_record)

        assert rows
        assert all(row["type"] == "manual_journals" for row in rows)
        assert all(row["raw_callback_id"] == "1000" for row in rows)
        assert sum(row["debit"] for row in rows) == sum(row["credit"] for row in rows)
        assert {row["source_line_id"] for row in rows} == {"mj-line-1", "mj-line-2"}

    def test_purchase_invoice_source_record(self):
        source_record = _make_purchase_invoice_source_record()
        rows = transform_purchase_invoice_source_record(source_record)

        assert rows
        assert all(row["type"] == "purchase_invoices" for row in rows)
        assert all(row["raw_callback_id"] == "1004" for row in rows)
        assert all(row["raw_created_at"] == "2026-03-13 13:00:00" for row in rows)

    def test_payable_payment_source_record(self):
        source_record = _make_payable_payment_source_record()
        rows = transform_payable_payment_source_record(source_record)

        assert rows
        assert all(row["type"] == "payable_payments" for row in rows)
        assert any(row.get("purchase_ref_no") == "PI-001" for row in rows)
        assert all(row["raw_callback_id"] == "1005" for row in rows)

    def test_partial_payment_leaves_the_balance_outstanding(self):
        """`payment.amount` is the balance still owed, not a deduction.

        Modelled on Google Cloud invoice 5513860310: BMR.2026/04/032A pays
        40,000,000 of 53,867,824 and the source reports payment.amount =
        13,867,824 — the remainder. Reading that as withholding tax cleared the
        whole bill on the first installment, so the second one debited A/P a
        second time and parked the difference on W/H TA 23.
        """
        record = _make_payable_payment_source_record({
            "end_point": "payable_payments",
            "data": {
                **json.loads(_make_payable_payment_source_record()["body"])["data"],
                "cash": {"amount": 40000000,
                         "account": {"id": "cash-1", "code": "110201", "name": "Bank"}},
                "line_items": [{
                    "id": "line-1",
                    "amount": 40000000,
                    "invoice": {"id": "PI-1", "number": "PI-001", "date": "2026-03-13"},
                    "payable": {"account": {"code": "210101", "name": "Accounts Payable"},
                                "amount": 53867824},
                    "payment": {"amount": 13867824},
                    "discount": {"amount": 0},
                }],
            },
        })
        rows = transform_payable_payment_source_record(record)

        assert not [r for r in rows if r["account_code"] == "212423"]
        ap = [r for r in rows if r["account_code"] == "210101"]
        assert len(ap) == 1
        assert ap[0]["debit"] == Decimal("40000000")

    def test_discount_amount_is_the_withholding_tax(self):
        """The 2% PPh 23 rides on `discount.amount` and grosses the A/P back up.

        HSBCR.2026/01/0178: bill 93,927,000 = cash 92,048,460 + 1,878,540.
        """
        record = _make_payable_payment_source_record({
            "end_point": "payable_payments",
            "data": {
                **json.loads(_make_payable_payment_source_record()["body"])["data"],
                "cash": {"amount": 92048460,
                         "account": {"id": "cash-1", "code": "110201", "name": "Bank"}},
                "line_items": [{
                    "id": "line-1",
                    "amount": 92048460,
                    "invoice": {"id": "PI-1", "number": "PI-001", "date": "2026-03-13"},
                    "payable": {"account": {"code": "210101", "name": "Accounts Payable"},
                                "amount": 93927000},
                    "payment": {"amount": 0},
                    "discount": {"amount": 1878540},
                }],
            },
        })
        rows = transform_payable_payment_source_record(record)

        wht = [r for r in rows if r["account_code"] == "212423"]
        assert len(wht) == 1 and wht[0]["credit"] == Decimal("1878540")
        ap = [r for r in rows if r["account_code"] == "210101"]
        assert ap[0]["debit"] == Decimal("93927000")

    def test_purchase_return_source_record(self):
        source_record = _make_purchase_return_source_record()
        rows = transform_purchase_return_source_record(source_record)

        assert rows
        assert all(row["type"] == "purchase_returns" for row in rows)
        assert any(row.get("purchase_ref_no") == "PI-001" for row in rows)
        assert all(row["raw_callback_id"] == "1006" for row in rows)

    def test_invalid_endpoint_raises_value_error(self):
        source_record = _make_sales_invoice_source_record(
            overrides={"end_point": "unexpected_endpoint"}
        )

        with pytest.raises(ValueError, match="unexpected end_point"):
            transform_sales_invoice_source_record(source_record)


class TestProcessRecordsByModule:
    def test_routes_module_config_to_process_source_records(self, monkeypatch):
        captured = {}

        def fake_process_source_records(**kwargs):
            captured.update(kwargs)
            return {"processed_rows": 2, "failed_records": 0}

        monkeypatch.setattr(
            "load.sales_module_loader.process_source_records",
            fake_process_source_records,
        )

        result = process_records_by_module(
            session=object(),
            module_name="sales_invoice",
            source_records=[{"callback_id": 1}, {"callback_id": 2}],
            transform_func=lambda rec: [rec],
            chunk_size=123,
        )

        assert result == {"processed_rows": 2, "failed_records": 0}
        assert captured["model"] is MODULE_LOADER_CONFIG["sales_invoice"]["model"]
        assert captured["allowed_columns"] == MODULE_LOADER_CONFIG["sales_invoice"]["allowed_columns"]
        assert captured["required_fields"] == MODULE_LOADER_CONFIG["sales_invoice"]["required_fields"]
        assert captured["update_columns"] == MODULE_LOADER_CONFIG["sales_invoice"]["update_columns"]
        assert captured["decimal_columns"] == MODULE_LOADER_CONFIG["sales_invoice"]["decimal_columns"]
        assert captured["context"] == "sales_invoice"
        assert captured["chunk_size"] == 123


# --- dept_code from the Zahir callback -------------------------------------
def _mj_with_line_department(dept):
    """Manual-journal record whose every line carries `dept` (None to drop it)."""
    record = _make_manual_journal_source_record()
    payload = json.loads(record["body"])
    for line in payload["data"]["line_items"]:
        line.pop("department", None)
        if dept is not None:
            line["department"] = dept
    record["body"] = json.dumps(payload)
    return record


def test_transform_keeps_the_department_code_beside_its_name():
    """The callback states department as {id, code, name}; both parts are kept."""
    rows = transform_manual_journal_source_record(
        _mj_with_line_department({"id": "d1", "code": "D041", "name": "CTS Laboratory"}))
    assert rows, "expected at least one journal line"
    assert {r["dept_code"] for r in rows} == {"D041"}
    assert {r["department"] for r in rows} == {"CTS Laboratory"}


def test_line_without_a_department_inherits_the_documents():
    """Drop the line's department entirely and the document's is used, code included."""
    rows = transform_manual_journal_source_record(_mj_with_line_department(None))
    assert {r["dept_code"] for r in rows} == {"A00"}
    assert {r["department"] for r in rows} == {"Head Quarter"}


def test_a_line_department_without_a_code_does_not_borrow_the_documents():
    """The fallback is all-or-nothing: a line naming its own department keeps
    that name and no code, rather than pairing it with the document's code."""
    rows = transform_manual_journal_source_record(
        _mj_with_line_department({"name": "Board of Directors"}))
    assert {r["department"] for r in rows} == {"Board of Directors"}
    assert {r["dept_code"] for r in rows} == {None}               # not "A00"


# --- backfill matching -----------------------------------------------------
def test_resolve_code_handles_suffixed_line_ids():
    """Ledger rows suffix the line id by role; the bare id is what matches."""
    from load.dept_code_backfill import resolve_code
    by_line = {("DOC-1", "LINE-1"): "D041"}
    by_doc = {"DOC-1": ("A00", "Head Quarter")}
    assert resolve_code("DOC-1", "LINE-1", "CTS Laboratory", by_line, by_doc) == "D041"
    assert resolve_code("DOC-1", "LINE-1_rev", "CTS Laboratory", by_line, by_doc) == "D041"
    assert resolve_code("DOC-1", "LINE-1_TAX-9_tax", "CTS Laboratory", by_line, by_doc) == "D041"


def test_resolve_code_only_falls_back_when_the_department_agrees():
    """A document header code must not be stamped on a line booked elsewhere."""
    from load.dept_code_backfill import resolve_code
    by_line = {}
    by_doc = {"DOC-1": ("A00", "Head Quarter")}
    # Same department -> the header's code is safe to use.
    assert resolve_code("DOC-1", "L9", "Head Quarter", by_line, by_doc) == "A00"
    assert resolve_code("DOC-1", "L9", "head  quarter", by_line, by_doc) == "A00"
    # Different department -> leave it unset rather than contradict the name.
    assert resolve_code("DOC-1", "L9", "CTS Laboratory", by_line, by_doc) is None
    assert resolve_code("NOPE", "L9", "Head Quarter", by_line, by_doc) is None


def test_dept_code_is_loaded_and_refreshed_like_the_department_name():
    """Both halves of the department must travel together through the loader:
    if one is written on insert or refreshed on update, so is the other."""
    from load.module_loader_config import (
        COMMON_COLUMNS, COMMON_UPDATE_COLUMNS, GL_ALLOWED_COLUMNS, GL_UPDATE_COLUMNS,
        SALES_UPDATE_COLUMNS, PURCHASE_UPDATE_COLUMNS,
    )
    for columns in (COMMON_COLUMNS, COMMON_UPDATE_COLUMNS, GL_ALLOWED_COLUMNS,
                    GL_UPDATE_COLUMNS, SALES_UPDATE_COLUMNS, PURCHASE_UPDATE_COLUMNS):
        assert ("dept_code" in columns) == ("department" in columns)


# --- every transform must emit the amount the loader stores -----------------
def test_every_transform_emits_amount_not_a_stale_key():
    """`amount` was once called `realization`. A transform still emitting the
    old key loses the value silently: the loader drops unknown keys, and the
    column falls back to its default of 0 while debit and credit look fine.
    """
    import pathlib
    stale = []
    for path in pathlib.Path("transforms").glob("*.py"):
        text = path.read_text()
        if '"realization"' in text:
            stale.append(path.name)
    assert not stale, f"transform(s) still emitting the pre-rename key: {stale}"


def test_manual_journal_rows_carry_a_non_zero_amount():
    rows = transform_manual_journal_source_record(_make_manual_journal_source_record())
    assert rows
    for row in rows:
        assert "amount" in row, "the loader only stores `amount`"
        if row["debit"] or row["credit"]:
            assert row["amount"] != 0, f"amount lost for {row['source_line_id']}"
        # Cost accounts keep debit - credit; groups 2/3/4/8 are mirrored.
        base = row["debit"] - row["credit"]
        expected = -base if str(row["account_code"])[:1] in ("2", "3", "4", "8") else base
        assert row["amount"] == expected


# --- FX bank charge vs exchange difference ---------------------------------
def _receivable_payment_with_other(amount, amount_origin, cash_currency):
    """Receipt carrying one `others` line on the Bank Administrative account."""
    # Cash is derived so the entry always balances: invoice = cash + charge.
    invoice = 6928704.36
    cash_amount = invoice + float(amount)      # `amount` is negative for a charge
    payload = {
        "end_point": "receivable_payments",
        "data": {
            "id": "RP-1", "number": "HSBCD.2026/07/023", "date": "2026-07-31",
            "status": "approved", "description": "test",
            "department": {"id": "d", "code": "D041", "name": "CTS Laboratory"},
            "project": {"code": "N/A", "name": "N/A"},
            "created": {"user": {"name": "tester"}, "time": "2026-07-31T03:18:46+00:00"},
            "customer": {"name": "Test Customer"},
            "cash": {"account": {"code": 111212, "name": "HSBC A/C (USD)"},
                     "currency": {"code": cash_currency}, "exchange_rate": 17937,
                     "amount_origin": 359.28, "amount": cash_amount},
            "others": [{"id": "OTH-1",
                        "account": {"code": "6924", "name": "Bank Administrative"},
                        "currency": {"code": cash_currency}, "exchange_rate": 17937,
                        "amount_origin": amount_origin, "amount": amount}],
            "line_items": [{
                "id": "LI-1", "line_number": 1,
                "department": {"id": "d", "code": "D041", "name": "CTS Laboratory"},
                "invoice": {"number": "2026-07258",
                            "account": {"code": 112111, "name": "Domestic A/R"}},
                "currency": {"code": "IDR"}, "exchange_rate": 17937,
                "discount": {"amount": 0}, "tax_amount": 0, "tax_items": [],
                "amount_origin": 386.28, "amount": invoice,
                "payable": {"amount": invoice}, "payment": {"amount": 0},
            }],
            "prepayments": [], "others_fields": [],
        },
    }
    return {"callback_id": 1, "body": json.dumps(payload),
            "created_at": "2026-07-31 03:18:46"}


def _account_of(rows, code):
    return [r for r in rows if str(r["account_code"]) == str(code)]


def test_foreign_currency_bank_fee_stays_on_bank_administrative():
    """A fee levied in the foreign currency is a fee, not an exchange difference.

    It is told apart by `amount_origin`: USD 27.00 charged by the bank carries
    one. Reclassifying it as realized forex loss contradicts the ERP, which
    shows the charge on 6924.
    """
    rows = transform_receivable_payment_source_record(
        _receivable_payment_with_other(-484299, -27.0, "USD"))
    charge = _account_of(rows, "6924")
    assert len(charge) == 1, "the bank charge should stay on 6924"
    assert charge[0]["debit"] == Decimal("484299")
    assert not _account_of(rows, "9104"), "must not become a realized forex loss"


def test_exchange_difference_without_a_foreign_amount_becomes_forex():
    """An amount that exists only in the booking currency is the FX difference."""
    rows = transform_receivable_payment_source_record(
        _receivable_payment_with_other(-484299, 0, "USD"))
    assert not _account_of(rows, "6924")
    assert _account_of(rows, "9104"), "expected a realized forex loss line"


def test_idr_settlement_bank_fee_is_untouched():
    rows = transform_receivable_payment_source_record(
        _receivable_payment_with_other(-2500, -2500, "IDR"))
    assert _account_of(rows, "6924")
    assert not _account_of(rows, "9104")


def _receivable_payment_gross_cash_with_charge(account=None):
    """HSBCR.2026/08/0339B: cash arrives GROSS, so the `others` charge is unfunded.

    Cash 1,362,500 + discount 25,000 already settles the 1,387,500 receivable,
    leaving the 2,900 Bank Administrative charge without a counter-entry.
    """
    account = account or {"code": "6924", "name": "Bank Administrative",
                          "code_formatted": "6924-00-000"}
    payload = {
        "end_point": "receivable_payments",
        "data": {
            "id": "RP-2", "number": "HSBCR.2026/08/0339B", "date": "2026-08-07",
            "status": "approved", "description": "test",
            "department": {"id": "d", "code": "D042", "name": "Non CTS Laboratory"},
            "project": {"code": "N/A", "name": "N/A"},
            "created": {"user": {"name": "tester"}, "time": "2026-08-10T04:40:37+00:00"},
            "customer": {"name": "PT. Health Today Indonesia"},
            "cash": {"account": {"code": 111211, "name": "HSBC A/C (IDR)"},
                     "currency": {"code": "IDR"}, "exchange_rate": 1,
                     "amount_origin": 1362500, "amount": 1362500},
            "others": [{"id": "OTH-1", "account": account,
                        "currency": {"code": "IDR"}, "exchange_rate": 1,
                        "amount_origin": -2900, "amount": -2900}],
            "line_items": [{
                "id": "LI-1", "line_number": 1,
                "department": {"id": "d", "code": "D042", "name": "Non CTS Laboratory"},
                "invoice": {"number": "2026-13338",
                            "account": {"code": 112111, "name": "Domestic A/R"}},
                "currency": {"code": "IDR"}, "exchange_rate": 1,
                "discount": {"amount": 25000}, "tax_amount": 0, "tax_items": [],
                "amount_origin": 1362500, "amount": 1362500,
                "payable": {"amount": 1387500}, "payment": {"amount": 0},
            }],
            "prepayments": [], "others_fields": [],
        },
    }
    return {"callback_id": 2, "body": json.dumps(payload),
            "created_at": "2026-08-10 04:40:37"}


def test_credit_residual_is_funded_by_various_expense():
    """The unfunded charge is balanced by a credit to 9107, not to 6924.

    Crediting Bank Administrative would cancel the very fee the ERP shows on it
    and make the pair look like a duplicate; the ERP funds it out of Various
    Expense (coa 9107-00-000) instead — its "Auto Balance with Rounding Journal"
    control account.
    """
    rows = transform_receivable_payment_source_record(
        _receivable_payment_gross_cash_with_charge())

    charge = _account_of(rows, "6924")
    assert len(charge) == 1, "the stated bank charge must survive as one debit"
    assert charge[0]["debit"] == Decimal("2900")
    assert charge[0]["credit"] == Decimal("0")

    various = _account_of(rows, "9107")
    assert len(various) == 1, "expected the balancing Various Expense credit"
    assert various[0]["credit"] == Decimal("2900")
    assert various[0]["coa_name"] == "Various Expense"
    assert various[0]["source_line_id"] == "rounding"

    assert sum(r["debit"] for r in rows) == sum(r["credit"] for r in rows)


# --- accounts on `others` follow the chart of accounts ------------------------
@pytest.fixture
def coa_master():
    """A small stand-in for accounting.coa, cleared again after the test."""
    set_coa_master([
        ("6924-00-000", "Bank Administrative"),
        ("9107-00-000", "Various Expense"),
        ("1112-40-100", "Deutsche A/C (IDR)"),
        ("2124-11-000", "Sales VAT"),
    ])
    yield
    set_coa_master([])


def test_others_account_follows_the_stated_coa_not_a_fixed_one(coa_master):
    """An `others` line is booked to the account it states, canonicalized.

    Nothing pins the line to Bank Administrative: here it states Sales VAT, and
    the code and name both come back from the master.
    """
    rows = transform_receivable_payment_source_record(
        _receivable_payment_gross_cash_with_charge(
            account={"code": "212411", "name": "PPN Keluaran",
                     "code_formatted": "2124-11-000"}))

    charge = [r for r in rows if r["source_line_id"] == "OTH-1"]
    assert len(charge) == 1
    assert charge[0]["account_code"] == "212411"
    assert charge[0]["coa_name"] == "Sales VAT", "the name must come from coa, not the payload"
    assert not _account_of(rows, "6924")


def test_dashed_payload_code_is_resolved_to_the_ledger_form(coa_master):
    """`code_formatted` is the coa structure; gl stores its normalized form."""
    assert resolve_account("1112401", "Deutsche", code_formatted="1112-40-100") == (
        "1112401", "Deutsche A/C (IDR)")
    # Only the dashed form present -> still resolves to the same ledger code.
    assert resolve_account(None, None, code_formatted="6924-00-000") == (
        "6924", "Bank Administrative")


def test_account_missing_from_coa_is_kept_and_flagged(coa_master):
    """A real account with no coa entry stays as stated and is reported.

    Dropping the row or guessing an account would be worse than surfacing it.
    """
    rows = transform_receivable_payment_source_record(
        _receivable_payment_gross_cash_with_charge(
            account={"code": "8105", "name": "Unrealize Forex Gain",
                     "code_formatted": "8105-00-000"}))

    charge = [r for r in rows if r["source_line_id"] == "OTH-1"]
    assert charge[0]["account_code"] == "8105"
    assert charge[0]["coa_name"] == "Unrealize Forex Gain"
    assert "8105" in unresolved_codes()


def test_without_a_coa_master_the_payload_account_is_kept():
    """Transforms stay pure: with no master loaded nothing is rewritten."""
    set_coa_master([])
    assert resolve_account("6924", "Bank Administrative") == ("6924", "Bank Administrative")
    assert resolve_account("212411", "PPN Keluaran", code_formatted="2124-11-000") == (
        "212411", "PPN Keluaran")


# --- input VAT stated twice: once per line, once in `others` ------------------
def _purchase_invoice_with_vat(others=None, line_tax=2365):
    """INVCGK01N26080072 in miniature: line 1 restates its share of the VAT total.

    Lines 215,000 + 30,000; the `others` Purchase VAT of 2,695 is 1.1% of both,
    and the payable the ERP states covers exactly that.
    """
    payload = {
        "end_point": "purchases_invoices",
        "data": {
            "id": "PI-VAT", "number": "INVCGK01N26080072", "date": "2026-08-26",
            "status": "approved", "vendor": {"name": "PT Vendor"},
            "currency": {"code": "IDR"}, "exchange_rate": 1,
            "department": {"id": "d", "code": "D041", "name": "CTS Laboratory"},
            "created": {"user": {"name": "tester"}, "time": "2026-08-26T02:38:37+00:00"},
            "line_items": [
                {"id": "line-1", "description": "Freight Charge",
                 "subtotal_before_discount": 215000, "subtotal_after_discount": 215000,
                 "account": {"code": "6909", "name": "Courier and Postal Service"},
                 "discount": {"rate": 0, "amount": 0},
                 "taxes": [{"id": "tax-1", "code": "PPN 2 1,1%", "name": "PPN 2 1,1%",
                            "amount": line_tax}]},
                {"id": "line-2", "description": "Duties",
                 "subtotal_before_discount": 30000, "subtotal_after_discount": 30000,
                 "account": {"code": "6913", "name": "Duties & Levies"},
                 "discount": {"rate": 0, "amount": 0}},
            ],
            "others": others if others is not None else [
                {"id": "oth-1", "amount": 2695, "exchange_rate": 1,
                 "account": {"code": "212412", "name": "Purchase VAT",
                             "code_formatted": "2124-12-000"}},
            ],
            "payments": [{"id": "pay-1", "amount": 247695,
                          "account": {"code": "211111", "name": "Domestic A/P"}}],
        },
    }
    return {"callback_id": 2001, "body": json.dumps(payload),
            "created_at": "2026-08-31 10:36:12"}


def test_line_tax_covered_by_an_others_charge_is_not_posted_twice():
    """The line tax is a share of the `others` VAT, so only the total is posted."""
    rows = transform_purchase_invoice_source_record(_purchase_invoice_with_vat())

    vat = _account_of(rows, "212412")
    assert len(vat) == 1, "the VAT must be posted once, from `others`"
    assert vat[0]["debit"] == Decimal("2695")
    assert sum(r["debit"] for r in rows) == sum(r["credit"] for r in rows)


def test_line_tax_without_an_others_charge_is_still_posted():
    """With no `others` VAT the line tax is the only statement of it — keep it."""
    rows = transform_purchase_invoice_source_record(
        _purchase_invoice_with_vat(
            others=[],
            line_tax=2695,
        ))

    vat = _account_of(rows, "212412")
    assert len(vat) == 1, "the line tax is the only input VAT here"
    assert vat[0]["debit"] == Decimal("2695")
    assert sum(r["debit"] for r in rows) == sum(r["credit"] for r in rows)


# --- removal is checked against the source, not just the batch ----------------
DRAFT_BATCH = [{
    "callback_id": "cb-draft",
    "source_id": "PI-X",
    "method": "POST",
    "status": "draft",
    "created_at": "2026-08-26 02:38:38",
}]


def _run_removal(monkeypatch, lookup):
    """Run the loader over a lone draft callback; report what it removed."""
    removed = []
    monkeypatch.setattr(
        "load.sales_base_loader.delete_documents_by_source_id",
        lambda session, model, source_ids, gl_module_name=None: (
            removed.append(set(source_ids)) or len(source_ids)),
    )

    def transform(rec):
        raise AssertionError("a skipped document must never be transformed")

    result = process_source_records(
        session=object(),
        source_records=DRAFT_BATCH,
        transform_func=transform,
        model=MODULE_LOADER_CONFIG["purchase_invoice"]["model"],
        allowed_columns=MODULE_LOADER_CONFIG["purchase_invoice"]["allowed_columns"],
        required_fields=MODULE_LOADER_CONFIG["purchase_invoice"]["required_fields"],
        update_columns=MODULE_LOADER_CONFIG["purchase_invoice"]["update_columns"],
        decimal_columns=MODULE_LOADER_CONFIG["purchase_invoice"]["decimal_columns"],
        context="purchase_invoice",
        gl_module_name="purchase_invoice",
        latest_state_lookup=lookup,
    )
    return removed, result


def test_document_approved_after_the_window_is_not_removed(monkeypatch):
    """The incident: a Jan-Aug backfill deleted invoices approved in September.

    The batch holds only the draft POST, so by itself the document looks like a
    draft. The source knows better — leave the ledger alone.
    """
    removed, result = _run_removal(
        monkeypatch,
        lambda ids: {"PI-X": ("2026-08-31 03:36:13", "PUT", "approved")},
    )

    assert removed == [], "must not delete a document the source has approved"
    assert result["superseded_documents"] == 1


def test_document_still_a_draft_at_source_is_removed(monkeypatch):
    """The source agrees it is a draft, so it is kept out of the ledger."""
    removed, result = _run_removal(
        monkeypatch,
        lambda ids: {"PI-X": ("2026-08-26 02:38:38", "POST", "draft")},
    )

    assert removed == [{"PI-X"}]
    assert result["superseded_documents"] == 0


def test_document_deleted_after_the_window_is_still_removed(monkeypatch):
    """A newer callback that deletes the document must not rescue it."""
    removed, _ = _run_removal(
        monkeypatch,
        lambda ids: {"PI-X": ("2026-09-01 04:09:19", "DELETE", "approved")},
    )

    assert removed == [{"PI-X"}]


def test_without_a_lookup_the_batch_still_decides(monkeypatch):
    """No source to ask (unit tests, legacy callers) -> unchanged behaviour."""
    removed, result = _run_removal(monkeypatch, None)

    assert removed == [{"PI-X"}]
    assert result["superseded_documents"] == 0


APPROVED_BATCH = [{
    "callback_id": "cb-approved",
    "source_id": "PI-X",
    "method": "PUT",
    "status": "approved",
    "created_at": "2026-08-27 04:00:00",
}]


def test_document_deleted_after_the_window_is_not_resurrected(monkeypatch):
    """The mirror case: the batch holds the approved version of a deleted document.

    The Jan-Aug replay brought two September-deleted invoices back this way.
    """
    removed = []
    monkeypatch.setattr(
        "load.sales_base_loader.delete_documents_by_source_id",
        lambda session, model, source_ids, gl_module_name=None: (
            removed.append(set(source_ids)) or len(source_ids)),
    )

    def transform(rec):
        raise AssertionError("a superseded document must never be transformed")

    result = process_source_records(
        session=object(),
        source_records=APPROVED_BATCH,
        transform_func=transform,
        model=MODULE_LOADER_CONFIG["purchase_invoice"]["model"],
        allowed_columns=MODULE_LOADER_CONFIG["purchase_invoice"]["allowed_columns"],
        required_fields=MODULE_LOADER_CONFIG["purchase_invoice"]["required_fields"],
        update_columns=MODULE_LOADER_CONFIG["purchase_invoice"]["update_columns"],
        decimal_columns=MODULE_LOADER_CONFIG["purchase_invoice"]["decimal_columns"],
        context="purchase_invoice",
        gl_module_name="purchase_invoice",
        latest_state_lookup=lambda ids: {"PI-X": ("2026-09-01 04:09:19", "DELETE", "approved")},
    )

    assert removed == [{"PI-X"}], "the source deleted it, so it must not come back"
    assert result["processed_rows"] == 0


# --- realized forex on a foreign-currency settlement --------------------------
def _fx_payable_payment(line_over=None, currency="EUR", rate=20710.98):
    """HSBCE.2026/09/001 in miniature: EUR 6,986.77 booked at 16,800, paid at 20,710.98."""
    line = {
        "id": "LI-1", "line_number": 1,
        "department": {"code": "D003", "name": "Finance & Accounting"},
        "currency": {"code": currency}, "exchange_rate": rate,
        "amount_origin": 6986.7706923, "amount": 144702868.07,
        "payable": {"amount": 117377747.63, "amount_origin": 6986.7706923,
                    "account": {"code": "211112", "name": "Foreign A/P"}},
        "payment": {"amount": 0}, "discount": {"amount": 0},
        "tax_amount": 0, "tax_items": [],
    }
    line.update(line_over or {})
    payload = {
        "end_point": "payable_payments",
        "data": {
            "id": "PP-FX", "number": "HSBCE.2026/09/001", "date": "2026-09-01",
            "status": "approved", "description": "fx",
            "supplier": {"name": "PT Vendor"},
            "department": {"code": "D003", "name": "Finance & Accounting"},
            "project": {"code": "N/A", "name": "N/A"},
            "created": {"user": {"name": "tester"}, "time": "2026-09-01T02:00:00+00:00"},
            "cash": {"account": {"code": 111213, "name": "HSBC A/C (EUR)"},
                     "currency": {"code": currency}, "exchange_rate": rate,
                     "amount_origin": line["amount_origin"], "amount": line["amount"]},
            "others": [], "line_items": [line], "prepayments": [],
        },
    }
    return {"callback_id": 9001, "body": json.dumps(payload),
            "created_at": "2026-09-01 02:00:00"}


def test_fx_payable_relieves_the_liability_at_the_booked_rate():
    """A/P comes off at the rate it was booked at, not the rate paid today."""
    rows = transform_payable_payment_source_record(_fx_payable_payment())

    ap = [r for r in rows if r["account_code"] == "211112"][0]
    assert ap["debit"] == Decimal("117377747.63"), "the booked value, not the cash value"

    loss = [r for r in rows if r["account_code"] == "9104"]
    assert len(loss) == 1
    assert loss[0]["coa_name"] == "Realize Forex Loss"
    assert loss[0]["debit"] == Decimal("144702868.07") - Decimal("117377747.63")
    assert str(loss[0]["source_line_id"]).endswith("_forex")

    assert sum(r["debit"] for r in rows) == sum(r["credit"] for r in rows)


def test_fx_payable_paying_less_than_booked_is_a_gain():
    rows = transform_payable_payment_source_record(_fx_payable_payment(
        line_over={"payable": {"amount": 160000000.00, "amount_origin": 6986.7706923,
                               "account": {"code": "211112", "name": "Foreign A/P"}}}))
    gain = [r for r in rows if r["account_code"] == "8104"]
    assert len(gain) == 1
    assert gain[0]["coa_name"] == "Realize Forex Gain"
    assert gain[0]["credit"] == Decimal("160000000.00") - Decimal("144702868.07")


def test_an_idr_booked_debt_settled_in_euro_raises_no_difference():
    """Zahir repeats the rupiah figure in both *_origin fields on base-currency
    rows; reading that as a rate of 1 invented multi-million losses."""
    rows = transform_payable_payment_source_record(_fx_payable_payment(
        line_over={"amount": 28379936.00, "amount_origin": 1417.31,
                   "payable": {"amount": 28379936.00, "amount_origin": 28379936.00,
                               "account": {"code": "211112", "name": "Foreign A/P"}}}))
    assert not [r for r in rows if r["account_code"] in ("8104", "9104")]
    ap = [r for r in rows if r["account_code"] == "211112"][0]
    assert ap["debit"] == Decimal("28379936.00")


def test_an_idr_payment_is_untouched_by_the_forex_rule():
    """The ordinary rupiah settlement must behave exactly as before."""
    rows = transform_payable_payment_source_record(_make_payable_payment_source_record())
    assert not [r for r in rows if r["account_code"] in ("8104", "9104")]
    assert sum(r["debit"] for r in rows) == sum(r["credit"] for r in rows)


# --- the rounding journal is one account for every module and direction -------
def _payable_payment_fx_with_residual():
    """A USD settlement whose cash side is a few rupiah off the line side.

    The booked rate (17,800) and the payment rate (17,722) give the real exchange
    difference; the cash figure is then rounded to the rupiah, leaving the small
    gap this test is about.
    """
    return _make_payable_payment_source_record({
        "end_point": "payable_payments",
        "data": {
            "id": "PP-FX-1", "number": "HSBCD.2026/09/900", "date": "2026-09-01",
            "vendor": {"name": "Vendor USD"}, "currency": {"code": "USD"},
            "exchange_rate": 17722, "status": "posted",
            "cash": {
                "amount": 17722007,       # 7 rupiah of rounding on top of the settlement
                "amount_origin": 1000,
                "account": {"id": "cash-usd", "code": "111212", "name": "HSBC A/C (USD)"},
            },
            "line_items": [{
                "id": "line-1",
                "invoice": {"id": "PI-9", "number": "PI-009", "date": "2026-08-01"},
                "payable": {
                    "account": {"code": "211112", "name": "Foreign A/P"},
                    "amount": 17800000, "amount_origin": 1000,
                },
                "payment": {"amount": 17722000},
                "amount": 17722000, "amount_origin": 1000,
                "discount": {"amount": 0},
            }],
        },
    })


def test_an_fx_residual_is_rounding_not_an_exchange_difference():
    """The real exchange difference is posted per line; what is left is rounding.

    Sending it to 8104/9104 instead put our forex accounts above Zahir's by the
    width of the rounding, which is what the reconciliation kept surfacing.
    """
    rows = transform_payable_payment_source_record(_payable_payment_fx_with_residual())

    rounding = [r for r in rows if r["source_line_id"] == "rounding"]
    assert len(rounding) == 1
    assert rounding[0]["account_code"] == "9107"
    assert rounding[0]["coa_name"] == "Various Expense"
    assert sum(r["debit"] for r in rows) == sum(r["credit"] for r in rows)


def test_no_residual_row_when_the_entry_already_balances():
    """A clean document must not gain a zero-value rounding line."""
    rows = transform_payable_payment_source_record(_make_payable_payment_source_record())
    assert not [r for r in rows if r["source_line_id"] == "rounding"]
