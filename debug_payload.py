#!/usr/bin/env python
"""
Debug the transform step by step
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

# Callback 1
cb_id = '82aa03fe-2ade-4a98-b60c-b3a232546be3'

with engine.connect() as conn:
    result = conn.execute(text("SELECT body FROM callback_zahir WHERE id = :cb_id"), 
                         {"cb_id": cb_id})
    row = result.fetchone()
    
    body = row[0]
    payload = json.loads(body) if isinstance(body, str) else body
    if isinstance(payload, str):
        payload = json.loads(payload)
    
    print("Callback 1 Payload Structure:")
    print("=" * 80)
    print(json.dumps(payload, indent=2, default=str))
