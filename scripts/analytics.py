"""Every number shown by the dashboard, Openclaw and the daily summary."""

import calendar
import math
import re
from collections import defaultdict
from datetime import date, datetime, timedelta
from statistics import quantiles

import db
import savings_plan
import splitwise

SPEND = "transaction_type='expense'"


def rows(conn, sql, args=()):
    return [dict(r) for r in conn.execute(sql, args)]


def month_bounds(month):
    y, m = map(int, month.split("-"))
    return f"{month}-01", f"{y + m // 12}-{m % 12 + 1:02d}-01"


def shift(month, by):
    y, m = map(int, month.split("-"))
    n = y * 12 + m - 1 + by
    return f"{n // 12}-{n % 12 + 1:02d}"


def balances(conn):
    """Last known balance of each savings account, moved by later payments."""
    out = []
    for acc in rows(conn, "SELECT * FROM accounts WHERE kind='savings' ORDER BY name"):
        snap = conn.execute("SELECT * FROM balance_snapshots WHERE account=? "
                            "ORDER BY as_of DESC LIMIT 1", (acc["code"],)).fetchone()
        if not snap:
            out.append({**acc, "balance": None, "as_of": None, "since": 0})
            continue
        moved = conn.execute(
            "SELECT COALESCE(SUM(CASE direction WHEN 'in' THEN amount_paise ELSE -amount_paise END),0) s,"
            " COUNT(*) n FROM transactions WHERE account=? AND payment_method<>'Card' "
            "AND transaction_date>?", (acc["code"], snap["as_of"])).fetchone()
        out.append({**acc, "balance": snap["balance_paise"] + moved["s"],
                    "as_of": snap["as_of"], "since": moved["n"]})
    return out


def bills(conn, today=None):
    """Unpaid bills by due date, plus each card's usual statement and due days."""
    today = today or datetime.now(db.IST).date()
    out = rows(conn, "SELECT b.*, a.name, a.card_group FROM card_bills b JOIN accounts a ON a.code=b.account "
                     "WHERE b.paid_on IS NULL AND (b.amount_paise IS NULL OR b.amount_paise>0) ORDER BY due_date")
    for b in out:
        b["days"] = (date.fromisoformat(b["due_date"]) - today).days
    return out


def cards(conn):
    """What each card issuer is owed, split into billed and not yet billed.

    The total comes from the limit stated in the latest alert, moved by later
    spends and bill payments. Without a limit, only the bills are known.
    """
    due = defaultdict(int)
    for b in bills(conn):
        due[b["card_group"]] += b["amount_paise"] or 0
    out = []
    for g in rows(conn, "SELECT DISTINCT card_group g FROM accounts WHERE kind='card' ORDER BY g"):
        name = g["g"]
        snap = conn.execute("SELECT * FROM card_snapshots WHERE card_group=? ORDER BY as_of DESC LIMIT 1",
                            (name,)).fetchone()
        owed = due[name]
        if snap:
            members = "(SELECT code FROM accounts WHERE card_group=?)"
            later = conn.execute(
                "SELECT COALESCE(SUM(CASE direction WHEN 'out' THEN amount_paise ELSE -amount_paise END),0) s "
                "FROM transactions WHERE payment_method='Card' AND transaction_date>? AND account IN " + members,
                (snap["as_of"], name)).fetchone()["s"]
            paid = conn.execute("SELECT COALESCE(SUM(amount_paise),0) s FROM card_bills WHERE paid_on>? "
                                "AND account IN " + members, (snap["as_of"], name)).fetchone()["s"]
            owed = max(owed, snap["outstanding_paise"] + later - paid)
        out.append({"name": name, "outstanding": owed, "billed": due[name], "unbilled": owed - due[name],
                    "limit": snap["limit_paise"] if snap else None, "as_of": snap["as_of"] if snap else None})
    return out


def next_month(day):
    month = shift(day[:7], 1)
    last = calendar.monthrange(*map(int, month.split("-")))[1]
    return f"{month}-{min(int(day[8:]), last):02d}"


