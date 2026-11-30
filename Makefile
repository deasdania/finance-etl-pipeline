.PHONY: venv install run test clean migrate-source migrate-finance migrate rollback-source rollback-finance revision-source revision-finance cost-update cost-rev cost-check cost-seed cost-fixed cost-fill-codes cost-close cost-reopen migrate-cost sales-post sales-status sales-check sales-import sales-dist sales-dist-check sales-dist-seed cash-flow cash-flow-inputs

venv:
	python3 -m venv venv

install: venv
	venv/bin/pip install --upgrade pip
	venv/bin/pip install -r requirements.txt

run:
	venv/bin/python etl_pipeline.py

test:
	venv/bin/pytest tests/ -v

# --- Migrations ---

# Apply all pending migrations to both databases
migrate: migrate-finance

migrate-finance:
	venv/bin/alembic -c alembic/finance/alembic.ini upgrade head

# Rollback the last migration
rollback-finance:
	venv/bin/alembic -c alembic/finance/alembic.ini downgrade -1

# Auto-generate a new migration from model changes
# Usage: make revision-source msg="add index to transactions"
revision-finance:
	venv/bin/alembic -c alembic/finance/alembic.ini revision --autogenerate -m "$(msg)"

# --- Sales detail (manually imported sales invoices) ---

# Post the gl journal from whatever is currently in sales_detail. Idempotent:
# run it after every import or edit. Replaces each invoice's entry rather than
# appending, so re-running corrects instead of duplicating.
sales-post:
	venv/bin/python -m load.sales_detail_loader --post

# Which invoices are unposted, stale, or orphaned? Writes nothing; exits 1 when
# the ledger has fallen behind the table.
sales-status:
	venv/bin/python -m load.sales_detail_loader --status

# Validate without writing.
sales-check:
	venv/bin/python -m load.sales_detail_loader --post --dry-run

# Import the workbook itself (fills sales_detail AND posts the journal).
# Usage: make sales-import FILE=sales_detail.xlsx
sales-import:
	venv/bin/python -m load.sales_detail_loader --file $(or $(FILE),sales_detail.xlsx)

# --- Sales distribution ---

# Resolve one month of accounting.sales_invoice to its reporting lines and
# profit centres, and replace that month in distribution.sales_distribution.
# Usage: make sales-dist P=SEP-2026
sales-dist:
	@test -n "$(P)" || { echo "Usage: make sales-dist P=SEP-2026"; exit 1; }
	venv/bin/python -m load.sales_distribution --period $(P)

# Read-only: resolve the same month and report, writing nothing.
sales-dist-check:
	@test -n "$(P)" || { echo "Usage: make sales-dist-check P=SEP-2026"; exit 1; }
	venv/bin/python -m load.sales_distribution --period $(P) --dry-run

# Refill the sales masters (COA income type, RL triple, location, services) from
# the reference workbook. Run after editing it; the run itself reads the DB only.
# Usage: make sales-dist-seed FILE=transforms/sales_invoice_distribution.xlsx
sales-dist-seed:
	venv/bin/python -m load.sales_distribution --seed-basis $(or $(FILE),transforms/sales_invoice_distribution.xlsx)

# --- Cash flow statement ---

# Direct and indirect statement from accounting.gl, with the checks that tie both
# to the movement on the cash accounts. Prints the statements and writes a
# workbook to cash_flow/output/; nothing is written to the database.
# Usage: make cash-flow P=SEP-2026                 (one month)
#        make cash-flow P=SEP-2026 FROM=JAN-2026   (a range, e.g. year to date)
cash-flow:
	@test -n "$(P)" || { echo "Usage: make cash-flow P=SEP-2026 [FROM=JAN-2026]"; exit 1; }
	venv/bin/python -m load.cash_flow --period $(P) $(if $(FROM),--from $(FROM))

# Prefill accounting.opening_balance (every balance sheet account, as at AS_OF)
# and accounting.revenue_backfill (every 4xxx account, JAN..JUN-2026) with zero
# rows to fill in by hand. Idempotent: an existing row is never touched.
# Usage: make cash-flow-inputs [AS_OF=2025-12-31] [REV_FROM=JAN-2026] [REV_TO=JUN-2026]
cash-flow-inputs:
	venv/bin/python -m load.cash_flow --prepare-inputs $(if $(AS_OF),--as-of $(AS_OF)) $(if $(REV_FROM),--revenue-from $(REV_FROM)) $(if $(REV_TO),--revenue-to $(REV_TO))

