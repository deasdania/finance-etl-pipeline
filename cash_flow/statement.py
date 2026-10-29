"""Build the cash flow statement — direct and indirect — from gl lines.

Pure: frames in, frames out. `load.cash_flow` reads the database and writes the
workbook.

Both methods rest on one identity. Every gl document balances, so for each one

    cash in (debit − credit on cash accounts) = Σ credit − debit of its other lines

**Direct.** Every document that touches cash is split by its non-cash lines:
the A/R a receivable_payment relieves is a receipt from a customer, the expense
a cash_out debits is a payment to a supplier. Summing those lines by the
account's ``direct`` line gives the receipts and payments.

**Indirect.** Summed over *all* documents the same identity reads

    Δ cash = net profit + Σ credit − debit of every non-cash balance sheet line

so each balance sheet movement becomes one reconciling line (a change in
working capital, or a non-cash adjustment such as depreciation through
accumulated depreciation). Investing, financing and the FX effect are taken line
for line from the same cash documents as the direct method — the operating
section is the only part the two methods present differently, and the two
operating totals must agree to the cent. `checks` asserts exactly that.

Amounts are integer cents throughout so those checks are exact, not tolerant.

A/P look-through: a fixed asset bought on credit reaches cash through
payable_payment, where the only counterpart is 2111. The share of an invoice's
A/P that paid for property and equipment (1211, and construction in progress
1142-14) is carried onto the A/P lines of that invoice, its
returns and its payments, and that share is treated as part of the fixed-asset
group — so the payment shows as a purchase of equipment, not a payment to a
supplier.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import pandas as pd

from cash_flow import rules
from cash_flow.rules import FINANCING, FX, INVESTING, OPERATING

DIRECT, INDIRECT = "direct", "indirect"

# Modules whose A/P lines carry their own capex share, and the one whose A/P
# lines borrow it from the invoice they settle.
_CAPEX_SELF = ("purchase_invoice", "purchase_return")
_CAPEX_REFERENCED = "payable_payment"


def to_cents(values) -> pd.Series:
    """Decimal/float amounts -> int64 cents (exact for 2-decimal inputs)."""
    return (pd.to_numeric(values, errors="coerce").fillna(0) * 100).round().astype("int64")


def capex_shares(purchase_lines: pd.DataFrame) -> dict[str, float]:
    """Share of each purchase document's A/P that is property and equipment.

    ``purchase_lines`` are the gl lines of purchase_invoice/purchase_return
    documents (source_id, coa_code, debit, credit) — all periods, since a
    payment may settle an invoice booked long before. Returns
    {source_id: share in (0, 1]}; documents with no fixed asset are omitted.
    """
    if purchase_lines.empty:
        return {}
    df = purchase_lines.copy()
    df["dc"] = to_cents(df["debit"]) - to_cents(df["credit"])
    df["group"] = df["coa_code"].map(lambda c: rules.group_of(c).key)
    fixed = df[df["group"] == "fixed_assets"].groupby("source_id")["dc"].sum()
    ap = -df[df["group"] == "trade_payables"].groupby("source_id")["dc"].sum()
    share = (fixed / ap.reindex(fixed.index)).dropna()
    share = share[share > 0].clip(upper=1.0)
    return share.to_dict()


REVENUE_BACKFILL = "revenue_backfill"
BACKFILL_AR = "1121-11-000"    # Domestic A/R — every receivable is one statement line
BACKFILL_VAT = "2124-11-000"   # Sales VAT


def backfill_lines(revenue: pd.DataFrame) -> pd.DataFrame:
    """gl-shaped lines for hand-entered revenue (accounting.revenue_backfill).

    Each row becomes one non-cash journal at month end: Dr A/R (amount + vat),
    Cr its revenue account (amount), Cr Sales VAT (vat). Rows of zero are
    skipped. ``revenue`` columns: period, coa_code, account_name, amount, vat.
    """
    lines = []
    for r in revenue.itertuples(index=False):
        amount, vat = pd.to_numeric(r.amount), pd.to_numeric(r.vat)
        if not amount and not vat:
            continue
        period = pd.Timestamp(r.period)
        month_end = (period + pd.offsets.MonthEnd(0)).date()
        source_id = f"{period:%Y-%m}|{r.coa_code}"
        legs = [(BACKFILL_AR, "Domestic A/R", amount + vat, 0),
                (r.coa_code, r.account_name, 0, amount),
                (BACKFILL_VAT, "Sales VAT", 0, vat)]
        for i, (code, name, debit, credit) in enumerate(legs):
            if not debit and not credit:
                continue
            lines.append({
                "line_id": f"{REVENUE_BACKFILL}:{source_id}:{i}", "module": REVENUE_BACKFILL,
                "type": REVENUE_BACKFILL, "source_id": source_id,
                "ref_no": f"Revenue backfill {period:%b-%Y}".upper(), "date": month_end,
                "contact": None, "description": r.account_name, "account_code": code,
                "coa_code": code, "coa_name": name, "debit": debit, "credit": credit,
                "purchase_id": None,
            })
    return pd.DataFrame(lines)


def prepare(lines: pd.DataFrame, cash_codes: set[str], capex_share: dict[str, float]) -> pd.DataFrame:
    """Annotate gl lines: value in cents, cash flag, group, and the capex split.

    ``lines`` columns: line_id, module, type, source_id, date, account_code,
    coa_code, debit, credit, and (optional) purchase_id — the invoice a
    payable_payment line settles.
    """
    df = lines.copy()
    if "purchase_id" not in df:
        df["purchase_id"] = None
    df["value"] = to_cents(df["credit"]) - to_cents(df["debit"])  # + = cash in
    df["doc"] = df["type"].astype(str) + "|" + df["source_id"].astype(str)
    df["is_cash"] = df["coa_code"].isin(cash_codes)
    groups = {c: rules.group_of(c).key for c in df["coa_code"].dropna().unique()}
    df["group"] = df["coa_code"].map(groups).fillna(rules.UNKNOWN.key)
    df.loc[df["is_cash"], "group"] = "cash"
    df["capex_payable"] = False

    is_ap = df["group"] == "trade_payables"
    key = pd.Series(None, index=df.index, dtype=object)
    key[is_ap & df["module"].isin(_CAPEX_SELF)] = df["source_id"]
    key[is_ap & (df["module"] == _CAPEX_REFERENCED)] = df["purchase_id"]
    share = key.map(capex_share).fillna(0.0)
    split = share > 0
    if split.any():
        capex = df[split].copy()
        capex["value"] = (capex["value"] * share[split]).round().astype("int64")
        capex["group"] = "fixed_assets"
        capex["capex_payable"] = True
        df.loc[split, "value"] -= capex["value"]
        df = pd.concat([df, capex[capex["value"] != 0]], ignore_index=True)
    return df


def _direct_of(df: pd.DataFrame) -> pd.DataFrame:
    """(section, line) per non-cash row, for the direct method."""
    pairs = [rules.direct_line(rules.GROUPS_BY_KEY.get(g, rules.UNKNOWN), m, v)
             for g, m, v in zip(df["group"], df["module"], df["value"])]
    return pd.DataFrame(pairs, index=df.index, columns=["section", "line"])


def entries(prepared: pd.DataFrame) -> pd.DataFrame:
    """Long form: one row per contribution to a statement line, both methods.

    Columns: method, section, line, amount (cents), row (index into
    ``prepared``), doc. Rounding rows carry the document but no row.
    """
    df = prepared
    cash_docs = set(df.loc[df["is_cash"], "doc"])
    nc = df[~df["is_cash"]].copy()
    nc["in_cash_doc"] = nc["doc"].isin(cash_docs)
    nc[["d_section", "d_line"]] = _direct_of(nc)
    nc["is_pl"] = nc["group"].map(lambda g: rules.GROUPS_BY_KEY.get(g, rules.UNKNOWN).is_pl)
    keep = ["row", "doc", "amount"]

    def frame(rows, method, section, line):
        out = rows.assign(amount=rows["value"], method=method, row=rows.index)
        out["section"] = section if isinstance(section, str) else section.values
        out["line"] = line if isinstance(line, str) else line.values
        return out[["method", "section", "line"] + keep]

    parts = []

    # Direct: the counterparts of cash.
    d = nc[nc["in_cash_doc"]]
    parts.append(frame(d, DIRECT, d["d_section"], d["d_line"]))

    # Indirect.
    pl = nc[nc["is_pl"]]
    parts.append(frame(pl, INDIRECT, OPERATING, rules.NET_PROFIT))
    moved = nc["in_cash_doc"] & (nc["d_section"] != OPERATING)
    pl_out = nc[nc["is_pl"] & moved]
    parts.append(frame(pl_out, INDIRECT, pl_out["d_section"], pl_out["d_line"]))
    back = pl_out.assign(value=-pl_out["value"])
    parts.append(frame(back, INDIRECT, OPERATING,
                       pd.Series([rules.reclass_label((s, l)) for s, l in
                                  zip(back["d_section"], back["d_line"])], index=back.index)))
    bs = nc[~nc["is_pl"]]
    bs_out = bs[moved[bs.index]]
    parts.append(frame(bs_out, INDIRECT, bs_out["d_section"], bs_out["d_line"]))
    bs_in = bs[~moved[bs.index]]
    ind = bs_in["group"].map(lambda g: rules.GROUPS_BY_KEY.get(g, rules.UNKNOWN).indirect)
    parts.append(frame(bs_in, INDIRECT,
                       ind.map(lambda p: p[0]), ind.map(lambda p: p[1])))

    # Rounding: whatever a document fails to balance by. Direct only sees the
    # cash documents; indirect sums every document.
    imbalance = -df.groupby("doc")["value"].sum()
    imbalance = imbalance[imbalance != 0]
    for method, docs in ((DIRECT, imbalance[imbalance.index.isin(cash_docs)]), (INDIRECT, imbalance)):
        parts.append(pd.DataFrame({
            "method": method, "section": OPERATING, "line": rules.ROUNDING,
            "row": None, "doc": docs.index, "amount": docs.values,
        }))

    out = pd.concat([p for p in parts if len(p)], ignore_index=True)
    out["amount"] = out["amount"].astype("int64")
    return out


def _layout_rows(totals: dict, layout: dict, opening: int) -> list[dict]:
    rows = []

    def add(style, label, amount=None, section=None):
        rows.append({"style": style, "section": section, "label": label, "amount": amount})

    net = 0
    for section in rules.SECTION_ORDER:
        add("header", rules.SECTION_TITLES[section], section=section)
        listed = [line for _, lines in layout[section] for line in lines]
        extra = sorted(l for (s, l) in totals if s == section and l not in listed)
        for i, (sub, lines) in enumerate(layout[section]):
            if sub:
                add("subheader", sub, section=section)
            if i == len(layout[section]) - 1:
                lines = extra + lines
            for line in lines:
                add("line", line, totals.get((section, line), 0), section)
        subtotal = sum(v for (s, _), v in totals.items() if s == section)
        verb = {OPERATING: "operating", INVESTING: "investing", FINANCING: "financing"}[section]
        add("total", f"Net cash from/(used in) {verb} activities", subtotal, section)
        net += subtotal
    add("grand", "Net increase/(decrease) in cash and cash equivalents", net)
    fx = sum(v for (s, _), v in totals.items() if s == FX)
    add("line", rules.SECTION_TITLES[FX], fx, FX)
    add("line", "Cash and cash equivalents at beginning of period", opening)
    add("grand", "Cash and cash equivalents at end of period", opening + net + fx)
    return rows


def statement(ent: pd.DataFrame, method: str, opening: int) -> pd.DataFrame:
    """The presented statement for one method: style, section, label, amount (cents)."""
    m = ent[ent["method"] == method]
    totals = m.groupby(["section", "line"])["amount"].sum().to_dict()
    layout = rules.DIRECT_LAYOUT if method == DIRECT else rules.INDIRECT_LAYOUT
    return pd.DataFrame(_layout_rows(totals, layout, opening))


@dataclass
class CashFlow:
    direct: pd.DataFrame
    indirect: pd.DataFrame
    entries: pd.DataFrame
    prepared: pd.DataFrame
    opening: int
    checks: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return all(c["ok"] for c in self.checks.values())


def _section_total(ent: pd.DataFrame, method: str, sections) -> int:
    m = ent[(ent["method"] == method) & ent["section"].isin(sections)]
    return int(m["amount"].sum())


def build(lines: pd.DataFrame, cash_codes: set[str], capex_share: dict[str, float],
          opening: int = 0) -> CashFlow:
    """Both statements for the lines given (one period's gl), plus the checks.

    ``opening`` is cash and cash equivalents at the start of the period, cents.
    """
    prepared = prepare(lines, cash_codes, capex_share)
    ent = entries(prepared)
    delta_cash = -int(prepared.loc[prepared["is_cash"], "value"].sum())
    all_sections = (OPERATING, INVESTING, FINANCING, FX)

    def check(expected, actual):
        return {"expected": expected, "actual": actual, "ok": expected == actual}

    unclassified = int(prepared.loc[prepared["group"] == rules.UNKNOWN.key, "value"].abs().sum())
    checks = {
        "direct total = movement on cash accounts":
            check(delta_cash, _section_total(ent, DIRECT, all_sections)),
        "indirect total = movement on cash accounts":
            check(delta_cash, _section_total(ent, INDIRECT, all_sections)),
        "operating: direct = indirect":
            check(_section_total(ent, DIRECT, (OPERATING,)), _section_total(ent, INDIRECT, (OPERATING,))),
        "investing, financing and FX: direct = indirect":
            check(_section_total(ent, DIRECT, (INVESTING, FINANCING, FX)),
                  _section_total(ent, INDIRECT, (INVESTING, FINANCING, FX))),
        "no unclassified accounts":
            check(0, unclassified),
    }
    return CashFlow(
        direct=statement(ent, DIRECT, opening),
        indirect=statement(ent, INDIRECT, opening),
        entries=ent, prepared=prepared, opening=opening, checks=checks,
    )
