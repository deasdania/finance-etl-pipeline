"""Sales distribution — resolve each invoice service line to its reporting line.

Where the cost engine *splits* a GL line across receiving departments, this one
splits nothing: a sale belongs to the department that made it. "Distribution"
here means resolving the attributes group reporting needs, from three masters:

===================  ========================================================
``basis_coa``        account code -> ``income_type``
``basis_location``   counterparty -> ``classification`` and ``country``
``basis_rl``         (income_type, classification, location) -> reporting line
``basis_pc``         department code -> dept / div / profit centre
===================  ========================================================

Two of those deserve a note.

**The counterparty master is an exceptions list.** Nearly every customer is an
Indonesian third party, and listing them all would be a census nobody maintains.
Only counterparties that read differently — other TÜV companies, anyone in
Germany — are recorded, and a contact absent from it takes
``DEFAULT_CLASSIFICATION``/``DEFAULT_LOCATION``. That is why an unknown contact
is not an error here, while an unknown *account* or *department* is: those are
closed vocabularies the masters are supposed to cover in full.

**The department comes from the code, never the name.** The invoice states a
department name that may be stale or may be the branch office that raised it
(``Medan Representative Office``); ``basis_pc`` keyed on ``dept_code`` is the
authority, exactly as in the cost engine.

The module is pure: frames in, frames out, no database. ``load.sales_distribution``
supplies the masters and persists the result.
"""
from __future__ import annotations

import logging
from typing import Dict

import pandas as pd

from load.gl_reporting import normalize_account_code

logger = logging.getLogger("sales_distribution")

# What a counterparty absent from basis_location is taken to be.
DEFAULT_CLASSIFICATION = "third parties"
DEFAULT_LOCATION = "outside Germany"

# The counterparty master is maintained in the sheet's own words; the reporting
# line master speaks a different vocabulary for the same distinction.
CLASSIFICATION_ALIASES: Dict[str, str] = {
    "general": "third parties",
    "third parties": "third parties",
    "interbranch": "intercompany",
    "intercompany": "intercompany",
}

# Every country other than Germany reads as one bucket to group reporting.
GERMANY = "Germany"

# Departments that raise invoices without performing the work. They are branch
# offices — a place, not a profit centre, which is why each is its own PC in
# basis_pc — so their sales are reassigned to the department the service names.
REPRESENTATIVE_OFFICE_CODES = ("D07", "D08")

OUTPUT_COLUMNS = [
    "period", "type", "date", "ref_no", "contact", "department", "description",
    "service_code", "service_name", "account_code", "account_name",
    "subtotal", "vat", "total", "status", "created_date",
    "income_type", "classification", "location", "reporting_line",
    "dept", "dept_div", "pc", "dept_code",
    "source_id", "source_line_id",
]


def _strip(s: pd.Series) -> pd.Series:
    return s.astype("string").str.strip()


def _key(s: pd.Series) -> pd.Series:
    """Match key: trimmed, inner whitespace collapsed, casefolded."""
    return _strip(s).str.replace(r"\s+", " ", regex=True).str.casefold()


def classification_of(stated) -> str | None:
    """Translate the master's wording into the reporting line's."""
    if stated is None or pd.isna(stated):
        return None
    return CLASSIFICATION_ALIASES.get(str(stated).strip().casefold())


def location_of(country) -> str | None:
    """Germany or outside it — the only distinction reporting draws."""
    if country is None or pd.isna(country):
        return None
    return GERMANY if str(country).strip().casefold() == GERMANY.casefold() else DEFAULT_LOCATION


def period_of(dates: pd.Series) -> pd.Series:
    """The month a line belongs to, anchored at the 1st."""
    d = pd.to_datetime(dates, errors="coerce")
    return d.dt.to_period("M").dt.to_timestamp().dt.date


