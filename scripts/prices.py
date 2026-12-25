"""Daily closing prices for shares and funds, from public lists.

NSE and BSE publish every share, AMFI every fund. The whole list is downloaded
and matched here by ISIN, so nothing about what is held leaves this computer.
"""

import csv
import io
import urllib.error
import urllib.request
import zipfile
from datetime import date, datetime, timedelta

import db

NSE = "https://nsearchives.nseindia.com/content/cm/BhavCopy_NSE_CM_0_0_0_{:%Y%m%d}_F_0000.csv.zip"
BSE = "https://www.bseindia.com/download/BhavCopy/Equity/BhavCopy_BSE_CM_0_0_0_{:%Y%m%d}_F_0000.CSV"
AMFI = "https://portal.amfiindia.com/DownloadNAVHistoryReport_Po.aspx?frmdt={:%d-%b-%Y}&todt={:%d-%b-%Y}"
KEEP_DAYS = 90      # how far back the first download goes
BSE_DAYS = 10       # BSE fills in shares NSE does not list


def fetch(url):
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(request, timeout=60) as reply:
        return reply.read()


def share_file(text, wanted):
    return {r["ISIN"]: float(r["ClsPric"]) for r in csv.DictReader(io.StringIO(text))
            if r.get("ISIN") in wanted and r.get("ClsPric")}


def share_day(day, wanted, use_bse):
    """Closing prices by ISIN. Empty on holidays, or before the list is out."""
    found = {}
    try:
        with zipfile.ZipFile(io.BytesIO(fetch(NSE.format(day)))) as z:
            found = share_file(z.read(z.namelist()[0]).decode("utf-8", "replace"), wanted)
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
        return {}
    missing = wanted - set(found)
    if missing and use_bse:
        try:
            found.update(share_file(fetch(BSE.format(day)).decode("utf-8", "replace"), missing))
        except Exception as exc:  # only a fallback, so NSE prices still count
            print("BSE prices not read:", exc)
    return found


def fund_file(text, wanted):
    out = []
    for line in text.splitlines():
        parts = [p.strip() for p in line.split(";")]
        if len(parts) < 8:
            continue
        for isin in set(parts[4:6]) & wanted:
            try:
                out.append((isin, datetime.strptime(parts[-1], "%d-%b-%Y").date().isoformat(), float(parts[-2])))
            except ValueError:
                continue
    return out


def share_prices(start, end, wanted):
    out, day = [], start
    while day <= end:
        if day.weekday() < 5:
            found = share_day(day, wanted, (end - day).days <= BSE_DAYS)
            out += [(isin, day.isoformat(), price) for isin, price in found.items()]
        day += timedelta(1)
    return out


def fund_history(start, end, wanted):
    out = []
    while start <= end:
        stop = min(end, start + timedelta(14))
        out += fund_file(fetch(AMFI.format(start, stop)).decode("utf-8", "replace"), wanted)
        start = stop + timedelta(1)
    return out


def setting(conn, key):
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


def update(conn, today=None):
    """Bring prices up to date. One source failing leaves the other working."""
    today = today or datetime.now(db.IST).date()
    added = 0
    for source, prefix, read in (("funds", "INF", fund_history), ("shares", "INE", share_prices)):
        wanted = {r[0] for r in conn.execute("SELECT isin FROM holdings WHERE isin LIKE ?", (prefix + "%",))}
        if not wanted:
            continue
        held, through = ",".join(sorted(wanted)), setting(conn, f"prices_{source}_through")
        fresh = setting(conn, f"prices_{source}_isins") != held or not through
        # Lists can come out late, so the last few days are read again.
        start = today - timedelta(KEEP_DAYS) if fresh else date.fromisoformat(through) - timedelta(3)
        try:
            found = read(start, today, wanted)
        except Exception as exc:
            print(f"Prices for {source} not updated:", exc)
            continue
        conn.executemany("INSERT OR REPLACE INTO price_history VALUES (?,?,?)", found)
        for key, value in ((f"prices_{source}_isins", held), (f"prices_{source}_through", today.isoformat())):
            conn.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (key, value))
        added += len(found)
    conn.execute(
        "UPDATE holdings SET price=(SELECT price FROM price_history p WHERE p.isin=holdings.isin ORDER BY day DESC LIMIT 1),"
        "price_as_of=(SELECT MAX(day) FROM price_history p WHERE p.isin=holdings.isin) "
        "WHERE price_as_of<=(SELECT MAX(day) FROM price_history p WHERE p.isin=holdings.isin)")
    return added
