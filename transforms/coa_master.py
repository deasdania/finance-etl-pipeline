"""Chart-of-accounts master, used to canonicalize the accounts stated in a payload.

An `others` line carries its own account — over the ledger it lands on 6924, 9107,
8106, 2124-11, 1144-11 and more — so those rows must follow the code the callback
states rather than any fixed account. What the callback sends is not always the
canonical form, though: `account.code` is the short code ("6924") while
`account.code_formatted` is the dashed chart-of-accounts structure ("6924-00-000"),
and the display name may lag a rename in the master.

So each stated account is resolved against `accounting.coa` before it is written.
The join key is the normalization already used to enrich gl (drop dashes, trim
trailing zeros — see load.gl_reporting), which maps both forms onto the same key
and back to the short code gl stores.

The master is loaded once per run from the finance DB (`load_coa_master`). While it
is empty — unit tests, or a run before it is loaded — resolution keeps whatever the
payload states, so the transforms remain pure functions of their payload.
"""

from __future__ import annotations

import logging
from typing import Any, Iterable, Optional, Tuple

from sqlalchemy import text

from load.gl_reporting import normalize_account_code

log = logging.getLogger(__name__)


# normalized code -> (canonical short code, canonical account name)
_COA_BY_CODE: dict[str, Tuple[str, Optional[str]]] = {}

# Codes the payload states that the master does not know. Kept so the run can
# report them once instead of warning per row.
_UNRESOLVED: set[str] = set()


def set_coa_master(entries: Iterable[Tuple[Any, Any]]) -> int:
    """Populate the master from (account_code, account_name) pairs.

    The canonical short code is the normalized key itself: that is exactly the
    form gl stores, so a resolved row joins back to coa unchanged.
    """
    _COA_BY_CODE.clear()
    _UNRESOLVED.clear()

    for account_code, account_name in entries:
        key = normalize_account_code(account_code)
        if not key:
            continue
        _COA_BY_CODE[key] = (key, account_name or None)

    return len(_COA_BY_CODE)


def load_coa_master(engine) -> int:
    """Load the master from `accounting.coa`. Returns the number of accounts."""
    with engine.connect() as conn:
        rows = conn.execute(text("SELECT account_code, account_name FROM coa")).all()
    return set_coa_master(rows)


def is_loaded() -> bool:
    return bool(_COA_BY_CODE)


def unresolved_codes() -> list[str]:
    """Account codes seen in payloads that the master has no entry for."""
    return sorted(_UNRESOLVED)


def resolve_account(
    code: Any,
    name: Any = None,
    code_formatted: Any = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Resolve a payload account to its (account_code, coa_name) in the master.

    `code_formatted` is preferred as the lookup key because it is the full coa
    structure; `code` is the fallback. On a hit both the code and the name come
    from the master, so a row can never carry a name the chart of accounts
    contradicts. Anything the master does not know is left exactly as the payload
    states it and flagged once — the account is real but missing from coa (gl
    already leaves `coa_code` NULL for those), and dropping the row or guessing an
    account would be worse than reporting it.
    """
    payload_code = str(code) if code is not None else None

    key = normalize_account_code(code_formatted) or normalize_account_code(code)
    if key is None or not _COA_BY_CODE:
        return payload_code, name

    hit = _COA_BY_CODE.get(key)
    if hit is None:
        if key not in _UNRESOLVED:
            _UNRESOLVED.add(key)
            log.warning(
                "coa master: no entry for account %s (%s) — keeping the payload's own account",
                code_formatted or code,
                name,
            )
        return payload_code, name

    resolved_code, resolved_name = hit
    return resolved_code, resolved_name or name
