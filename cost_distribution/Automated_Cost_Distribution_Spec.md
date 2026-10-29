# SPECIFICATION — Python ETL for the *Automated Cost Distribution* Model

> **What this document is.** The functional specification of the cost-distribution engine: the source data contract, the business logic, the ordered pipeline, the output contract, and the reconciliation controls. It is written so it can be handed to a developer (or a code-capable LLM) as a complete brief, and it is kept in step with the implementation in `cost_distribution/` — read it as the statement of intent, and `pipeline.py` as its expression.
>
> **Where the data lives.** The engine was built against the workbook `Automated Cost Distribution V.05.xlsx` and now runs against **MySQL**. The workbook is a *reference feed*: it seeds the basis tables and the GL fact, and a copy of the output is written back to it for inspection. The database is the record. A monthly run with `--gl-from-db --basis-from-db` never opens the workbook at all, and the figures the controller signs off are the ones in `distribution`.
>
> Companion documents: `METHODOLOGY.md` (stakeholder-facing note + monthly run book), `../PIPELINE.md` (setup and operations, including the upstream accounting ETL this feeds from).

---

## ROLE

You are a **data engineer specialising in management-accounting / cost-allocation pipelines**. You write production-grade, auditable Python (pandas) ETL. You treat every allocation as a controlled transformation that must reconcile to source to the cent.

## OBJECTIVE

Reproduce, in Python, the automated cost-distribution engine originally implemented in Excel. The engine takes a **General Ledger** of revenue and cost transactions and explodes each line into one or more **allocated rows** across receiving departments, driven by a rule table (`LOGIC`) and a basis/percentage table (`ALLOCATION`). The deliverable is a single tidy output table — stored in `distribution`, exported as the workbook's `Distribution` sheet — identical in grain and totals to the source ledger.

The pipeline must be **parameterised, idempotent, and self-reconciling**: re-running it on the same inputs yields the same output, and total allocated cost must equal total source cost.

---

## 0. THE BASIS LIVES IN THE DATABASE

Every reference sheet has a table behind it. Two kinds:

| Kind | Tables | Period? |
|---|---|---|
| **Policy** — change only when policy changes | `basis_pc`, `basis_coa`, `basis_rl`, `basis_logic`, `basis_fixed`, `basis_location`, `basis_service` | no — one current version |
| **Monthly** — the factors and their drivers, per month | `basis_allocation`, `basis_fte`, `basis_rev` | yes — `period`, a DATE anchored at the 1st |

