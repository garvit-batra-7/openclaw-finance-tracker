"""Daily sync: read alerts, store payments, balances and investment events."""

import argparse
import itertools
import re
import urllib.request
from datetime import datetime, timedelta

import db
import prices
from classify_transactions import classify
from collect_emails import COLLECTORS
from parse_transactions import parse_bill, parse_email, parse_investment, parse_snapshot

NAV_URL = "https://portal.amfiindia.com/spages/NAVAll.txt"
# Alerts that carry no payment, so they are not reported as unreadable.
QUIET = re.compile(
    r"OTP|statement|maintenance|charges|SMS alerts|missed call|autopay|auto pay|"
    r"important|occupation|IPO|contract note|retention|client master|order processed|"
    r"cancelled|payment received|account update|declined", re.I)


def store_payment(conn, item, owner, rules):
    """Insert one payment. Returns 'added', 'review' or 'known'."""
    date = db.normal_date(item["transaction_date"])
    known = conn.execute("SELECT * FROM transactions WHERE source_email_id=?",
                         (item["source_email_id"],)).fetchone()
    if not known and item["reference"]:
        # Both sides of a transfer share a reference, so match the account
        # and direction as well.
        known = conn.execute(
            "SELECT * FROM transactions WHERE reference=? AND account=? AND direction=?",
            (item["reference"], item["account"], item["direction"])).fetchone()
    if not known:
        known = conn.execute(
            "SELECT * FROM transactions WHERE substr(transaction_date,1,16)=? "
            "AND amount_paise=? AND account=? AND direction=? AND "
            "source_email_id IS NULL "
            "AND COALESCE(reference,'') IN ('',?)",
            (date[:16], item["amount_paise"], item["account"], item["direction"],
             item["reference"])).fetchone()
    kind, category, reason = classify(item, owner)
    rule = rules.get(db.merchant_key(item["merchant"]))
    if rule:
        kind, category, reason = rule["transaction_type"], rule["category"], None
    if known:
        conn.execute(
            "UPDATE transactions SET source_email_id=?, transaction_date=?, reference=?, "
            "category=COALESCE(category,?) WHERE id=?",
            (item["source_email_id"], date, item["reference"], category, known["id"]))
        return "known"
    conn.execute("""
        INSERT INTO transactions (transaction_date,description,merchant,amount_paise,
          transaction_type,direction,payment_method,category,account,source,
          source_email_id,reference,review_reason)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (date, item["description"], item["merchant"], item["amount_paise"], kind,
         item["direction"], item["payment_method"], category, item["account"],
         item["source"], item["source_email_id"], item["reference"], reason))
    return "review" if reason else "added"


def store_bill(conn, bill):
    """Add a bill, or complete the one already known for that card and cycle."""
    if "account" not in bill:
        row = conn.execute("SELECT code FROM accounts WHERE kind='card' AND code LIKE ? AND card_group LIKE ?",
                           ("%" + bill["ending"], bill["bank"] + "%")).fetchone()
        if not row:
            return None
        bill = {**bill, "account": row["code"]}
    source = bill.get("source", "email")
    known = conn.execute(
        "SELECT * FROM card_bills WHERE account=? AND ABS(julianday(due_date)-julianday(?))<=10",
        (bill["account"], bill["due_date"])).fetchone()
    if not known:
        conn.execute("INSERT INTO card_bills(account,due_date,amount_paise,statement_date,source) "
                     "VALUES (?,?,?,?,?)", (bill["account"], bill["due_date"], bill["amount_paise"],
                                            bill.get("statement_date"), source))
    elif source == "you":
        conn.execute("UPDATE card_bills SET due_date=?,amount_paise=?,source='you' WHERE id=?",
                     (bill["due_date"], bill["amount_paise"], known["id"]))
    else:  # an email never overwrites what the owner typed
        conn.execute("UPDATE card_bills SET statement_date=?,amount_paise=COALESCE(amount_paise,?) "
                     "WHERE id=?", (bill.get("statement_date"), bill["amount_paise"], known["id"]))
    return bill["account"]


def match_payments(conn):
    """Mark bills paid when a card payment covers one bill, or several together.

    Payment apps take a small discount, so up to 1% less than the bill counts.
    A small CRED payment starts as an expense and is corrected here on a match.
    """
    for pay in conn.execute(
            "SELECT * FROM transactions WHERE direction='out' AND payment_method<>'Card' AND "
            "(transaction_type='card_payment' OR (user_edited=0 AND transaction_type='expense' "
            "AND (upper(merchant)='CRED' OR upper(merchant) LIKE 'CRED CLUB%'))) "
            "AND id NOT IN (SELECT paid_by FROM card_bills WHERE paid_by IS NOT NULL) "
            "ORDER BY transaction_date").fetchall():
        day = pay["transaction_date"][:10]
        bills = conn.execute(
            "SELECT * FROM card_bills WHERE paid_on IS NULL AND amount_paise>0 AND "
            "COALESCE(statement_date,date(due_date,'-22 days'))<=? AND date(due_date,'+20 days')>=?",
            (day, day)).fetchall()
        options = [group for n in range(1, len(bills) + 1) for group in itertools.combinations(bills, n)]
        gap = lambda group: sum(b["amount_paise"] for b in group) - pay["amount_paise"]
        fits = [g for g in options if 0 <= gap(g) <= pay["amount_paise"] * 0.01]
        if fits:
            for b in min(fits, key=gap):
                conn.execute("UPDATE card_bills SET paid_on=?,paid_by=? WHERE id=?",
                             (pay["transaction_date"], pay["id"], b["id"]))
            conn.execute("UPDATE transactions SET transaction_type='card_payment',category='Card bill',"
                         "review_reason=NULL WHERE id=? AND transaction_type='expense'", (pay["id"],))


def add_accounts(conn, emails):
    """Add each account or card the first time an alert mentions it."""
    for mail in emails:
        for item in parse_email(mail):
            bank, is_card = item["source"].split(" ")[0], item["payment_method"] == "Card"
            conn.execute("INSERT OR IGNORE INTO accounts VALUES (?,?,?,?)", (
                item["account"], f"{bank} {'card' if is_card else 'account'} {item['account'].lstrip('X')}",
                "card" if is_card else "savings",
                # These match the group names that parse_snapshot() uses.
                ("Axis cards" if bank == "Axis" else f"{bank} card") if is_card else None))


def process(conn, emails):
    """Store every email once. Returns counts."""
    counts = {"checked": 0, "added": 0, "review": 0, "known": 0, "unreadable": []}
    row = conn.execute("SELECT value FROM settings WHERE key='owner'").fetchone()
    owner = row["value"] if row else ""
    rules = {r["merchant"]: r for r in conn.execute("SELECT * FROM merchant_rules")}
    done = {r[0] for r in conn.execute("SELECT email_id FROM processed_emails")}
    add_accounts(conn, emails)
    for mail in sorted(emails, key=lambda e: e["received_at"]):
        key = f'{mail["source"]}:{mail["email_id"]}'
        if key in done:
            continue
        counts["checked"] += 1
        payments, events, snapshot = parse_email(mail), parse_investment(mail), parse_snapshot(mail)
        for item in payments:
            counts[store_payment(conn, item, owner, rules)] += 1
        for e in events:
            conn.execute("INSERT OR IGNORE INTO investment_events VALUES (?,?,?,?,?,?,?,?,?)",
                         (key, e["transaction_date"], e["event_type"], e["description"],
                          e["amount_paise"], e["units"], e["nav"], e["status"], e["source"]))
        if snapshot and "balance_paise" in snapshot:
            conn.execute("INSERT OR IGNORE INTO balance_snapshots VALUES (?,?,?,'email')",
                         (snapshot["account"], snapshot["as_of"], snapshot["balance_paise"]))
        elif snapshot:
            conn.execute("INSERT OR IGNORE INTO card_snapshots VALUES (?,?,?,?)",
                         (snapshot["group"], snapshot["as_of"],
                          snapshot["outstanding_paise"], snapshot["limit_paise"]))
        bill = parse_bill(mail)
        if bill and not store_bill(conn, bill):
            counts["unreadable"].append(f'Unknown card: {mail["subject"]}')
        readable = payments or events or snapshot or bill or QUIET.search(mail["subject"])
        if not readable:
            # Left unprocessed on purpose: a later parser fix picks it up.
            counts["unreadable"].append(f'{mail["sender"]}: {mail["subject"]}')
            continue
        conn.execute("INSERT OR IGNORE INTO processed_emails "
                     "(email_id,email_subject,sender,received_at,status) VALUES (?,?,?,?,?)",
                     (key, mail["subject"], mail["sender"], mail["received_at"],
                      "processed" if payments or events or snapshot or bill else "skipped"))
    match_payments(conn)
    return counts


def fund_prices(wanted):
    """Name, price and date from AMFI's public list. No personal data is sent."""
    with urllib.request.urlopen(NAV_URL, timeout=30) as reply:
        lines = reply.read().decode("utf-8", "replace").splitlines()
    found = {}
    for line in lines:
        parts = [p.strip() for p in line.split(";")]
        if len(parts) < 6:
            continue
        for isin in set(parts[1:3]) & set(wanted):
            try:
                found[isin] = (parts[3], float(parts[-2]),
                               datetime.strptime(parts[-1], "%d-%b-%Y").date().isoformat())
            except ValueError:
                continue
    return found


def record_net_worth(conn):
    from analytics import balances, cards, holdings
    conn.execute("INSERT OR REPLACE INTO net_worth_history VALUES (?,?,?,?)", (
        db.now_iso()[:10], sum(b["balance"] or 0 for b in balances(conn)),
        sum(h["value"] for h in holdings(conn)), sum(c["outstanding"] for c in cards(conn))))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", help="Re-read from this date, YYYY-MM-DD")
    args = ap.parse_args()
    conn = db.create()
    mailboxes = db.config().get("mailboxes", [])
    unknown = set(mailboxes) - set(COLLECTORS)
    if not mailboxes or unknown:
        raise SystemExit("Set \"mailboxes\" in config.json to [\"imap\"] or [\"gmail\"].")
    db.apply_config(conn)
    run = conn.execute("INSERT INTO pipeline_runs(started_at,status) VALUES (?,'running')",
                       (db.now_iso(),)).lastrowid
    conn.commit()
    try:
        started = db.now_iso()
        if args.since:
            since = datetime.strptime(args.since, "%Y-%m-%d").replace(tzinfo=db.IST)
        else:
            synced = {r["source"]: r["last_sync_at"] for r in conn.execute("SELECT * FROM sync_state")}
            # A mailbox added later still gets its first 30 days.
            oldest = min(synced.get(box) or "" for box in mailboxes)
            since = (datetime.fromisoformat(oldest) if oldest
                     else datetime.now(db.IST) - timedelta(days=30)) - timedelta(days=2)
        done = {r[0] for r in conn.execute("SELECT email_id FROM processed_emails")}
        counts = process(conn, [m for box in mailboxes for m in COLLECTORS[box](since, done)])
        db.apply_config(conn)
        for source in mailboxes:
            conn.execute("INSERT OR REPLACE INTO sync_state VALUES (?,?)", (source, started))
        conn.execute("UPDATE pipeline_runs SET finished_at=?,status='success',emails_checked=?,"
                     "transactions_added=?,review_items_added=?,error_message=? WHERE id=?",
                     (db.now_iso(), counts["checked"], counts["added"] + counts["review"],
                      counts["review"],
                      "Could not read: " + "; ".join(counts["unreadable"][:5])
                      if counts["unreadable"] else None, run))
        conn.commit()
    except Exception as exc:
        conn.rollback()
        conn.execute("UPDATE pipeline_runs SET finished_at=?,status='failed',error_message=? "
                     "WHERE id=?", (db.now_iso(), str(exc)[:500], run))
        conn.commit()
        raise
    try:
        print("Prices read:", prices.update(conn))
        conn.commit()
    except Exception as exc:
        conn.rollback()
        print("Prices not updated:", exc)
    record_net_worth(conn)
    conn.commit()
    print(counts)


if __name__ == "__main__":
    main()
