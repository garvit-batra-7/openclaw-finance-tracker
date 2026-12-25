"""Local dashboard. Listens on this computer only."""

import csv
import io
import json
import os
import re
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import analytics
import db
import market
import savings_plan
import splitwise
from run_pipeline import store_bill

HOST, PORT = "127.0.0.1", int(os.environ.get("FINANCE_PORT", "8765"))
PAGE = Path(__file__).with_name("dashboard.html")


class BadInput(ValueError):
    pass


def paise(value, minimum=0):
    try:
        amount = round(float(str(value).replace(",", "").replace("₹", "")) * 100)
    except ValueError:
        raise BadInput("Enter an amount in rupees")
    if amount < minimum or amount > 10**13:
        raise BadInput("That amount is out of range")
    return amount


def text(value, limit=500):
    return str(value or "").strip()[:limit]


def edit_transaction(conn, d):
    row = conn.execute("SELECT * FROM transactions WHERE id=?", (int(d["id"]),)).fetchone()
    if not row:
        raise BadInput("Transaction not found")
    kind = d.get("type", row["transaction_type"])
    if kind not in db.TYPES:
        raise BadInput("Unknown type")
    category = text(d.get("category", row["category"]), 60) or None
    notes = text(d.get("notes", row["notes"]), 1000)
    reason = None if d.get("reviewed", True) else row["review_reason"]
    conn.execute("UPDATE transactions SET transaction_type=?,category=?,notes=?,review_reason=?,"
                 "user_edited=1,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                 (kind, category, notes, reason, row["id"]))
    changed = 1
    if d.get("apply_all"):
        key = db.merchant_key(row["merchant"])
        conn.execute("INSERT OR REPLACE INTO merchant_rules VALUES (?,?,?)", (key, kind, category))
        for other in conn.execute("SELECT id,merchant FROM transactions WHERE user_edited=0 "
                                  "AND direction=?", (row["direction"],)).fetchall():
            if db.merchant_key(other["merchant"]) == key:
                conn.execute("UPDATE transactions SET transaction_type=?,category=?,review_reason=NULL "
                             "WHERE id=?", (kind, category, other["id"]))
                changed += 1
    return {"changed": changed}


def set_balance(conn, d):
    if not conn.execute("SELECT 1 FROM accounts WHERE code=? AND kind='savings'",
                        (d.get("account"),)).fetchone():
        raise BadInput("Unknown account")
    conn.execute("INSERT OR REPLACE INTO balance_snapshots VALUES (?,?,?,'you')",
                 (d["account"], db.now_iso(), paise(d.get("amount"))))


def set_budget(conn, d):
    category = text(d.get("category"), 60)
    if not category:
        raise BadInput("Pick a category")
    amount = paise(d.get("amount"))
    if amount:
        conn.execute("INSERT OR REPLACE INTO budgets VALUES (?,?)", (category, amount))
    else:
        conn.execute("DELETE FROM budgets WHERE category=?", (category,))


def set_planned(conn, d):
    if d.get("delete"):
        conn.execute("DELETE FROM planned WHERE id=?", (int(d["delete"]),))
        return
    day = int(d.get("day") or 0)
    if not text(d.get("name")) or not 1 <= day <= 31 or d.get("direction") not in ("in", "out"):
        raise BadInput("Enter a name, an amount and a day from 1 to 31")
    conn.execute("INSERT INTO planned(name,amount_paise,day,direction) VALUES (?,?,?,?)",
                 (text(d["name"], 80), paise(d.get("amount"), 1), day, d["direction"]))


def set_plan(conn, d):
    items = [{"name": text(i.get("name"), 60) or "Fixed cost", "amount": paise(i.get("amount"))}
             for i in list(d["fixed"])[:30] if str(i.get("amount") or "").strip()]
    save_pct, fun_pct = float(d["save_pct"]), float(d["fun_pct"])
    if not (0 <= save_pct <= 100 and 0 <= fun_pct <= 100 and save_pct + fun_pct <= 100):
        raise BadInput("The two percentages must add up to 100 or less")
    savings_plan.save_plan(conn, paise(d.get("salary"), 1), items, save_pct, fun_pct)


def set_goal(conn, d):
    if d.get("delete"):
        conn.execute("DELETE FROM goals WHERE id=?", (int(d["delete"]),))
        return
    if d.get("id"):  # move money into or out of a goal
        amount = paise(d.get("amount"), 1) * (-1 if d.get("take") else 1)
        done = conn.execute("UPDATE goals SET saved_paise=saved_paise+? WHERE id=? AND saved_paise+?>=0",
                            (amount, int(d["id"]), amount))
        if not done.rowcount:
            raise BadInput("That is more than this goal has set aside")
        return
    name, when = text(d.get("name"), 80), str(d.get("date") or "") or None
    if not name:
        raise BadInput("Name the goal")
    if when:
        try:
            when = date.fromisoformat(when).isoformat()
        except ValueError:
            raise BadInput("Enter the target date")
    # Adding a name again changes its target and date and keeps the money set aside.
    conn.execute("INSERT INTO goals(name,target_paise,saved_paise,target_date) VALUES (?,?,?,?) "
                 "ON CONFLICT(name) DO UPDATE SET target_paise=excluded.target_paise, "
                 "target_date=COALESCE(excluded.target_date,target_date)",
                 (name, paise(d.get("amount"), 1), paise(d.get("saved") or 0), when))


def set_bill(conn, d):
    if d.get("paid"):
        conn.execute("UPDATE card_bills SET paid_on=? WHERE id=?", (db.now_iso(), int(d["paid"])))
        return
    if not conn.execute("SELECT 1 FROM accounts WHERE code=? AND kind='card'", (d.get("account"),)).fetchone():
        raise BadInput("Pick a card")
    try:
        due = date.fromisoformat(str(d.get("due"))).isoformat()
    except ValueError:
        raise BadInput("Enter the due date")
    store_bill(conn, {"account": d["account"], "due_date": due,
                      "amount_paise": paise(d.get("amount")), "source": "you"})


def add_splitwise(conn, d):
    try:
        if d.get("file"):
            return splitwise.import_export(conn, str(d["file"]))
        if d.get("delete"):
            conn.execute("DELETE FROM splitwise WHERE month=?", (splitwise.month_of(d["delete"]),))
            return
        splitwise.save_month(conn, splitwise.month_of(d.get("month")), d.get("paid"), d.get("share"),
                             d.get("category"))
    except splitwise.SplitwiseError as exc:
        raise BadInput(str(exc))


def set_holding(conn, d):
    if d.get("delete"):
        conn.execute("DELETE FROM holdings WHERE id=?", (int(d["delete"]),))
        return
    name, units, price = text(d.get("name"), 120), float(d.get("units") or 0), float(d.get("price") or 0)
    isin = text(d.get("isin"), 12).upper()
    if not name or units <= 0 or price <= 0:
        raise BadInput("Enter a name, units and price")
    if isin and not re.fullmatch(r"[A-Z]{2}[A-Z0-9]{9}\d", isin):
        raise BadInput("That ISIN does not look right")
    values = (name, text(d.get("kind"), 40) or "Mutual fund", isin, units, db.now_iso(), price,
              db.now_iso()[:10], paise(d["invested"]) if d.get("invested") else None)
    if d.get("id"):
        old = conn.execute("SELECT price,price_as_of FROM holdings WHERE id=?", (int(d["id"]),)).fetchone()
        if old and abs(old["price"] - price) < 1e-6:  # adding a cost must not make an old price look new
            values = (*values[:6], old["price_as_of"], values[7])
        conn.execute("UPDATE holdings SET name=?,kind=?,isin=?,units=?,units_as_of=?,price=?,"
                     "price_as_of=?,invested_paise=?,estimated=0,note='' WHERE id=?", (*values, int(d["id"])))
    else:
        conn.execute("INSERT INTO holdings(name,kind,isin,units,units_as_of,price,price_as_of,"
                     "invested_paise) VALUES (?,?,?,?,?,?,?,?)", values)


ACTIONS = {"/api/transaction": edit_transaction, "/api/balance": set_balance,
           "/api/budget": set_budget, "/api/planned": set_planned, "/api/holding": set_holding,
           "/api/bill": set_bill, "/api/goal": set_goal, "/api/plan": set_plan, "/api/splitwise": add_splitwise}


def export_csv(conn, filters):
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["date", "merchant", "amount_inr", "direction", "type", "payment_method",
                     "category", "account", "reference", "notes"])
    # A leading apostrophe stops spreadsheets running text as a formula.
    safe = lambda v: "'" + v if isinstance(v, str) and v[:1] in "=+-@" else v
    for r in analytics.search(conn, filters, limit=1_000_000)["items"]:
        writer.writerow([safe(v) for v in (
            r["transaction_date"], r["merchant"], r["amount_paise"] / 100, r["direction"],
            r["transaction_type"], r["payment_method"], r["category"], r["account"],
            r["reference"], r["notes"])])
    return out.getvalue()