def goals(conn, today):
    """Savings goals. The money set aside stays in the bank; it is only earmarked."""
    out = rows(conn, "SELECT * FROM goals ORDER BY saved_paise>=target_paise, target_date IS NULL, target_date, id")
    for g in out:
        g["left"] = max(0, g["target_paise"] - g["saved_paise"])
        g["days"] = (date.fromisoformat(g["target_date"]) - today).days if g["target_date"] else None
        months = max(1, math.ceil(g["days"] / 30.44)) if g["days"] is not None and g["days"] >= 0 else None
        g["per_month"] = math.ceil(g["left"] / months / 100) * 100 if months and g["left"] else None
    return out


def card_list(conn, today=None):
    """Each card with its current bill, last paid bill and the bill still building up."""
    today = today or datetime.now(db.IST).date()
    groups = {c["name"]: c for c in cards(conn)}
    unpaid = bills(conn, today)
    out = []
    for a in rows(conn, "SELECT * FROM accounts WHERE kind='card' ORDER BY name"):
        latest = conn.execute("SELECT * FROM card_bills WHERE account=? ORDER BY due_date DESC LIMIT 1",
                              (a["code"],)).fetchone()
        paid = conn.execute("SELECT * FROM card_bills WHERE account=? AND paid_on IS NOT NULL "
                            "ORDER BY due_date DESC LIMIT 1", (a["code"],)).fetchone()
        closed = latest["statement_date"] if latest else None
        usual = None  # the bank's own due day, when a typed date differs from it
        if latest and latest["source"] == "you":
            stated = conn.execute("SELECT due_date FROM card_bills WHERE account=? AND source='email' "
                                  "ORDER BY due_date DESC LIMIT 1", (a["code"],)).fetchone()
            if stated:
                usual = f"{latest['due_date'][:7]}-{stated['due_date'][8:]}"
        spent = None
        if closed:
            # The statement email arrives a day after the cycle closes.
            since = (date.fromisoformat(closed) - timedelta(1)).isoformat()
            spent = conn.execute(
                "SELECT COALESCE(SUM(CASE direction WHEN 'out' THEN amount_paise ELSE -amount_paise END),0) s "
                "FROM transactions WHERE account=? AND payment_method='Card' AND transaction_date>=?",
                (a["code"], since)).fetchone()["s"]
        out.append({"code": a["code"], "name": a["name"], "group": a["card_group"],
                    "current": [b for b in unpaid if b["account"] == a["code"]],
                    "last_paid": dict(paid) if paid else None, "next_amount": spent,
                    "next_statement": next_month(closed) if closed else None,
                    "next_due": next_month(usual or latest["due_date"]) if latest else None})
    # The issuer's own figure includes charges that have no alert. Give the
    # difference to the card in the group with the most new spending.
    for name, group in groups.items():
        members = [c for c in out if c["group"] == name and c["next_amount"] is not None]
        if group["as_of"] and members:
            top = max(members, key=lambda c: c["next_amount"])
            top["next_amount"] = max(0, group["unbilled"] - sum(
                c["next_amount"] for c in members if c is not top))
    return out


def own_categories(conn, month):
    """Spending by category after Splitwise. Also what could not be matched."""
    start, end = month_bounds(month)
    amounts, counts = defaultdict(int), defaultdict(int)
    for r in conn.execute(f"SELECT COALESCE(category,'Uncategorised') c, SUM(amount_paise) s, COUNT(*) n "
                          f"FROM transactions WHERE {SPEND} AND transaction_date>=? AND transaction_date<? "
                          "GROUP BY 1", (start, end)):
        amounts[r["c"]], counts[r["c"]] = r["s"], r["n"]
    unmatched = 0
    for category, change in splitwise.adjustments(conn, month).items():
        if not category:
            unmatched += change
            continue
        amounts[category] += change
        if amounts[category] < 0:
            unmatched += amounts[category]
            amounts[category] = 0
    listed = [{"name": k, "amount": v, "count": counts[k]} for k, v in amounts.items() if v]
    return sorted(listed, key=lambda x: -x["amount"]), unmatched


def own_total(conn, month):
    listed, unmatched = own_categories(conn, month)
    return sum(c["amount"] for c in listed) + unmatched


def yearly_paid(conn, month):
    """LIC is paid once a year, so the monthly plan leaves it out."""
    return conn.execute("SELECT COALESCE(SUM(amount_paise),0) FROM transactions WHERE transaction_type='expense' "
                        "AND merchant LIKE 'LIC %' AND substr(transaction_date,1,7)=?", (month,)).fetchone()[0]


