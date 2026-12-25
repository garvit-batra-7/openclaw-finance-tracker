"""Short plain-text summary for Openclaw to send. Reads only."""

from datetime import datetime, timedelta

import analytics
import db


def money(p):
    sign, whole = "-" if p < 0 else "", str(abs(round(p / 100)))
    head, tail = whole[:-3], whole[-3:]
    while len(head) > 2:
        tail, head = head[-2:] + "," + tail, head[:-2]
    return f"{sign}₹{head + ',' if head else ''}{tail}"


def summary(conn, today=None):
    today = today or datetime.now(db.IST).date()
    o = analytics.overview(conn, today.isoformat()[:7], today)
    f = o["forecast"]
    day = (today - timedelta(1)).isoformat()
    y = analytics.search(conn, {"from": day, "to": day, "type": "expense"}, 200)
    split = {m["name"]: m["amount"] for m in o["methods"]}
    lines = [
        f"Money update, {today:%d %b %Y}",
        f"Yesterday: {money(y['out'])} spent in {y['total']} payments",
        f"This month: {money(o['spend'])} spent (card {money(split.get('Card', 0))}, "
        f"UPI {money(split.get('UPI', 0))})",
        f"Cash: {money(o['cash'])}. Card dues: {money(o['billed'])}. Investments: {money(o['invested'])}",
        f"Net worth: {money(o['net_worth'])}",
        f"Month-end estimate: {money(f['cash_end'])} in the bank after paying your card bills, or "
        f"{money(f['after_cards'])} after card spending not billed yet",
    ]
    u = o["upstox"]
    if u["items"]:
        moved = "" if u["day"] is None else f", {'down' if u['day'] < 0 else 'up'} {money(abs(u['day']))} on the last trading day"
        lines.insert(4, f"Upstox: {money(u['value'])}{moved}")
    for b in o["bills"]:
        if b["days"] <= 7:
            when = "overdue" if b["days"] < 0 else "due today" if not b["days"] else f"due in {b['days']} days"
            amount = money(b["amount_paise"]) if b["amount_paise"] is not None else "amount not in email"
            lines.append(f"Card bill {when}: {b['name']}, {amount}")
    lines += [f"Over budget: {b['category']} ({money(b['spent'])} of {money(b['budget'])})"
              for b in o["budgets"]["items"] if b["spent"] > b["budget"]]
    if o["plan"] and o["plan_months"]:
        p = o["plan_months"][0]
        rest = "target met" if p["met"] else f"{money(p['target'] - p['total'])} to go this month"
        lines.append(f"Savings plan: {money(p['total'])} of {money(p['target'])} invested, {rest}")
    for g in o["goals"]:
        if g["left"]:
            need = f", {money(g['per_month'])} a month to reach it by {g['target_date']}" if g["per_month"] else ""
            lines.append(f"Goal {g['name']}: {money(g['saved_paise'])} of {money(g['target_paise'])}{need}")
    if o["splitwise"]["entries"]:
        lines.append(f"Your own spending after Splitwise: {money(o['own_spend'])}")
    if today.day <= 7 and o["splitwise_missing"]:
        name = datetime.strptime(o["splitwise_missing"], "%Y-%m").strftime("%B")
        lines.append(f"Time to add {name}'s Splitwise. Tell me what you paid for the group and what your share was.")
    if o["review_count"]:
        lines.append(f"{o['review_count']} payments need a category")
    if o["sync"] and o["sync"][0]["status"] != "success":
        lines.append("The last email sync did not finish, so this may be out of date")
    return "\n".join(lines)


if __name__ == "__main__":
    print(summary(db.connect(readonly=True)))