class Handler(BaseHTTPRequestHandler):
    def reply(self, body, kind="application/json", status=200, extra=()):
        raw = body.encode()
        self.send_response(status)
        for name, value in (
                ("Content-Type", f"{kind}; charset=utf-8"), ("Content-Length", str(len(raw))),
                ("Cache-Control", "no-store"), ("X-Frame-Options", "DENY"),
                ("X-Content-Type-Options", "nosniff"),
                ("Content-Security-Policy", "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                 "style-src 'self' 'unsafe-inline'; img-src 'self' data:"), *extra):
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(raw)

    def local(self):
        """Refuse requests that another website makes through the browser."""
        host = self.headers.get("Host", "")
        origin = self.headers.get("Origin")
        return (re.fullmatch(r"(localhost|127\.0\.0\.1):\d+", host)
                and origin in (None, f"http://{host}"))

    def handle_request(self, work):
        if not self.local():
            return self.reply('{"error":"Not allowed"}', status=403)
        conn = None
        try:
            conn = db.connect()
            work(conn)
        except (BadInput, KeyError, TypeError, ValueError) as exc:
            message = str(exc) if isinstance(exc, BadInput) else "That input could not be read"
            self.reply(json.dumps({"error": message}), status=400)
        except Exception as exc:
            print("error:", repr(exc))
            self.reply('{"error":"Something went wrong; see the dashboard log"}', status=500)
        finally:
            if conn:
                conn.close()

    def do_GET(self):
        url = urlparse(self.path)
        f = {k: v[0] for k, v in parse_qs(url.query).items()}

        def work(conn):
            if url.path == "/":
                self.reply(PAGE.read_text(encoding="utf-8"), "text/html")
            elif url.path == "/api/overview":
                month = f.get("month")
                if month and not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month):
                    raise BadInput("Bad month")
                self.reply(json.dumps(analytics.overview(conn, month)))
            elif url.path == "/api/transactions":
                self.reply(json.dumps(analytics.search(
                    conn, f, min(200, int(f.get("limit", 50))), max(0, int(f.get("offset", 0))))))
            elif url.path in ("/api/live", "/api/news"):
                held = analytics.holdings(conn)
                self.reply(json.dumps(market.live(held) if url.path == "/api/live" else market.news(held)))
            elif url.path == "/export.csv":
                self.reply("\ufeff" + export_csv(conn, f), "text/csv", extra=[
                    ("Content-Disposition", 'attachment; filename="transactions.csv"')])
            else:
                self.reply('{"error":"Not found"}', status=404)
        self.handle_request(work)

    def do_POST(self):
        action = ACTIONS.get(urlparse(self.path).path)

        def work(conn):
            if not action:
                return self.reply('{"error":"Not found"}', status=404)
            if "application/json" not in self.headers.get("Content-Type", ""):
                raise BadInput("Expected JSON")
            size = int(self.headers.get("Content-Length", 0))
            if size > 5_000_000:
                raise BadInput("Too much data")
            result = action(conn, json.loads(self.rfile.read(size))) or {}
            conn.commit()
            self.reply(json.dumps({"ok": True, **result}))
        self.handle_request(work)

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    start = db.create()
    with start:
        db.apply_config(start)
    start.close()
    print(f"Finance dashboard: http://{HOST}:{PORT}", flush=True)
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