def budget_view(conn, month, today):
    start, end = month_bounds(month)
    days = (date.fromisoformat(end) - date.fromisoformat(start)).days
    current = month == today.isoformat()[:7]
    left_days = days - today.day + 1 if current else 0
    spent = {c["name"]: c["amount"] for c in own_categories(conn, month)[0]}
    items = []
    for b in rows(conn, "SELECT * FROM budgets ORDER BY amount_paise DESC"):
        used = spent.get(b["category"], 0)
        left = b["amount_paise"] - used
        items.append({"category": b["category"], "budget": b["amount_paise"], "spent": used, "left": left,
                      "per_day": left // left_days if current and left > 0 else None})
    first = conn.execute("SELECT MIN(substr(transaction_date,1,7)) m FROM transactions").fetchone()["m"]
    past = [m for m in (shift(month, -1), shift(month, -2), shift(month, -3)) if first and m >= first]
    usual = defaultdict(int)
    for m in past:
        for c in own_categories(conn, m)[0]:
            usual[c["name"]] += c["amount"]
    skip = {b["category"] for b in items} | {"To people", "Uncategorised", "Other"}
    hints = [{"category": k, "amount": round(v / len(past) / 50000) * 50000} for k, v in usual.items()
             if k not in skip]
    return {"items": items, "month_used": today.day / days if current else 1,
            "hints": sorted((h for h in hints if h["amount"]), key=lambda h: -h["amount"])[:6],
            "hint_months": len(past)}


def fund_key(name):
    name = re.sub(r"[^a-z0-9 ]+", " ", (name or "").lower())
    drop = {"fund", "direct", "growth", "plan", "option", "regular", "30"}
    return " ".join(w for w in name.split() if w not in drop)


def holdings(conn):
    out = []
    events = rows(conn, "SELECT * FROM investment_events WHERE event_type IN ('sip','sell')")
    for h in rows(conn, "SELECT * FROM holdings ORDER BY units*price DESC"):
        units, invested = h["units"], h["invested_paise"]
        for e in events:
            if e["transaction_date"] > h["units_as_of"] and fund_key(e["description"]) == fund_key(h["name"]):
                if e["event_type"] == "sip":
                    units += e["units"]
                    invested = invested + e["amount_paise"] if invested is not None else None
                else:
                    if invested is not None and units:
                        invested = round(invested * max(0, 1 - e["units"] / units))
                    units -= e["units"]
        units = max(0.0, round(units, 3))
        value = round(units * h["price"] * 100)
        out.append({**h, "units": units, "value": value, "invested_paise": invested,
                    "gain": value - invested if invested is not None else None})
    return out


def upstox(conn, held, today):
    """What the Upstox funds and shares are worth, how they moved, and the SIP."""
    held = [h for h in held if h["kind"] in ("Mutual fund", "Share") and h["units"] > 0]
    past = defaultdict(dict)
    for r in conn.execute("SELECT * FROM price_history ORDER BY day"):
        past[r["isin"]][r["day"]] = r["price"]
    lines = {h["id"]: sorted({**past[h["isin"]], h["price_as_of"]: h["price"]}.items()) for h in held}
    days = sorted({d for line in lines.values() for d, _ in line})

    def worth(h, day):
        """Today's units at that day's price. Before the first known price, the first one."""
        line = lines[h["id"]]
        price = next((p for d, p in reversed(line) if d <= day), line[0][1])
        return round(h["units"] * price * 100)

    total = sum(h["value"] for h in held)
    items = []
    before = days[-2] if len(days) > 1 else None
    month_ago = (date.fromisoformat(days[-1]) - timedelta(30)).isoformat() if days else None
    if month_ago and month_ago < days[0]:
        month_ago = None
    for h in held:
        items.append({"id": h["id"], "name": h["name"], "kind": h["kind"], "units": h["units"], "price": h["price"],
                      "price_as_of": h["price_as_of"], "value": h["value"], "invested": h["invested_paise"],
                      "gain": h["gain"], "share": h["value"] / total if total else 0,
                      "day": h["value"] - worth(h, before) if before else None,
                      "month": h["value"] - worth(h, month_ago) if month_ago else None,
                      "old_price": bool(days) and (date.fromisoformat(days[-1])
                                                   - date.fromisoformat(h["price_as_of"])).days > 7})
    known = [i for i in items if i["invested"] is not None]
    change = lambda k: sum(i[k] for i in items) if items and items[0][k] is not None else None
    due = conn.execute("SELECT * FROM investment_events WHERE event_type='sip_due' "
                       "ORDER BY transaction_date DESC LIMIT 1").fetchone()
    sip = None
    if due and (today - date.fromisoformat(due["transaction_date"][:10])).days <= 62:
        when = date.fromisoformat(due["transaction_date"][:10])
        while when < today:
            m = shift(when.isoformat()[:7], 1)
            when = date(int(m[:4]), int(m[5:]), min(when.day, 28))
        results = rows(conn, "SELECT transaction_date,event_type,amount_paise,units,nav FROM investment_events WHERE "
                             "event_type IN ('sip','sip_rejected') ORDER BY transaction_date DESC LIMIT 6")
        sip = {"name": due["description"], "amount": due["amount_paise"], "next": when.isoformat(), "results": results}
    return {"value": total, "items": items, "as_of": days[-1] if days else None, "before": before,
            "day": change("day"), "month": change("month"), "invested": sum(i["invested"] for i in known),
            "gain": sum(i["gain"] for i in known) if known else None, "with_cost": len(known),
            "trend": [{"day": d, "total": sum(worth(h, d) for h in held)} for d in days], "sip": sip}


def daily_spend(conn, methods, start, end):
    """Rupees out per day, including days with no spending. End is exclusive."""
    marks = ",".join("?" * len(methods))
    got = {r["d"]: r["s"] for r in conn.execute(
        f"SELECT substr(transaction_date,1,10) d, SUM(amount_paise) s FROM transactions "
        f"WHERE {SPEND} AND payment_method IN ({marks}) AND transaction_date>=? "
        f"AND transaction_date<? AND COALESCE(merchant,'') NOT LIKE 'LIC %' "  # yearly, so not a daily habit
        f"GROUP BY d", (*methods, start.isoformat(), end.isoformat()))}
    return [got.get((start + timedelta(i)).isoformat(), 0) for i in range((end - start).days)]


def typical(days, length):
    """Low, middle and high totals over every past stretch of `length` days."""
    if length <= 0:
        return 0, 0, 0
    if len(days) < length + 7:
        total = round(sum(days) / max(1, len(days)) * length)
        return total, total, total
    totals = [sum(days[i:i + length]) for i in range(len(days) - length + 1)]
    q = quantiles(totals, n=10, method="inclusive")
    return round(q[1]), round(q[4]), round(q[7])


def forecast(conn, today=None):
    today = today or datetime.now(db.IST).date()
    last = date(today.year, today.month, calendar.monthrange(today.year, today.month)[1])
    left = (last - today).days
    first = conn.execute("SELECT MIN(transaction_date) d FROM transactions").fetchone()["d"]
    begin = max(date.fromisoformat(first[:10]) if first else today, today - timedelta(90))
    bank_low, bank_mid, bank_high = typical(
        daily_spend(conn, ("UPI", "Bank", "Cash"), begin, today), left)
    card_low, card_mid, card_high = typical(
        daily_spend(conn, ("Card",), begin, today), left)
    cash = sum(b["balance"] or 0 for b in balances(conn))
    owed = sum(c["outstanding"] for c in cards(conn))
    # Bills are normally paid together in one go, so all of them count now.
    due_total = sum(b["amount_paise"] or 0 for b in bills(conn, today))
    planned = [p for p in rows(conn, "SELECT * FROM planned ORDER BY day")
               if today.day < min(p["day"], last.day)]
    plan_in = sum(p["amount_paise"] for p in planned if p["direction"] == "in")
    plan_out = sum(p["amount_paise"] for p in planned if p["direction"] == "out")
    base = cash + plan_in - plan_out
    return {
        "today": today.isoformat(), "month_end": last.isoformat(), "days_left": left,
        "history_days": (today - begin).days, "cash_now": cash, "card_owed_now": owed,
        "bills_due": due_total, "unbilled": owed - due_total,
        "planned_in": plan_in, "planned_out": plan_out, "planned": planned,
        "bank_spend": bank_mid, "card_spend": card_mid,
        "cash_end": base - bank_mid - due_total,
        "cash_end_low": base - bank_high - due_total, "cash_end_high": base - bank_low - due_total,
        "after_cards": base - bank_mid - owed - card_mid,
        "after_cards_low": base - bank_high - owed - card_high,
        "after_cards_high": base - bank_low - owed - card_low,
    }


def recurring(conn):
    """Payees paid in at least three months with a similar total each month."""
    seen = defaultdict(list)
    for r in rows(conn, "SELECT merchant,amount_paise,transaction_date FROM transactions "
                        "WHERE direction='out' AND transaction_type IN ('expense','investment') "
                        "ORDER BY transaction_date"):
        seen[db.merchant_key(r["merchant"])].append(r)
    out = []
    for items in seen.values():
        months = defaultdict(int)
        for i in items:
            months[i["transaction_date"][:7]] += i["amount_paise"]
        totals = sorted(months.values())
        middle = totals[len(totals) // 2]
        if (len(months) >= 3 and len(items) <= 2 * len(months)
                and totals[0] >= middle * 0.6 and totals[-1] <= middle * 1.6):
            out.append({"merchant": items[-1]["merchant"], "amount": middle,
                        "months": len(months), "last": items[-1]["transaction_date"][:10]})
    return sorted(out, key=lambda x: -x["amount"])


def overview(conn, month=None, today=None):
    today = today or datetime.now(db.IST).date()
    month = month or today.isoformat()[:7]
    start, end = month_bounds(month)
    span = (start, end)

    def total(where, args=span):
        return conn.execute("SELECT COALESCE(SUM(amount_paise),0) s FROM transactions WHERE "
                            f"transaction_date>=? AND transaction_date<? AND {where}", args).fetchone()["s"]

    group = lambda col, where=SPEND: rows(
        conn, f"SELECT COALESCE({col},'Uncategorised') name, SUM(amount_paise) amount, COUNT(*) count "
              f"FROM transactions WHERE transaction_date>=? AND transaction_date<? AND {where} "
              f"GROUP BY 1 ORDER BY 2 DESC", span)
    # Compare with the same number of days last month.
    previous = shift(month, -1)
    p_start, p_end = month_bounds(previous)
    if month == today.isoformat()[:7]:
        days = calendar.monthrange(*map(int, previous.split("-")))[1]
        p_end = f"{previous}-{min(today.day, days):02d}T23:59:59+05:30"
    first = conn.execute("SELECT MIN(substr(transaction_date,1,7)) m FROM transactions").fetchone()["m"]
    trend = []
    for i in range(-5, 1):
        m = shift(month, i)
        if first and m >= first:
            a = month_bounds(m)
            trend.append({"month": m, "partial": m == today.isoformat()[:7],
                          "Card": total(f"{SPEND} AND payment_method='Card'", a),
                          "UPI": total(f"{SPEND} AND payment_method='UPI'", a),
                          "Bank": total(f"{SPEND} AND payment_method IN ('Bank','Cash')", a),
                          "income": total("transaction_type='income'", a)})
    cumulative, running = [], 0
    n_days = (date.fromisoformat(end) - date.fromisoformat(start)).days
    if month == today.isoformat()[:7]:
        n_days = today.day
    for i, amount in enumerate(daily_spend(conn, db.METHODS, date.fromisoformat(start),
                                           date.fromisoformat(start) + timedelta(n_days))):
        running += amount
        cumulative.append({"day": i + 1, "amount": amount, "total": running})
    categories, unmatched = own_categories(conn, month)
    shared = splitwise.totals(conn, month)
    last_month = shift(today.isoformat()[:7], -1)
    bal, crd, hold = balances(conn), cards(conn), holdings(conn)
    cash = sum(b["balance"] or 0 for b in bal)
    owed = sum(c["outstanding"] for c in crd)
    billed = sum(c["billed"] for c in crd)
    invested = sum(h["value"] for h in hold)
    return {
        "month": month, "months": rows(conn, "SELECT DISTINCT substr(transaction_date,1,7) m "
                                             "FROM transactions ORDER BY m DESC"),
        "net_worth": cash + invested - owed, "cash": cash, "owed": owed, "billed": billed, "unbilled": owed - billed, "invested": invested,
        "balances": bal, "cards": crd, "bills": bills(conn, today),
        "card_payments": rows(conn, "SELECT t.id, t.merchant, t.account, t.amount_paise, t.transaction_date, "
                              "GROUP_CONCAT(a.name, ', ') cards FROM transactions t "
                              "LEFT JOIN card_bills b ON b.paid_by=t.id LEFT JOIN accounts a ON a.code=b.account "
                              "WHERE t.transaction_type='card_payment' AND t.direction='out' "
                              "GROUP BY t.id ORDER BY t.transaction_date DESC LIMIT 6"),
        "card_accounts": rows(conn, "SELECT code,name FROM accounts WHERE kind='card' ORDER BY name"), "holdings": hold,
        "spend": total(SPEND), "spend_previous": total(SPEND, (p_start, p_end)),
        "income": total("transaction_type='income'"),
        "sip": total("transaction_type='investment'"),
        "methods": group("payment_method"), "categories": categories,
        "by_account": group("account"),
        "merchants": group("merchant")[:8],
        "trend": trend, "daily": cumulative,
        "review_count": conn.execute("SELECT COUNT(*) n FROM transactions WHERE review_reason IS NOT NULL").fetchone()["n"],
        "budgets": budget_view(conn, month, today),
        "own_spend": total(SPEND) + shared["share"] - shared["paid"], "splitwise": shared,
        "splitwise_unmatched": unmatched,
        "splitwise_missing": last_month if first and last_month >= first
                             and not splitwise.totals(conn, last_month)["entries"] else None,
        "splitwise_months": [
            {**splitwise.totals(conn, t["month"]), "spend": t["Card"] + t["UPI"] + t["Bank"]}
            for t in reversed(trend)],
        "splitwise_items": rows(conn, "SELECT * FROM splitwise WHERE month=? ORDER BY date DESC, id DESC "
                                      "LIMIT 200", (month,)),
        "card_list": card_list(conn, today),
        "history": rows(conn, "SELECT day, cash_paise+invested_paise-owed_paise total "
                              "FROM net_worth_history ORDER BY day DESC LIMIT 180")[::-1],
        "goals": goals(conn, today),
        "plan": savings_plan.plan_for(conn, today.isoformat()[:7]),
        "plan_months": [savings_plan.progress(conn, m) for m in
                        (shift(today.isoformat()[:7], -i) for i in range(6)) if first and m >= first],
        "plan_spent": own_total(conn, today.isoformat()[:7]) - yearly_paid(conn, today.isoformat()[:7]),
        "yearly_paid": yearly_paid(conn, today.isoformat()[:7]),
        "planned": rows(conn, "SELECT * FROM planned ORDER BY day"),
        "recurring": recurring(conn),
        "upstox": upstox(conn, hold, today),
        "events": rows(conn, "SELECT * FROM investment_events ORDER BY transaction_date DESC LIMIT 12"),
        "forecast": forecast(conn, today),
        "sync": rows(conn, "SELECT * FROM pipeline_runs ORDER BY id DESC LIMIT 1"),
    }


def search(conn, f, limit=50, offset=0):
    where, args = ["1=1"], []
    if f.get("q"):
        where.append("(merchant LIKE ? OR notes LIKE ? OR reference LIKE ? OR category LIKE ? "
                     "OR printf('%.2f',amount_paise/100.0) LIKE ?)")
        args += [f"%{f['q'].strip()}%"] * 4 + [f"%{f['q'].replace(',', '').strip()}%"]
    for key, col in (("method", "payment_method"), ("account", "account"),
                     ("type", "transaction_type"), ("category", "category")):
        if f.get(key):
            where.append(f"COALESCE({col},'Uncategorised')=?")
            args.append(f[key])
    if f.get("from"):
        where.append("transaction_date>=?")
        args.append(f["from"])
    if f.get("to"):
        where.append("substr(transaction_date,1,10)<=?")
        args.append(f["to"])
    if f.get("review"):
        where.append("review_reason IS NOT NULL")
    clause = " AND ".join(where)
    order = {"amount": "amount_paise DESC", "oldest": "transaction_date"}.get(
        f.get("sort"), "transaction_date DESC")
    count = conn.execute(
        "SELECT COUNT(*) n, COALESCE(SUM(CASE direction WHEN 'out' THEN amount_paise END),0) o, "
        f"COALESCE(SUM(CASE direction WHEN 'in' THEN amount_paise END),0) i FROM transactions WHERE {clause}",
        args).fetchone()
    return {"total": count["n"], "out": count["o"], "in": count["i"],
            "items": rows(conn, f"SELECT * FROM transactions WHERE {clause} ORDER BY {order}, id DESC "
                                "LIMIT ? OFFSET ?", (*args, limit, offset))}
