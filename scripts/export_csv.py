import csv
import sqlite3
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
DB = BASE / "data" / "finance.db"
OUT = BASE / "reports" / "transactions.csv"

OUT.parent.mkdir(mode=0o700, exist_ok=True)
with sqlite3.connect(DB) as conn, OUT.open("w", newline="", encoding="utf-8-sig") as f:
    writer = csv.writer(f)
    writer.writerow([
        "date", "description", "merchant", "amount_inr",
        "type", "category", "account", "source", "reference"
    ])
    for row in conn.execute("""
        SELECT transaction_date, description, merchant,
               amount_paise / 100.0, transaction_type,
               category, account, source, reference
        FROM transactions ORDER BY transaction_date
    """):
        writer.writerow(row)

print(f"CSV exported: {OUT}")