def resolve(lines: pd.DataFrame, coa: pd.DataFrame, location: pd.DataFrame,
            rl: pd.DataFrame, pc: pd.DataFrame, service: pd.DataFrame | None = None,
            office_codes: tuple = REPRESENTATIVE_OFFICE_CODES) -> pd.DataFrame:
    """Return ``lines`` with the resolved columns added.

    ``lines`` is at invoice-service-line grain and must carry ``account_code``,
    ``contact``, ``dept_code``, ``date``, ``subtotal`` and ``vat``. The masters
    are the basis tables in their stored shape.

    Nothing is dropped: a line the masters cannot resolve comes back with the
    offending column NULL, for :func:`unresolved` to report and the caller to
    refuse. Silently discarding it would understate revenue.
    """
    df = lines.copy().reset_index(drop=True)
    if "type" not in df.columns:
        df["type"] = pd.NA

    # 1) What was sold.
    #
    # The invoice stores the short code Zahir emits ("41251"); the chart of
    # accounts stores the dashed structure ("4125-10-000"). They reconcile on
    # the normalization gl already joins by, and the *dashed* form is what this
    # output carries, so the account code is taken back off the master.
    acct_key = _strip(df["account_code"]).map(normalize_account_code)
    coa_key = _strip(coa["code"]).map(normalize_account_code)
    income = dict(zip(coa_key, _strip(coa["income_type"])))
    canonical_code = dict(zip(coa_key, _strip(coa["code"])))
    canonical_name = dict(zip(coa_key, _strip(coa["account_name"])))

    df["income_type"] = acct_key.map(income)
    df["account_code"] = acct_key.map(canonical_code).fillna(_strip(df["account_code"]))
    df["account_name"] = acct_key.map(canonical_name).fillna(_strip(df["account_name"]))

    # 2) Who bought it, and where they are. Absent = the ordinary case.
    if len(location):
        by_contact = _key(location["contact_name"])
        cls = dict(zip(by_contact, location["classification"].map(classification_of)))
        cty = dict(zip(by_contact, location["country"].map(location_of)))
    else:
        cls, cty = {}, {}
    contact_key = _key(df["contact"])
    df["classification"] = contact_key.map(cls).fillna(DEFAULT_CLASSIFICATION)
    df["location"] = contact_key.map(cty).fillna(DEFAULT_LOCATION)

    # 3) The reporting line the three of them name together.
    sales_rl = rl[rl["income_type"].notna()]
    line_by_triple = {
        (a, b, c): name for a, b, c, name in zip(
            _strip(sales_rl["income_type"]), _strip(sales_rl["classification"]),
            _strip(sales_rl["location"]), _strip(sales_rl["reporting_line_name"]))
    }
    df["reporting_line"] = pd.Series(
        [line_by_triple.get(t) for t in zip(df["income_type"], df["classification"], df["location"])],
        index=df.index, dtype="string")

    # 4) The department that made the sale — by code, not by the stated name.
    code = _strip(df["dept_code"])
    pc_code = _strip(pc["dept_code"])
    df["dept"] = code.map(dict(zip(pc_code, _strip(pc["dept"]))))
    df["dept_div"] = code.map(dict(zip(pc_code, _strip(pc["div"]))))
    df["pc"] = code.map(dict(zip(pc_code, _strip(pc["pc"]))))

    # 4b) …except where the invoice was raised by a representative office. An
    # office is a place, not a profit centre — leaving the sale there would
    # report Medan's revenue against Medan rather than against the department
    # that did the work. The service says which department that is, and the
    # department code is rewritten to match so the row stays self-consistent.
    df = _reassign_office_sales(df, service, pc, office_codes)

    # 5) Derived money and period.
    df["period"] = period_of(df["date"])
    df["total"] = (pd.to_numeric(df["subtotal"], errors="coerce").fillna(0.0)
                   + pd.to_numeric(df["vat"], errors="coerce").fillna(0.0)).round(2)

    return df


def _reassign_office_sales(df: pd.DataFrame, service: pd.DataFrame | None,
                           pc: pd.DataFrame, office_codes: tuple) -> pd.DataFrame:
    """Move a representative office's sales to the department that earned them.

    Leaves every other row untouched. With no service master loaded the rows stay
    on the office, which the caller sees as an unresolved department rather than
    as a silently mis-assigned one.
    """
    is_office = _strip(df["dept_code"]).isin(list(office_codes))
    if not is_office.any():
        return df
    if service is None or not len(service):
        logger.warning("%d line(s) raised by a representative office, but no service "
                       "master is loaded — left on the office", int(is_office.sum()))
        return df

    # The catalogue gives a department *code*; every name then comes from
    # basis_pc, so the office rows are described exactly like every other row and
    # a rename in the PC master reaches them too.
    to_code = dict(zip(_key(service["service_code"]), _strip(service["dept_code"])))
    pc_code = _strip(pc["dept_code"])
    code_to_dept = dict(zip(pc_code, _strip(pc["dept"])))
    code_to_div = dict(zip(pc_code, _strip(pc["div"])))
    code_to_pc = dict(zip(pc_code, _strip(pc["pc"])))

    new_code = _key(df.loc[is_office, "service_code"]).map(to_code)
    df.loc[is_office, "dept_code"] = new_code.fillna(_strip(df.loc[is_office, "dept_code"]))
    resolved = new_code.map(code_to_dept)
    df.loc[is_office, "dept"] = resolved
    df.loc[is_office, "dept_div"] = new_code.map(code_to_div)
    df.loc[is_office, "pc"] = new_code.map(code_to_pc)

    moved = int(resolved.notna().sum())
    logger.info("reassigned %d representative-office line(s) to the department "
                "their service names", moved)
    return df



def unresolved(df: pd.DataFrame) -> pd.DataFrame:
    """Rows a master failed to answer for, one row per line with the reason.

    An unknown contact is deliberately absent: that is the default case, not a
    gap. What is reported is an account with no income type, a department code
    the PC master does not know, and a triple no reporting line covers.
    """
    reasons = {
        "income_type": "account_code not in basis_coa (or it has no income_type)",
        "reporting_line": "no basis_rl line for (income_type, classification, location)",
        "dept": "dept_code not in basis_pc",
    }
    out = []
    for col, why in reasons.items():
        bad = df[df[col].isna()]
        for r in bad.itertuples():
            out.append({
                "ref_no": r.ref_no, "service_code": getattr(r, "service_code", None),
                "account_code": r.account_code, "dept_code": r.dept_code,
                "contact": r.contact, "column": col, "reason": why,
            })
    return pd.DataFrame(out, columns=["ref_no", "service_code", "account_code",
                                      "dept_code", "contact", "column", "reason"])


def final_frame(df: pd.DataFrame) -> pd.DataFrame:
    """Project onto the stored column set, in order."""
    missing = [c for c in OUTPUT_COLUMNS if c not in df.columns]
    if missing:
        raise KeyError(f"resolved frame is missing {missing}")
    return df[OUTPUT_COLUMNS].copy()


def totals(df: pd.DataFrame) -> Dict[str, float]:
    """Subtotal / VAT / grand total, for the run's reconciliation row."""
    num = lambda c: float(pd.to_numeric(df[c], errors="coerce").fillna(0.0).sum())
    return {"subtotal": round(num("subtotal"), 2), "vat": round(num("vat"), 2),
            "total": round(num("total"), 2)}
