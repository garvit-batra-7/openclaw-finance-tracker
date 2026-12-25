import json
import sqlite3

from mcp.server.fastmcp import FastMCP

from db import DB
mcp = FastMCP("personal-finance")

def query(sql, params=()):
    uri = f"file:{DB.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    try:
        return [dict(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()

def result(rows):
    return json.dumps(rows, ensure_ascii=False, default=str)

@mcp.tool()
def financial_summary(start_date: str = "", end_date: str = "") -> str:
    """Get total expenses, income, transfers, card payments and transaction counts."""
    conditions = []
    params = []
    if start_date:
        conditions.append("transaction_date >= ?")
        params.append(start_date)
    if end_date:
        conditions.append("substr(transaction_date,1,10) <= ?")
        params.append(end_date)
    where = (" WHERE " + " AND ".join(conditions)) if conditions else ""
    sql = f"""
        SELECT transaction_type,
               COUNT(*) AS transactions,
               ROUND(SUM(amount_paise)/100.0, 2) AS total_inr
        FROM transactions {where}
        GROUP BY transaction_type
        ORDER BY transaction_type
    """
    return result(query(sql, params))

@mcp.tool()
def spending_by_category(start_date: str = "", end_date: str = "") -> str:
    """Show expense totals grouped by category."""
    conditions = ["transaction_type = 'expense'"]
    params = []
    if start_date:
        conditions.append("transaction_date >= ?")
        params.append(start_date)
    if end_date:
        conditions.append("substr(transaction_date,1,10) <= ?")
        params.append(end_date)
    return result(query(f"""
        SELECT COALESCE(category, 'Uncategorised') AS category,
               COUNT(*) AS transactions,
               ROUND(SUM(amount_paise)/100.0, 2) AS total_inr
        FROM transactions
        WHERE {' AND '.join(conditions)}
        GROUP BY category
        ORDER BY SUM(amount_paise) DESC
    """, params))

@mcp.tool()
def spending_by_account(start_date: str = "", end_date: str = "") -> str:
    """Show expense totals grouped by account/card."""
    conditions = ["transaction_type = 'expense'"]
    params = []
    if start_date:
        conditions.append("transaction_date >= ?")
        params.append(start_date)
    if end_date:
        conditions.append("substr(transaction_date,1,10) <= ?")
        params.append(end_date)
    return result(query(f"""
        SELECT COALESCE(account, 'Unknown') AS account,
               COUNT(*) AS transactions,
               ROUND(SUM(amount_paise)/100.0, 2) AS total_inr
        FROM transactions
        WHERE {' AND '.join(conditions)}
        GROUP BY account
        ORDER BY SUM(amount_paise) DESC
    """, params))

@mcp.tool()
def search_transactions(
    search_term: str = "",
    transaction_type: str = "",
    start_date: str = "",
    end_date: str = "",
    limit: int = 50
) -> str:
    """Search transactions by merchant, description, type or date. Dates use YYYY-MM-DD."""
    conditions = ["1=1"]
    params = []
    if search_term:
        conditions.append("(merchant LIKE ? OR notes LIKE ? OR reference LIKE ?)")
        term = f"%{search_term}%"
        params.extend([term, term, term])
    if transaction_type:
        allowed = {"expense", "income", "refund", "transfer", "card_payment",
                   "investment", "investment_return"}
        if transaction_type not in allowed:
            return "Invalid transaction type."
        conditions.append("transaction_type = ?")
        params.append(transaction_type)
    if start_date:
        conditions.append("transaction_date >= ?")
        params.append(start_date)
    if end_date:
        conditions.append("substr(transaction_date,1,10) <= ?")
        params.append(end_date)
    limit = max(1, min(int(limit), 200))
    params.append(limit)
    return result(query(f"""
        SELECT transaction_date, merchant, notes, payment_method, account,
               transaction_type, category,
               ROUND(amount_paise/100.0, 2) AS amount_inr,
               reference
        FROM transactions
        WHERE {' AND '.join(conditions)}
        ORDER BY transaction_date DESC
        LIMIT ?
    """, params))

@mcp.tool()
def investment_activity(start_date: str = "", end_date: str = "") -> str:
    """Show investment contributions separately from ordinary expenses."""
    conditions = ["1=1"]
    params = []
    if start_date:
        conditions.append("transaction_date >= ?")
        params.append(start_date)
    if end_date:
        conditions.append("substr(transaction_date,1,10) <= ?")
        params.append(end_date)
    return result(query(f"""
        SELECT transaction_date, event_type, description, units, nav,
               ROUND(amount_paise/100.0, 2) AS amount_inr, status
        FROM investment_events
        WHERE {' AND '.join(conditions)}
        ORDER BY transaction_date DESC
    """, params))

@mcp.tool()
def spending_by_method(start_date: str = "", end_date: str = "") -> str:
    """Show expense totals split by Card, UPI and Bank."""
    return result(query("""
        SELECT payment_method, COUNT(*) AS transactions,
               ROUND(SUM(amount_paise)/100.0, 2) AS total_inr
        FROM transactions WHERE transaction_type='expense'
          AND transaction_date >= ? AND substr(transaction_date,1,10) <= ?
        GROUP BY payment_method ORDER BY SUM(amount_paise) DESC
    """, (start_date or "0", end_date or "9")))

@mcp.tool()
def save_splitwise_month(month: str, you_paid: float, your_share: float, category: str = "") -> str:
    """Save the user's Splitwise totals for one month and update their own spending.

    Only call this when the user has stated both amounts. month is like 2026-12,
    December or last month. you_paid is what the user paid for the group; your_share
    is their own share of all group expenses. Leave category empty for the whole month.
    Entering the same month again replaces the earlier entry.
    """
    import analytics
    import splitwise
    from daily_summary import money
    from db import connect
    conn = connect()
    try:
        chosen = splitwise.month_of(month)
        with conn:
            splitwise.save_month(conn, chosen, you_paid, your_share, category)
        o = analytics.overview(conn, chosen)
        return (f"Saved for {chosen}: you paid {money(o['splitwise']['paid'])} for the group and your share was "
                f"{money(o['splitwise']['share'])}. All payments that month were {money(o['spend'])}; "
                f"your own spending is {money(o['own_spend'])}.")
    except splitwise.SplitwiseError as exc:
        return f"Not saved: {exc}"
    finally:
        conn.close()

@mcp.tool()
def card_bills() -> str:
    """Unpaid credit card bills with amounts and due dates."""
    return result(query("""
        SELECT a.name AS card, b.due_date, ROUND(b.amount_paise/100.0, 2) AS amount_inr
        FROM card_bills b JOIN accounts a ON a.code=b.account
        WHERE b.paid_on IS NULL AND COALESCE(b.amount_paise,1)>0 ORDER BY b.due_date
    """))

@mcp.tool()
def daily_update() -> str:
    """Today's money update: spending, balances, net worth and month-end estimate."""
    from daily_summary import summary
    from db import connect
    conn = connect(readonly=True)
    try:
        return summary(conn)
    finally:
        conn.close()

if __name__ == "__main__":
    mcp.run()
