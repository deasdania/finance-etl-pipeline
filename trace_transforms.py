#!/usr/bin/env python
"""
Trace how each callback transforms into journal entries
"""
import json
import os
from dotenv import load_dotenv
from sqlalchemy import create_engine, text
from transforms.receivable_payment import transform_receivable_payment

load_dotenv()

SOURCE_DB_URL = os.getenv('SOURCE_DB_URL')
if not SOURCE_DB_URL:
    from etl_pipeline import SOURCE_DB
    host = SOURCE_DB['host']
    port = SOURCE_DB['port']
    user = SOURCE_DB['user']
    password = SOURCE_DB['password']
    database = SOURCE_DB['database']
    SOURCE_DB_URL = f'mysql+mysqlconnector://{user}:{password}@{host}:{port}/{database}'

engine = create_engine(SOURCE_DB_URL, future=True)

callback_ids = [
    '82aa03fe-2ade-4a98-b60c-b3a232546be3',  # POST
    'adfbf6d6-8a66-4f7d-8926-4cad9f7d7651',  # PATCH
    'eac0a251-2864-4548-953a-3861b9294b20'   # PUT
]

print("Tracing transforms for each callback:")
print("=" * 120)

with engine.connect() as conn:
    for i, cb_id in enumerate(callback_ids, 1):
        result = conn.execute(text("SELECT method, created_at, body FROM callback_zahir WHERE id = :cb_id"), 
                             {"cb_id": cb_id})
        row = result.fetchone()
        
        if not row:
            print(f"Callback {i}: NOT FOUND")
            continue
        
        http_method, created_at, body = row
        
        try:
            payload = json.loads(body) if isinstance(body, str) else body
            if isinstance(payload, str):
                payload = json.loads(payload)
            
            method = payload.get("method")
            
            print(f"\nCallback {i}: {http_method} / {method}")
            print(f"  Created: {created_at}")
            print("-" * 120)
            
            # Transform
            try:
                rows = transform_receivable_payment(payload)
                
                print(f"  Generated {len(rows)} journal rows:")
                
                # Group by account code
                by_account = {}
                for r in rows:
                    acc = r.get('account_code')
                    if acc not in by_account:
                        by_account[acc] = []
                    by_account[acc].append(r)
                
                for acc_code in sorted(by_account.keys()):
                    rows_for_acc = by_account[acc_code]
                    print(f"\n    Account {acc_code}:")
                    for r in rows_for_acc:
                        debit = float(r.get('debit', 0))
                        credit = float(r.get('credit', 0))
                        src_line = r.get('source_line_id', '')
                        note = r.get('note', '')
                        print(f"      {note:<30} D={debit:>12,.0f} C={credit:>12,.0f}")
                        print(f"        source_line_id: {src_line}")
                
                # Show totals
                total_debit = sum(float(r.get('debit', 0)) for r in rows)
                total_credit = sum(float(r.get('credit', 0)) for r in rows)
                print(f"\n    Totals: Debit={total_debit:,.0f} Credit={total_credit:,.0f}")
                
            except Exception as e:
                print(f"  Transform ERROR: {e}")
                import traceback
                traceback.print_exc()
        
        except json.JSONDecodeError as e:
            print(f"  JSON ERROR: {e}")

print("\n" + "=" * 120)