# --- Cost distribution ---

# Full refresh for one month: picks up edits to basis_fte/basis_rev AND new
# postings in accounting.gl, then rewrites that period's snapshot.
# Usage: make cost-update P=JUL-2026
cost-update:
	@test -n "$(P)" || { echo "Usage: make cost-update P=JUL-2026"; exit 1; }
	venv/bin/python -m cost_distribution.pipeline --rebuild-rev --period $(P)
	venv/bin/python -m cost_distribution.pipeline --rebuild-allocation --period $(P)
	venv/bin/python -m cost_distribution.pipeline --import-gl-from-accounting --period $(P)
	venv/bin/python -m cost_distribution.pipeline --verify-basis --period $(P)
	venv/bin/python -m cost_distribution.pipeline --period $(P) --gl-from-db --basis-from-db --to-db

# Read-only: validate the same run without writing anything.
# Usage: make cost-check P=JUL-2026
# Recompute basis_rev's three percentage columns from its Amount column. Runs
# as the first step of cost-update; here on its own for when only the revenue
# figures changed.
# Usage: make cost-rev P=SEP-2026
cost-rev:
	@test -n "$(P)" || { echo "Usage: make cost-rev P=SEP-2026"; exit 1; }
	venv/bin/python -m cost_distribution.pipeline --rebuild-rev --period $(P)

cost-check:
	@test -n "$(P)" || { echo "Usage: make cost-check P=JUL-2026"; exit 1; }
	venv/bin/python -m cost_distribution.pipeline --verify-basis --period $(P)
	venv/bin/python -m cost_distribution.pipeline --period $(P) --gl-from-db --basis-from-db --dry-run

# Seed the global fixed split factors (Lab Distribution, Corporate Services,
# Surabaya Distribution, PE Product Distribution, Bank Administrative, Corporate
# Finance) from a month that already has them. They then carry into every month's
# rebuild until edited, so a new month needs no previous month to copy.
# Usage: make cost-fixed P=JUL-2026
cost-fixed:
	@test -n "$(P)" || { echo "Usage: make cost-fixed P=JUL-2026"; exit 1; }
	venv/bin/python -m cost_distribution.pipeline --import-fixed --period $(P)

# Write the department/account code into basis rows stored with only a name.
# The engine joins on codes; a row without one gets it from its name on every
# read, so this changes no figure — it makes the code part of the stored row.
# Only blank codes are filled, so it is safe to re-run.
# Usage: make cost-fill-codes            (every month)
#        make cost-fill-codes P=OCT-2026 (one month)
cost-fill-codes:
	venv/bin/python -m cost_distribution.pipeline --fill-codes $(if $(P),--period $(P))

# Seed a brand-new month from the workbook. Run ONCE, before editing the basis —
# it replaces that period's basis_allocation/basis_fte/basis_rev. Do NOT run it
# for a month whose FTE/REV you maintain yourself: those rows are replaced by the
# workbook's. Such a month needs only `make cost-update` (the rebuild builds its
# ALLOCATION from basis_fixed).
# Usage: make cost-seed P=AUG-2026
cost-seed:
	@test -n "$(P)" || { echo "Usage: make cost-seed P=AUG-2026"; exit 1; }
	venv/bin/python -m cost_distribution.pipeline --import-basis --period $(P)

# Usage: make cost-close P=JUL-2026 note="audit sign-off"
cost-close:
	@test -n "$(P)" || { echo "Usage: make cost-close P=JUL-2026 note=\"...\""; exit 1; }
	venv/bin/python -m cost_distribution.pipeline --close-period --period $(P) --note "$(note)"

cost-reopen:
	@test -n "$(P)" || { echo "Usage: make cost-reopen P=JUL-2026"; exit 1; }
	venv/bin/python -m cost_distribution.pipeline --reopen-period --period $(P)

migrate-cost:
	venv/bin/alembic -c alembic/cost/alembic.ini upgrade head

clean:
	rm -rf venv __pycache__ *.log