The fact and the output are tables too: `gl_entry` (the month's ledger lines), `distribution` + `distribution_run` (the snapshot and its reconciliation row), `sales_distribution` + `sales_distribution_run` (§9).

Rules that follow from that:

- **Edit the basis in SQL, not in Excel.** `--import-basis` seeds a month from the workbook; after that the tables are the thing being maintained. `--reseed-global` refreshes the policy tables from the workbook and will overwrite anything added only in SQL.
- **Every basis row is stamped.** `created_at` is the first time the row was written and never moves; `updated_at` moves only when a value actually changes. Both are Jakarta local time (WIB), maintained by the database (column default + `BEFORE UPDATE` trigger) so a hand edit in SQL is stamped exactly like a loader write.
- **A closed month is frozen.** `period_close` holds the months that are locked; `assert_period_open` gates every write path that carries a period — the snapshot, the basis persist, the GL seed, the allocation rebuild. The global policy tables are deliberately *not* gated: a policy correction is not a restatement of a closed month.
- **A snapshot fully replaces its period.** No duplicate build-up, so a re-run is a correction rather than an addition.

---

## 1. SOURCE DATA CONTRACT

Load each source into its own DataFrame, keyed by the workbook's sheet names (`GL`, `COA`, `PC`, `LOGIC`, `ALLOCATION`, `FTE`, `REV`, `RL`) whether it came from Excel or from MySQL — `read_basis_from_db` returns exactly those names and column spellings, so the engine downstream cannot tell the two feeds apart. Trim whitespace on all string keys before joining. Do **not** assume column order — select by header name.

### 1.1 `GL` — General Ledger (fact / grain = one journal line)
| Column | Type | Notes |
|---|---|---|
| Date | date | Transaction date |
| Type | str | Journal type (CD, PJ, …) |
| Ref No. | str | Document reference (keep as text; may contain `/`, leading zeros) |
| Contact | str | |
| Description | str | |
| Note | str | Nullable |
| Dept Code | str | **Originating cost centre, as a code** (`D01`, `D015`) — the authoritative department key |
| Dept | str | Its stated name; may be stale (see below) |
| Project | str | e.g. `N/A` |
| Curr | str | Original currency (IDR/EUR/…); amounts already in IDR |
| Debit | float | |
| Credit | float | |
| Balance | float | Ignore for allocation (source figure is Debit − Credit) |
| Account Code | str | e.g. `5220-40-000` — join key to `LOGIC`, `COA` |
| Account Name | str | Part of the `LOGIC` rule key — see §1.4 |
| Note2 | str | Nullable reviewer annotation; carried to `gl_entry`, not used in allocation |

**The code is the department key, the name is a label.** V.05 renamed departments (§1.3) and the ledger still carries lines under the old wording, which in one case is the *current* name of a different department — `D010`'s former name is `D01`'s name today. Resolving by name therefore does not merely fail, it silently books cost into the wrong profit centre. So the bucket, the division and the profit centre are all resolved from `Dept Code`, with the name as a fallback for feeds that carry no code (`sales_detail`), and the receiving department is re-labelled from whatever its code names. A disagreement between code and name is logged, not fatal.

**Derived measure:** `Amount = Debit − Credit` for cost, and `Amount = Credit − Debit` for accounts whose natural balance is a credit (revenue, `4xxx` — see `Config.credit_balance_prefixes`). Both sides therefore read **positive**: the distribution shows what each department earned *and* what it spent, each in its own sign, rather than revenue appearing as negative cost.

Sign is preserved within each side: a reversal stays negative. A credit note reduces revenue, so its `Amount` is negative — that is correct, not something to force positive.

> **The grand total is cost + revenue.** It still ties out (allocated == source) but is a mixed figure; read the two apart by account group (`Code LIKE '4%'`).

#### 1.1b `gl_entry` — the GL fact in MySQL

The month's ledger lives in `gl_entry`, seeded one of two ways and then read with `--gl-from-db`:

- `--import-gl` — from the workbook's `GL` sheet, lines dated in `--period` only.
- `--import-gl-from-accounting` — from `accounting.gl`, the upstream ETL's own ledger (`../PIPELINE.md`). Scope: reporting group `Profit & Loss`, account prefixes `4` (revenue), `5` (cost of sales), `6` (operating expense) and `7` (depreciation / allocation), status `approved`. Non-operating income and expense — `8xxx` forex and other income, `9xxx` interest, forex loss and other expense — stay out.

Either way the import is idempotent per month: the period's rows are deleted and rewritten. The period of a row is derived from its date, never stored on the GL, so the same rule (`MMM-YYYY`) applies to the fact and the filter alike.

Two canonicalisations happen on the **workbook** path only, because rows from accounting are already canonical (`accounting.department` is applied there by `dept_code`):

- `Config.dept_aliases` — the V.05 department renames. Taken from the master rather than guessed from the old wording: `CERTIFICATION SERVICES` is `D01`, *System Certification Services*; it is **not** *Integrated Management System*, which is `D010`.
- `Config.account_name_aliases` — V.05 account renames the accounting COA has not picked up (`Internal Events, Meeting and Briefing` → `Internal Events`). Load-bearing, because the account name is part of the rule key: a stale name silently demotes a distributed line to a direct charge. Not derivable from the `COA` sheet, which still holds the old name here.

### 1.2 `COA` — Chart of Accounts (dimension, key = Code) → `basis_coa`
`Code` → `Account Name` → `Reporting Code` → `Reporting Line` → `Reporting Account`. Supplies three output columns: `Reporting Code`, `Reporting Account Name` (= `Reporting Line`) and `Reporting Account` (= `"<Reporting Code> <Reporting Line>"`).

As of V.05 the sheet covers the **whole** chart (balance sheet included, ~294 accounts), not just cost accounts. Workbooks without the `Reporting Code`/`Reporting Account` columns (V.04 and earlier) still load: the code resolves to null and the label degrades to the reporting line alone.

`basis_coa` carries one column the workbook does not: `income_type` (*Sales revenues*, *Other operating income*), set on the revenue accounts only. It is the sales distribution's first key (§9); a cost account has no income type, and leaving it NULL is what keeps it out of the sales run.

> **Authority:** `COA` is the source of truth for reporting codes. The V.05 `Distribution` sheet still shows a *legacy* numbering (`503`, `604`, `660`) that predates the current one (`012`, `200`, `360`); the pipeline follows `COA`/`RL`, so those two columns will not match that sheet.
>
> Because each account states its reporting line three times over (code, name, label), a renumbering can update some and leave the rest. `coa_reporting_conflicts` checks all three against `RL` and `--verify-basis` refuses the month on any disagreement — a policy error, caught before a stale figure.

### 1.2b `RL` — Reporting-line master (dimension, new in V.05) → `basis_rl`
`Head Code`, `Head Description`, `Reporting Line`, `reporting_line_name`, `reporting_code`, `Description` — the group reporting hierarchy the `COA` reporting codes belong to. Two uses, neither of them an allocation:

- **The authority the COA is checked against** (above).
- **The sales reporting line.** `basis_rl` carries `income_type`, `classification` and `location`; the three together name a reporting line, which is how a sale's line is resolved (§9) — and how a revenue row's line is corrected in Step D2. Only the lines sales can land on carry the triple; the rest stay NULL.

Absent in older workbooks; its absence is tolerated, with Step D2 then leaving the reporting code and label as COA gave them.

### 1.3 `PC` — Cost-/Profit-Centre master (dimension, key = Dept Code) → `basis_pc`
`Dept Code`, `Dept`, `Div`, `PC`. Three uses:
- **Rule bucketing:** `PC.PC` for a given department is the *bucket* used to look up the distribution rule (values such as `Head Quarter`, `Laboratory Operation Support`, `System Certification Services`, `Product Certification & Testing`, `Surabaya Representative Office`, `Medan Representative Office`, `BUSINESS SUPPORT`).
- **Output enrichment:** supplies the canonical `Dept`, `Dept_div` and `PC` for the **receiving** department (`New Dept`), read off that department's code.
- **Overhead scope:** the bucket `Administration Indonesia` marks the departments swept in Step E.

> **V.05 renames** (they run through `PC`, `LOGIC` and `ALLOCATION` together): bucket `CERTIFICATION SERVICES` → `System Certification Services`; dept `System Certification Services` → `Integrated Management System`; dept `Automotive (System Certification Services Technical Ops)` → `Automotive`; method `Revenue - Certification Services` → `Revenue - System Certification Services`. This is the list that makes the department *code* the key rather than the name (§1.1).

### 1.4 `LOGIC` — Distribution rule table → `basis_logic`
Grain = **Account Code × Account Name × PC bucket**.

| Column | Role |
|---|---|
| Account Code | join key (first third) |
| Account Name | join key (second third) — see below |
| PC | **bucket** (matches `PC.PC`) — final third |
| Distribution | **method name** — join key into `ALLOCATION` |
| Code | descriptive composite id |

A single `Account Code` can carry different methods depending on the bucket (e.g. `5221-50-000` → `Revenue HO` under *Head Quarter*, `Lab Distribution` under *Laboratory Operation Support*, `Revenue - System Certification Services` under *System Certification Services*, `PE Product Distribution` under *Product Certification & Testing*).

**And different methods per account name within one bucket**, which is why the name is part of the key and not merely descriptive: `7201-00-000` under *Head Quarter* is `Revenue HO` for "…Car Vehicle" but `FTE - Head Office` for "…Off. Building". Account names are matched normalised (trimmed, inner whitespace collapsed, casefolded).

Duplicate keys are **fatal**, not resolved by precedence: an ambiguous rule means nobody knows which split was intended.

Observed method vocabulary (do not hard-code; read from data): `Lab Distribution`, `Revenue HO`, `Revenue`, `Revenue - System Certification Services`, `PE Product Distribution`, `Corporate Services`, `Corporate Finance`, `Surabaya Distribution`, `Bank Administrative`, `FTE - All`, `FTE - Head Office`, `FTE - Surabaya`, `FTE - Medan`, `FTE - Laboratory`, `Head Office : Tower G`, `Head Office : Tower B`.

### 1.5 `ALLOCATION` — Basis / split-factor table (the driver) → `basis_allocation`
| Column | Role |
|---|---|
| Distribution | method name (join key from `LOGIC.Distribution`) |
| Account Name | the account the split is stated for — see below |
| New Dept | receiving department |
| Percentage | split factor for that (method [, account] , New Dept) |

Semantics:
- For **FTE-\*** and **Revenue-\*** and Tower/Corporate/Surabaya methods: percentages depend on the **method only** — join on `Distribution`.
- For **`Lab Distribution`**: percentages depend on `Distribution` **and** `Account Name` — join on both.
- Within each method key, the percentages are designed to sum to 1 (verify — see §5).

**`Account Name` on a non-Lab method carries the label `All Account`** (`Config.all_accounts_label`) rather than being left blank. It states the intent — this split holds for whatever account the rule routes here — where an empty cell only looked unfinished; blank still means the same thing, so rows written before the label was adopted keep working. It is normalised away before the join, because only `Lab Distribution` reads the column. Putting `All Account` on a *Lab* row is fatal: that join would look for an account literally so named, match nothing, and send the line to rejects.

**A 0% row is real here and dropped from the output.** A receiving department at zero is the method's *roster* — deleting it is what makes the department undiscoverable when its headcount comes back — so `basis_allocation` must keep it. In the output it is noise: a row carrying no money, repeated once per GL line. See `drop_empty_allocations` (§3) for the two guards that keep that removal safe.

`basis_allocation` also carries a `basis` column — `basis_fte`, `basis_rev` or `Fixed`, the map below — derived from the method name by `cost_distribution.basis.basis_of` and written by every path that fills the table, so it cannot drift from the method it describes.

### 1.5b Basis map — where each method's percentages come from

| Basis | Methods |
|---|---|
| `FTE` / `basis_fte` | `FTE - All`, `FTE - Head Office`, `FTE - Laboratory`, `FTE - Surabaya`, `FTE - Medan`, `Head Office : Tower G`, `Head Office : Tower B` |
| `REV` / `basis_rev` | `Revenue HO`, `Revenue`, `Revenue - System Certification Services` |
| **Fixed** (`basis_fixed`, hand-maintained, carries over untouched) | `Lab Distribution`, `Corporate Services`, `Corporate Finance`, `Surabaya Distribution`, `PE Product Distribution`, `Bank Administrative` |

Anything not in the first two rows is Fixed by definition. The recompute logs the three groups on every run so the result can be checked against this table without reading config.

**The Fixed splits have their own table.** `basis_fixed` is global (no period): the hand-stated percentages carry from month to month unchanged, so holding them there instead of in each month's `basis_allocation` means a new month needs no previous month to exist — `--rebuild-allocation` takes the fixed rows from `basis_fixed` and computes only the derived ones. Edit a percentage there and it applies from the next rebuild onward; a month already rebuilt keeps what its `basis_allocation` holds until rebuilt again. Seed it once from a known-good month with `--import-fixed`.

**`Bank Administrative`** is the "one account, one destination" shape: `6924-00-000` is routed to `Revenue & Investment Controlling` in full, wherever it originates. Because the rule key includes the PC bucket, it needs **one `LOGIC` row per bucket** (14 of them) — a single row would only catch cost arising in that one bucket. The originating `Dept` is still recorded on every row, so the source of the charge remains traceable.

> This rule and `Corporate Finance` live in `basis_logic` / `basis_fixed`, **not** in the workbook. `--import-basis --reseed-global` refreshes the policy tables from the workbook and would drop them; add them to the workbook's `LOGIC`/`ALLOCATION` sheets if you re-seed from Excel.

### 1.6 `FTE` — Headcount register (basis driver, key = employee) → `basis_fte`
`FTE`, `HC`, `Name`, `Employee_No.`, `Dept`, `Div`, `PC`, `Location`, `Location Detail`. The source behind the headcount-driven percentages: each factor is a department's `HC` share within a scope. Edit the month's register and `--rebuild-allocation` (or `--recompute-basis`) restates the factors from it.

Scopes (`Config.fte_scopes`) — each is *(FTE column, substring to match)*:

| Method | Scope |
|---|---|
| `FTE - All` | every employee |
| `FTE - Head Office` | `Location` contains *Head Office* |
| `FTE - Laboratory` | `Location` contains *Laboratory* |
| `FTE - Surabaya` | `Location` contains *Surabaya* |
| `FTE - Medan` | `Location` contains *Medan* |
| `Head Office : Tower G` | `Location Detail` contains *Head Office : Tower G* |
| `Head Office : Tower B` | `Location Detail` contains *Head Office : Tower B* |

The two Tower methods scope on **`Location Detail`**: `Location` only goes down to *Head Office* and cannot tell the towers apart.

The roster is preserved across a recompute: a department in the method's existing rows that the register no longer staffs comes back at 0% rather than disappearing. A method with no existing rows falls back to the departments the register itself names — how a month with no previous `ALLOCATION` starts.

### 1.7 `REV` — Revenue basis (basis driver) → `basis_rev`
`Div`, `PC`, `Location`, `Amount`, `Percentage Certification Services`, `Percentage HO`, `Percentage All`.

**The three percentages are derived from `Amount`, not typed in.** Each is a division's share of the revenue earned inside its scope (`Config.rev_scopes`); a division outside a scope gets 0, which is what keeps the column summing to exactly 1. `--rebuild-rev` recomputes and persists them.

| Column | Scope | Method it drives |
|---|---|---|
| `Percentage All` | every division | `Revenue` |
| `Percentage HO` | `Location` == *Head Office* | `Revenue HO` |
| `Percentage Certification Services` | `PC` == *Auditing Indonesia* | `Revenue - System Certification Services` (the REV column keeps its V.04 name; only the method was renamed) |

A scope that earned nothing is **left exactly as stored** rather than written to zeros: an all-zero column makes its method sum to 0, and the month's cost on that method then goes unallocated and fails reconciliation — which is what the Tower methods did in SEP-2026. A month with no `Amount` at all is returned untouched for the same reason.

Factors are renormalised on the way into `ALLOCATION`. The sheet states its percentages to nine decimals, so a column can sum to 1.000000001 — an error of 1e-9 that, spread over hundreds of millions of rupiah, breaks per-line conservation by a few tenths.

### 1.8 Sales masters → `basis_location`, `basis_service`
Used by the sales distribution (§9), and reaching the cost output through Step D2.

- **`basis_location`** — the counterparty master. Answers two questions about a customer: third party or another TÜV company (`classification`), and Germany or outside it (`country`). An **exceptions list, not a census**: the ordinary Indonesian customer is a third party outside Germany and is not listed, so an absent contact takes the default rather than failing.
- **`basis_service`** — the service catalogue, mapping `service_code` → `dept_code`. Consulted **only** for invoices raised by a representative office; it agrees with the invoice on 80 of 881 other lines, so using it everywhere would move revenue to the wrong department. The department is held as a code, resolved once at seed time, because the sheet names the service rather than the department for the labs ("CTS Lab (Sample Analysis )").

### 1.9 `INFO`, `Updt` — metadata only
Field-mapping notes and a version/change log. Not used in computation; you may parse `INFO` to auto-derive the output field map.

---

## 2. BUSINESS LOGIC — the distribution engine

For every GL line, decide **direct charge** vs **distributed**, then produce allocated rows.

**Step A — Enrich.** Resolve the **bucket** for `GL.Dept Code` from the `PC` master (falling back to `GL.Dept` where no code is supplied). Left-join to `COA` on `Account Code` for `Reporting Code`, `Reporting Line` and `Reporting Account`.

**Step B — Resolve rule.** Left-join `GL` to `LOGIC` on the composite key **(`Account Code`, normalised `Account Name`, bucket)** → `method = LOGIC.Distribution`.

**Step C — Branch per line:**
- **No rule matched (`method` is NULL) → DIRECT CHARGE.** Emit exactly **one** row: `New Dept = Dept`, `Percentage = 1`, `Allocation = Amount`.
- **Rule matched → DISTRIBUTE.** Join to `ALLOCATION` to fetch every `(New Dept, Percentage)` for that method:
  - if `method == "Lab Distribution"`: match on `Distribution == method` **AND** `ALLOCATION.Account Name == GL.Account Name`;
  - else: match on `Distribution == method` only.
  - Emit **one row per receiving `New Dept`**. `Allocation = Amount × Percentage`.

**Step D — Receiving-side enrichment.** For every emitted row, resolve the receiving department's **code** — a direct charge keeps the originating `Dept Code` exactly; a distributed row is named by `ALLOCATION`, so its code is resolved from that name — then read `Dept`, `Dept_div` and `PC` off *that code*. The receiving department is re-labelled to whatever its code names, so the row is self-consistent even when `ALLOCATION` still spells a department its old way.

**Invariant:** for each source GL line, `Σ Allocation (child rows) == Amount (source line)`. This holds because direct charges use Percentage = 1 and distributed methods use percentages that sum to 1.

**Step D2 — Revenue re-attribution.** The cost engine resolves a revenue line the way it resolves a cost line: from the department the ledger states, and the reporting line COA gives the account. That is wrong twice over for a sale.

- **The department.** An invoice raised by a representative office states the office, which is a place, not a profit centre; the sale belongs to whoever performed the service.
- **The reporting line.** COA keys it on the account alone, so every `4111-xx` line reads "intercompany Germany" no matter where the customer is. A sale to TÜV NORD Malaysia is intercompany *outside* Germany, which only the counterparty can tell you.

`sales_distribution` has already worked both out (§9), so the answers are carried across: `New Dept`, its code, `Dept_div`, `PC`, and the reporting line with the code and label that must agree with it. Rows are matched on `(Ref No., account code, amount)` with a counter for the few invoices carrying two identical lines. The originating `Dept`/`Dept Code` are left as the ledger stated them, so the invoice's own wording survives for audit; only the receiving side moves. **Amounts are never touched**, which is why this sits before validation rather than hiding from it. A revenue row with no counterpart keeps what it had; a month with no sales distribution built keeps the ledger's attribution throughout.

**Step E — Overhead sweep.** After Steps A–D2, the administrative departments do not keep the cost they have accumulated: it is pushed onto the revenue-generating departments. Per period:

1. **Reverse.** For every dept whose `PC` bucket is `Administration Indonesia` and whose Step-D total is non-zero, emit one row at `Percentage = 1` with `Allocation = −(its net position)`. `New Dept = Dept =` that dept.

   **Net, not gross.** Revenue earned by an administrative department settles against that department's own cost first; only what remains is pushed out. Both sides are stored positive, so revenue enters the pool with its sign flipped: `net = Σ cost − Σ revenue`. A department that earns more than it spends produces a negative pool, which the sweep hands out as a negative charge — still zero-sum, no special case.
2. **Pool.** `pool = Σ` of the reversed amounts.
3. **Charge out.** Take the `FTE - All` roster from `ALLOCATION`, drop the swept (administrative) depts, renormalise the remaining shares over their own sum and **round to 4 decimals** — the precision the workbook states. Emit one row per receiving dept with `Amount = pool`, `Percentage = share`, `Allocation = pool × share`.

These rows are **derived, not sourced**: they carry no `gl_line_id`, `Type`, `Ref No.` or `Contact`. They are booked to COA account `7501-00-000 Allocation Overhead` (which carries its own reporting line), dated the 1st of the period, described `Allocation Overhead <MMYY>`, and labelled `FTE - PC`. `Dept` is set to the department the row sits on, its code resolved back out of the `PC` master so `Dept_div`/`PC` come from a code like everywhere else, and `Debit`/`Credit` restate the signed `Amount` the way the GL feed does.

> The label is deliberately not `FTE - All`, and carries neither the month nor the department. The weights start from that method's roster but drop every administrative department before renormalising, so what spreads the pool is the headcount of the *other* profit centres — `FTE - All` would name a split the block does not use. The month is already `period` and `date`, and the department its own column, so repeating either in the label only restated it.

> **Zero-sum invariant:** the block sums to 0, so the grand total is unchanged and Step E can never create or destroy cost. Rounding to 4 dp can leave the shares fractionally off 1.0; the residual is added to the largest receiver so the invariant holds exactly (and a warning is logged if it was more than float noise).

> Disable with `--no-overhead` to see where cost lands before the sweep.

> **Sign handling:** never take absolute values. A credit (negative `Amount`) distributes to proportionally negative allocations.

> **Unmatched-method guard:** if a line resolves to a `method` that has **no** rows in `ALLOCATION` (or, for `Lab Distribution`, no rows for that `Account Name`), do **not** silently drop it. Route it to a `rejects` frame and log it (see §5).

---

## 3. ETL PIPELINE (ordered)

**Extract**
1. Read the GL fact: `gl_entry` for `--period` (`--gl-from-db`), or the workbook's `GL` sheet. Read the basis: the `basis_*` tables for `--period` (`--basis-from-db`), or the workbook's reference sheets. With both from the database the workbook is not opened at all. Keep `Ref No.`, `Account Code`, `Dept Code` as strings.
2. Filter the GL to `--period` (period derived from each row's date, `MMM-YYYY`), so this month's basis is applied only to this month's lines.
3. Normalise: strip whitespace, standardise NULLs, coerce `Debit`/`Credit`/`Percentage`/`Amount` to numeric (`errors="raise"`), parse `Date`.
4. Build lookup frames: `dept_to_bucket`/`code_to_bucket`, `code_to_dept`/`_div`/`_pc`, `code_to_reporting{,_code,_acct}`, `rule` (`LOGIC`, with the duplicate-key check), `alloc_lab` / `alloc_other` (`ALLOCATION`, split on the conditional join), `sweep_depts` (PC bucket = `Administration Indonesia`).

**Transform**
5. Compute `Amount` on `GL` (Debit − Credit; mirrored for `4xxx`).
6. Attach bucket + reporting line/code/label (Step A).
7. Resolve `method` (Step B).
8. Split into `direct` and `to_distribute` (Step C predicate = `method.isna()`).
9. `direct`: assign `New Dept = Dept`, `Percentage = 1.0`, `Allocation = Amount`.
10. `to_distribute`: merge to `alloc` (conditional key for `Lab Distribution`), compute `Allocation = Amount * Percentage`. Capture unmatched → `rejects`.
11. `pd.concat([direct, distributed])`; resolve the receiving code and enrich `Dept`/`Dept_div`/`PC` from it (Step D); build derived string columns (§4); sort by `gl_line_id` then `New Dept`.
12. Re-attribute revenue rows from `sales_distribution` for the period, when it is available (Step D2).
13. Sweep administrative overhead onto the revenue-generating depts (Step E), producing a separate zero-sum block.
14. Run the validation gate (§5) against the Step A–D2 output plus the Step-E block. Fail the run (raise) on any breach, then concatenate the two into the final frame.
15. `drop_empty_allocations` — leave out the rows that allocate nothing. **After** validation, never before, so the reconciliation gates always see the complete row set and can never be satisfied by rows this removed. Two guards: a row goes only when its percentage *and* its allocation are zero (so a percentage rounded to zero that still carries money survives), and a GL line never disappears entirely (where all of a line's rows are empty the lot is kept, so the line stays traceable).

**Load**
16. Assert the period is open before any write.
17. Persist the recomputed `ALLOCATION` back to `basis_allocation` when `--recompute-basis` was used (full replace of the period's rows — no duplicate build-up).
18. Write the snapshot to `distribution` + `distribution_run` with `--to-db` (full replace of the period).
19. Write the reference workbook last — `Distribution` (§4) + `Reconciliation` (§5) + `rejects` if any. It is a reference copy, not the record, so it must not stand between a validated result and the database: once the snapshot is written, a file that cannot be saved is logged as a missing copy (with the command to re-create it) rather than failing the run. AUG-2026 hit exactly that — openpyxl died with `[Errno 60] Operation timed out` mid-save and took the whole run down with it, snapshot included, though every figure had already validated.

---

## 4. OUTPUT CONTRACT

### 4.1 The `Distribution` sheet (22 columns, in order)

V.05 added `Reporting Code` and `Reporting Account`, renamed `Div` → `Dept_div`, and lower-cased the `Date` header to `date`.

| # | Column | Source / formula |
|---|---|---|
| 1 | date | GL.Date (1st of the period for Step-E rows) |
| 2 | Type | GL.Type |
| 3 | Ref No. | GL.`Ref No.` |
| 4 | Contact | GL.Contact |
| 5 | Description | GL.Description |
| 6 | Note | GL.Note |
| 7 | Code | GL.`Account Code` |
| 8 | Account Name | GL.`Account Name` |
| 9 | Account | `Code & " " & Account Name` |
| 10 | Reporting Code | COA via Code; from `RL` for re-attributed revenue (Step D2) |
| 11 | Reporting Account Name | COA.`Reporting Line` via Code; from sales for re-attributed revenue |
| 12 | Reporting Account | COA.`Reporting Account` via Code; rebuilt as `<code> <line>` for re-attributed revenue |
| 13 | Dept | **raw** GL.Dept (unchanged — the ledger's own wording) |
| 14 | New Dept | receiving dept, named by its code (= Dept for direct charges) |
| 15 | Dept_div | PC.Div via the **receiving** dept code |
| 16 | PC | PC.PC via the **receiving** dept code |
| 17 | Debit | GL.Debit |
| 18 | Credit | GL.Credit |
| 19 | Amount | Debit − Credit (mirrored for `4xxx`) |
| 20 | Percentage | 1 (direct) or ALLOCATION.Percentage |
| 21 | Allocation | Amount × Percentage |
| 22 | Distribution And Allocation | the `ALLOCATION` method that produced the row, exactly as `basis_allocation` spells it; the sweep label for Step E; blank for direct charges |

**Column 22 is the method, and nothing appended.** The receiving department is already its own column, so naming it here only restated it.

The pipeline carries the stable internal names (`Date`, `Div`) end to end and applies the workbook's spelling only when writing the sheet (`config.OUTPUT_HEADERS`), so the DB mapping and every transform stay on one vocabulary.

### 4.2 The `distribution` table

The same rows, plus what a queryable snapshot needs and a sheet has no room for:

| Column | Why |
|---|---|
| `run_id`, `loaded_at` | ties every row to its `distribution_run` record |
| `period` | the month (DATE, 1st), derived per row from the GL date — the snapshot is self-describing |
| `gl_line_id` | the stable source-line id, so any allocated figure traces back to its journal line (NULL on Step-E rows, which have no source line) |
| `dept_code`, `new_dept_code` | the department keys behind the two names |
| `method` | the resolved rule, separately from the audit label |

`distribution_run` holds one row per run: source and allocated totals, variance, the row counts, the `recompute_basis` flag and the input path.

---

## 5. VALIDATION & RECONCILIATION (hard gates — fail closed)

1. **Grand-total tie-out:** `Distribution.Allocation.sum()` == `GL.Amount.sum()` within `max(1e-6, |source| × 1e-13)` (report absolute variance). The relative arm absorbs float64 summation noise, which grows with the size of the total — a ~2.5e10 total accumulates ~1e-5 of noise, far below a cent but above a flat `1e-6`.
1b. **Overhead sweep is zero-sum:** the Step-E block nets to 0 within the same tolerance, so it can only move cost between departments.
2. **Per-line conservation:** for each GL line, `Σ child Allocation == Amount` (tolerance `1e-6`). Applied to the Step A–D2 output; Step-E rows have no source line and are excluded.
3. **Percentage integrity:** for each distributed `(method [, Account Name])` key present in the run, factors sum to `1.0 ± 1e-6`; warn on keys that don't.
4. **No orphan rules:** every resolved `method` exists in `ALLOCATION`; `rejects` frame must be empty (or explicitly signed-off).
5. **Referential integrity:** every `Dept` and `New Dept` exists in `PC`; every `Account Code` exists in `COA`. List misses.
6. **Row-count sanity:** direct rows == count of GL lines without a rule; distributed rows == Σ receiving-dept counts per matched method.
7. **Sign check:** count and total of negative allocations reconcile to negative source lines.
8. **Ambiguous rule:** duplicate `LOGIC` keys `(Account Code, Account Name, bucket)` raise before any line is distributed.

**The overhead pool is read off the receiving side**, not as "the sum of the negative rows". A swept department can net *negative* — an internal service charge credited to it (5100) reduces its expense, and a reclass can take the whole balance below zero — and its reversal row is then positive, so a sign test drops it from the pool and overstates the figure by its whole balance. AUG-2026 reported 2,780,924,579.39 against an actual 1,849,806,895.82, the difference being Comp., Transf. & Improvement at −931,117,683.57. The receiving rows are `overhead_weights`' roster, which excludes the swept depts by construction, so splitting on that is exact whatever the signs.

Run as a separate gate, before distributing (`--verify-basis`, read-only, exits non-zero on failure — usable as a pre-close check):

9. **COA agrees with the reporting-line master:** each account's reporting code, line name and label all name the same `RL` line. Renumbering an account into a different line updates some and leaves the rest — `5100 Internal services charges` moved from revenue to cost of sales carrying the revenue line's code and label, and the label is what the output reports under.
10. **`basis_allocation` still agrees with `basis_fte`/`basis_rev`:** recompute the derived factors and report the drift per method, so a month whose register changed after its allocation was built cannot be closed quietly.

Emit a `Reconciliation` sheet: source total, allocated total, variance, #GL lines, #output rows, #direct, #distributed, #overhead, overhead pool, #rejects. The `distribution_run` row carries the same figures bar the two overhead counts, plus the `recompute_basis` flag and the input path.

---

## 6. NON-FUNCTIONAL REQUIREMENTS

- **Stack:** Python ≥3.10, `pandas`, `numpy`, `openpyxl`/`xlsxwriter`, `SQLAlchemy` + `PyMySQL` for the MySQL basis/snapshot, `alembic` for its schema (the `cost` migration tree, separate from `finance`), `python-dotenv` for `COST_DB_*`; `logging` for the audit trail.
- **Config-driven:** input path, sheet names, tolerances, output path, the scopes, the sweep parameters and the `Lab Distribution` special case all in `cost_distribution/config.py`, overridable via `COST_DIST_*` — no magic strings in logic.
- **Idempotent & pure:** transformations are functions of inputs only; no in-place mutation of source frames; deterministic ordering (sort by `gl_line_id` then `New Dept`). Every write path replaces its period rather than appending, so a re-run is a correction.
- **Vectorised:** use merges/`groupby`, not row loops. The `Lab Distribution` conditional join is the only branch.
- **Auditability:** carry a stable `gl_line_id` from source through to every child row; stamp every basis row (`created_at`/`updated_at`, WIB, maintained by the database); record every run in `distribution_run`.
- **Closable:** `--close-period` locks a month against further writes and `--reopen-period` unlocks it; a correction to a closed month is a deliberate act with a note attached.
- **Structure:** modular functions — `extract()`, `build_lookups()`, `resolve_rule()`, `distribute()`, `enrich()`, `sweep_overhead()`, `validate()`, `load()` — plus a `run()` orchestrator, a `main()` CLI, and a `--dry-run` that validates without writing anything.

---

## 7. EDGE CASES TO HANDLE EXPLICITLY

- GL line with **zero** `Amount` (Debit == Credit) → still emit rows; allocations are 0 (and are then left out of the output, unless that is all the line has).
- **Renamed departments.** A stored name that is no longer in the `PC` master, or that is now another department's name, must resolve by `Dept Code`. Never by name where a code exists.
- **Whitespace / casing** mismatches between `GL.Account Name` and `LOGIC`/`ALLOCATION.Account Name` (critical for the rule key and for `Lab Distribution`) → normalise before joining; report residual misses.
- `Lab Distribution` account present in `LOGIC` but **missing** in `ALLOCATION` for that account name → reject + log, do not drop.
- `All Account` used as a `Lab Distribution` account name → fail; that method splits by account.
- **Percentage set ≠ 1** for a method → warn, still process, surface variance in reconciliation.
- **An empty scope** (a Tower with no headcount, a division with no revenue) → leave the stored percentages alone; writing zeros leaves that method's cost unallocated and fails the tie-out.
- **Duplicate** `LOGIC` keys → detect and fail (ambiguous rule).
- **A revenue line with no sales counterpart** → keep the ledger's attribution; do not drop it and do not guess.
- **A month with no `sales_distribution`** → run anyway, with revenue attributed as the ledger states it; log that it happened.
- **A closed period** → refuse the write with a clear message naming the period, before anything is deleted.
- Non-IDR `Curr` rows → amounts are assumed pre-converted to IDR; assert no FX step is required, or flag if a rate table is later introduced.

---

## 8. OPERATIONS

The monthly sequence, and the shortcuts that wrap it, are in `METHODOLOGY.md` ("Monthly run book"). In outline, for one month `P`:

```bash
make cost-update P=SEP-2026     # rebuild-rev -> rebuild-allocation -> import GL
                                # from accounting -> verify-basis -> run to DB
make cost-check  P=SEP-2026     # the same run, validating only, writing nothing
make cost-close  P=SEP-2026     # lock the month
```

Deliverables of the project as specified:

1. A runnable Python package implementing §3 with the function structure in §6 — `cost_distribution/` (`pipeline.py`, `basis.py`, `config.py`, `sales_rules.py`, `periods.py`), with its loaders in `load/` and its schema in `models/cost_distribution.py` + `alembic/cost/`.
2. The snapshot in `distribution` + `distribution_run`, and the reference workbook: `Distribution` (§4.1) + `Reconciliation` (§5) + `rejects` (if any).
3. A **methodology note** (stakeholder-facing): inputs, the rule→basis mechanism, controls, and the reconciliation result — written so a controller can sign off the allocation without reading code. `cost_distribution/METHODOLOGY.md`.

---

## 9. SIBLING MODULE — sales distribution

Where the cost engine *splits* a GL line across receiving departments, this one splits nothing: a sale belongs to the department that made it. "Distribution" here means resolving the attributes group reporting needs. It is specified alongside the cost engine because Step D2 reads its output.

**Grain and spine.** One row per invoice service line, from `accounting.sales_invoice` and `accounting.sales_return` for the month (approved only). Returns are part of the month's sales — leaving them out would report gross revenue as if nothing had been credited back — and enter negative. **Revenue is what sits on a 4-prefix account**: the A/R row is `1121-xx` and the tax row `2124-xx`, so the account tells them apart on its own. Keying on `service_code` instead quietly dropped the revenue Zahir states in `others[]` rather than as a line item — a real sale with no service attached, 12,369,138.75 of it in SEP-2026 alone. Each line's VAT is folded in from its tax rows, matched by stripping the `_tax` (and, for returns, `_rev`) suffix off the line id.

**Resolution**, from four masters:

| Master | Answers |
|---|---|
| `basis_coa` | account code → `income_type` (*what was sold*) |
| `basis_location` | counterparty → `classification` + `country` (*to whom, and where*) |
| `basis_rl` | (`income_type`, `classification`, `location`) → reporting line |
| `basis_pc` | `dept_code` → dept / div / profit centre |

Two of those deserve a note. **The counterparty master is an exceptions list** (§1.8), so an unknown contact is not an error — it takes *third parties* / *outside Germany*, while an unknown *account* or *department* is an error, because those are closed vocabularies the masters are supposed to cover in full. **The department comes from the code, never the name**, exactly as in the cost engine.

**Representative offices.** `D07` and `D08` raise invoices without performing the work: they are branch offices — a place, not a profit centre, which is why each is its own PC in `basis_pc` — so their sales are reassigned to the department the *service* names, via `basis_service`, and the department code is rewritten to match so the row stays self-consistent. With no service master loaded the rows stay on the office, which the caller then sees as an unresolved department rather than as a silently mis-assigned one.

**Nothing is dropped.** A line the masters cannot resolve comes back with the offending column NULL for `unresolved()` to report, and the run refuses rather than writing a short month: silently discarding it would understate revenue.

Output: `sales_distribution` (full replace of the period) + `sales_distribution_run` (line counts, subtotal / VAT / grand total, unresolved count). Run it **before** the cost distribution for the same month, so Step D2 has something to read:

```bash
make sales-dist P=SEP-2026          # build and store the month
make sales-dist-check P=SEP-2026    # resolve and report, write nothing
make sales-dist-seed FILE=…         # refill the sales masters from the reference workbook
```
