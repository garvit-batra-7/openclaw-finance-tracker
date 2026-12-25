"""Shared-flat spending. Turns what you paid into what was really yours.

Your spending = everything you paid - what you paid for the group + your share.
"""

import csv
import io
import re
from collections import Counter, defaultdict
from datetime import datetime

import db

CATEGORIES = {
    "groceries": "Groceries", "household supplies": "Groceries", "dining out": "Food & Dining",
    "liquor": "Food & Dining", "food and drink - other": "Food & Dining", "rent": "Rent",
    "electricity": "Utilities", "heat/gas": "Utilities", "water": "Utilities", "trash": "Utilities",
    "cleaning": "Utilities", "utilities - other": "Utilities", "tv/phone/internet": "Utilities",
    "maintenance": "Utilities", "services": "Utilities", "gas/fuel": "Fuel", "taxi": "Travel",
    "bus/train": "Travel", "plane": "Travel", "hotel": "Travel", "parking": "Travel", "car": "Travel",
    "movies": "Entertainment", "music": "Entertainment", "games": "Entertainment", "sports": "Entertainment",
    "entertainment - other": "Entertainment", "medical expenses": "Health", "pets": "Pets",
    "insurance": "Insurance", "furniture": "Shopping", "electronics": "Shopping", "clothing": "Shopping",
}


class SplitwiseError(ValueError):
    pass


def paise(value):
    try:
        return round(float(str(value).replace(",", "").replace("₹", "").strip() or 0) * 100)
    except ValueError:
        raise SplitwiseError(f"'{value}' is not an amount")


def month_of(value, today=None):
    """Accepts 2026-12, December, December 2026 or 'last month'."""
    today = today or datetime.now(db.IST).date()
    value = str(value or "").strip().lower()
    n = today.year * 12 + today.month - 1
    if value in ("this month", "current month"):
        return f"{n // 12}-{n % 12 + 1:02d}"
    if value in ("last month", "previous month"):
        return f"{(n - 1) // 12}-{(n - 1) % 12 + 1:02d}"
    if re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", value):
        return value
    m = re.fullmatch(r"([a-z]{3,9})\.?\s*(\d{4})?", value)
    if m:
        for i in range(12):  # a bare name means its most recent occurrence
            y, k = divmod(n - i, 12)
            name = datetime(2000, k + 1, 1).strftime("%B").lower()
            if name.startswith(m[1]):
                return f"{m[2] or y}-{k + 1:02d}"
    raise SplitwiseError("Give the month as 2026-12, December or last month")


def save_month(conn, month, paid, share, category=""):
    """Store typed totals. A repeat entry replaces the earlier one."""
    paid, share, category = paise(paid), paise(share), str(category or "").strip()[:60]
    if paid < 0 or share < 0:
        raise SplitwiseError("Amounts cannot be negative")
    if conn.execute("SELECT 1 FROM splitwise WHERE month=? AND source<>'typed'", (month,)).fetchone():
        raise SplitwiseError(f"{month} was already loaded from a Splitwise file; load a newer file instead")
    # A whole-month total and per-category amounts would count twice together.
    conn.execute("DELETE FROM splitwise WHERE month=? AND source='typed' AND (category=? OR "
                 + ("1=1)" if not category else "category='')"), (month, category))
    conn.execute("INSERT INTO splitwise(month,date,description,category,paid_paise,share_paise,source) "
                 "VALUES (?,?,?,?,?,?,'typed')", (month, f"{month}-01", "Month total", category, paid, share))


def read_export(text, owner):
    """Rows of a Splitwise 'Export as spreadsheet' file that involve the owner."""
    rows = [r for r in csv.reader(io.StringIO(text.lstrip("\ufeff"))) if any(c.strip() for c in r)]
    start = next((i for i, r in enumerate(rows)
                  if r[0].strip().lower() == "date" and "Cost" in [c.strip() for c in r]), None)
    if start is None:
        raise SplitwiseError("This does not look like a Splitwise export")
    head = [c.strip() for c in rows[start]]
    col = {name.lower(): i for i, name in enumerate(head)}
    if not {"description", "category", "currency"} <= set(col):
        raise SplitwiseError("This export is missing the description, category or currency column")
    first_member = max(col["cost"], col["currency"]) + 1
    members = head[first_member:]
    first_name = owner.split(" ")[0].lower()
    mine = [i for i, name in enumerate(members) if name.lower().split(" ")[0] == first_name]
    if len(mine) != 1:
        raise SplitwiseError(f"Could not tell which member is you: {', '.join(members)}")
    me, items, skipped = first_member + mine[0], [], Counter()
    for r in rows[start + 1:]:
        if len(r) <= me or r[col["description"]].strip().lower() == "total balance":
            continue
        kind = r[col["category"]].strip().lower()
        if kind == "payment":
            skipped["settlements"] += 1
            continue
        if r[col["currency"]].strip().upper() != "INR":
            skipped["other currencies"] += 1
            continue
        cost, net = paise(r[col["cost"]]), paise(r[me])
        if not net:
            skipped["not involving you"] += 1
            continue
        try:
            day = datetime.strptime(r[0].strip()[:10], "%Y-%m-%d").date().isoformat()
        except ValueError:
            raise SplitwiseError(f"Could not read the date '{r[0]}'")
        # The file gives paid minus share. A positive figure means you paid.
        paid, share = (cost, cost - net) if net > 0 else (0, -net)
        items.append({"month": day[:7], "date": day, "description": r[col["description"]].strip()[:200],
                      "category": CATEGORIES.get(kind, "Other"), "paid": paid, "share": share})
    return "file:" + "|".join(sorted(members)), items, skipped


def import_export(conn, text):
    row = conn.execute("SELECT value FROM settings WHERE key='owner'").fetchone()
    source, items, skipped = read_export(text, row["value"] if row else "")
    if not items:
        raise SplitwiseError("No shared expenses for you in this file")
    # A new export of the same group replaces the old one, edits included.
    conn.execute("DELETE FROM splitwise WHERE source=?", (source,))
    for month in {i["month"] for i in items}:
        conn.execute("DELETE FROM splitwise WHERE month=? AND source='typed'", (month,))
    conn.executemany(
        "INSERT INTO splitwise(month,date,description,category,paid_paise,share_paise,source) "
        "VALUES (:month,:date,:description,:category,:paid,:share,:source)",
        [{**i, "source": source} for i in items])
    return {"items": len(items), "months": sorted({i["month"] for i in items}), "skipped": dict(skipped)}


def adjustments(conn, month):
    """Per category: what to add to your payments to get your own spending."""
    out = defaultdict(int)
    for r in conn.execute("SELECT category, SUM(share_paise-paid_paise) a FROM splitwise "
                          "WHERE month=? GROUP BY category", (month,)):
        out[r["category"]] += r["a"]
    return dict(out)


def totals(conn, month):
    r = conn.execute("SELECT COUNT(*) n, COALESCE(SUM(paid_paise),0) paid, COALESCE(SUM(share_paise),0) share "
                     "FROM splitwise WHERE month=?", (month,)).fetchone()
    return {"month": month, "entries": r["n"], "paid": r["paid"], "share": r["share"]}
