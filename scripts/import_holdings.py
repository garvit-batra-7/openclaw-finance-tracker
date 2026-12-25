"""Load an Upstox holdings report (.xlsx). Reads only ISIN, name, quantity and price.

Replaces the holdings that carry an ISIN; anything added by hand without one stays.
"""

import sys
import warnings
from datetime import datetime

import openpyxl

import db
from run_pipeline import fund_prices


def read_report(path):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        sheet = openpyxl.load_workbook(path, data_only=True).worksheets[0]
    rows = list(sheet.iter_rows(values_only=True))
    till = next(r[1] for r in rows if r[0] == "Report Date Till")
    head = next(i for i, r in enumerate(rows) if r[0] == "ISIN")
    col = {name: i for i, name in enumerate(rows[head])}
    items = []
    for r in rows[head + 1:]:
        quantity = r[col["Current Qty"]]
        if not quantity:
            continue
        items.append({"isin": r[0], "name": str(r[col["Scrip Name"]]).strip(),
                      "units": float(quantity), "price": r[col["Valuation"]] / quantity,
                      "date": r[col["Value Date"]].date().isoformat()})
    return datetime.strptime(till, "%d-%m-%Y").date().isoformat(), items


def save(conn, till, items, names):
    conn.execute("DELETE FROM holdings WHERE isin<>''")
    for h in items:
        fund = h["isin"].startswith("INF")
        conn.execute(
            "INSERT INTO holdings(name,kind,isin,units,units_as_of,price,price_as_of) "
            "VALUES (?,?,?,?,?,?,?)",
            (names.get(h["isin"], (h["name"],))[0], "Mutual fund" if fund else "Share",
             h["isin"], h["units"], f"{till}T23:59:59+05:30", h["price"], h["date"]))


if __name__ == "__main__":
    till, items = read_report(sys.argv[1])
    try:
        names = fund_prices({h["isin"] for h in items})
    except OSError:
        names = {}
    conn = db.create()
    with conn:
        save(conn, till, items, names)
    print(len(items), "holdings loaded as of", till)
