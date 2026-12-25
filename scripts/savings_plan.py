"""Monthly savings plan. Salary and fixed costs in, a savings target out.

Saving        = saving % of salary, but never more than salary - fixed costs
Entertainment = entertainment % of salary, from what is left
Groceries etc = the rest

The usual 50/30/20 split is the default: 50% needs (fixed costs and groceries),
30% wants, 20% saving. The two percentages can be changed.
"""

import json

import db

# Payments that fund Upstox. Its own emails report the same money again.
UPSTOX = ("(merchant LIKE '%CLEARING COR%' OR merchant LIKE '%UPSTOX%' OR merchant LIKE '%RKSV%')")


def split(salary, fixed, save_pct, fun_pct):
    free = max(0, salary - fixed)
    save = min(round(salary * save_pct / 100), free)
    fun = min(round(salary * fun_pct / 100), free - save)
    return {"save": save, "fun": fun, "groceries": free - save - fun, "short": max(0, fixed - salary)}


def plan_for(conn, month):
    """The plan in force that month, so a pay rise does not rewrite earlier targets."""
    row = conn.execute("SELECT * FROM savings_plan ORDER BY month>?, "
                       "CASE WHEN month<=? THEN month END DESC, month LIMIT 1", (month, month)).fetchone()
    if not row:
        return None
    items = json.loads(row["fixed_json"])
    fixed = sum(i["amount"] for i in items)
    return {"salary": row["salary_paise"], "items": items, "fixed": fixed, "save_pct": row["save_pct"],
            "fun_pct": row["fun_pct"], "since": row["month"],
            **split(row["salary_paise"], fixed, row["save_pct"], row["fun_pct"])}


def save_plan(conn, salary, items, save_pct, fun_pct, month=None):
    conn.execute("INSERT OR REPLACE INTO savings_plan VALUES (?,?,?,?,?)",
                 (month or db.now_iso()[:7], salary, json.dumps(items), save_pct, fun_pct))


def invested(conn, month):
    """New money invested. Money from selling is reported apart, not taken off."""
    def total(sql):
        return conn.execute(sql + " AND substr(transaction_date,1,7)=?", (month,)).fetchone()[0] or 0
    paid = "SELECT SUM(amount_paise) FROM transactions WHERE transaction_type='investment' AND direction='out'"
    upstox = total(f"{paid} AND {UPSTOX}")
    bought = total("SELECT SUM(amount_paise) FROM investment_events WHERE event_type='sip' AND status='done'")
    sold = total("SELECT SUM(amount_paise) FROM investment_events WHERE event_type='sell'")
    return {"month": month, "upstox": max(upstox, bought), "other": total(f"{paid} AND NOT {UPSTOX}"),
            "sold": sold}


def progress(conn, month):
    plan, made = plan_for(conn, month), invested(conn, month)
    made["total"] = made["upstox"] + made["other"]
    made["target"] = plan["save"] if plan else None
    made["met"] = bool(plan) and made["total"] >= plan["save"] - 100  # a SIP lands a few paise short
    return made
