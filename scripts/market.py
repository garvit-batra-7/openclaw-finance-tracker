"""Live share prices and news for what is held.

Prices come from Yahoo Finance and headlines from Google News. They are asked
about each company or fund by name or code only: no units, amounts or identity.
Results are kept in memory for a short while so the sites are not asked often.
"""

import json
import re
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime

import db

YAHOO = "https://query1.finance.yahoo.com"
NEWS = "https://news.google.com/rss/search?hl=en-IN&gl=IN&ceid=IN:en&q="
NIFTY = "^NSEI"
DAYS = 14
# Pages that only show a price, and GST stories, where "ITC" means input tax credit.
SKIP = re.compile(r"share price (today|live|-)|stock price|live nse|price & chart|market cap\b.*:|- (regular|direct) growth|put contracts|call contracts|price target \d{4}|"
                  r"\bGST|input tax|tax credit", re.I)

_lock = threading.Lock()
_cache = {}
_symbols = {}


def fetch(url):
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(request, timeout=10) as reply:
        return reply.read(3_000_000)


def cached(key, make, seconds):
    """Keep a good answer for a while. If a refresh fails, use the last one."""
    with _lock:
        value, until = _cache.get(key, (None, 0))
        if time.time() < until:
            return value
        try:
            value = make()
            hold = seconds(value) if callable(seconds) else seconds
        except Exception as exc:
            print(key.split(" ")[0], "not refreshed:", exc)
            hold = 60
        _cache[key] = (value, time.time() + hold)
        return value


def attempt(work, *args):
    try:
        return work(*args)
    except Exception as exc:
        print("Market data not read:", type(exc).__name__)
        return None


def symbol(isin):
    """The exchange code for an ISIN. Ordinary funds have none."""
    if isin not in _symbols:
        found = json.loads(fetch(f"{YAHOO}/v1/finance/search?quotesCount=8&newsCount=0&q={urllib.parse.quote(isin)}"))
        codes = [q["symbol"] for q in found.get("quotes", []) if q.get("quoteType") in ("EQUITY", "ETF")
                 and q.get("symbol", "").endswith((".NS", ".BO"))]
        _symbols[isin] = min(codes, key=lambda c: c.endswith(".BO"), default=None)
    return _symbols[isin]


def quote(code):
    data = json.loads(fetch(f"{YAHOO}/v8/finance/chart/{urllib.parse.quote(code)}?range=1d&interval=5m"))
    m = data["chart"]["result"][0]["meta"]
    return {"code": code, "name": m.get("longName") or m.get("shortName") or code, "price": m["regularMarketPrice"],
            "previous": m.get("previousClose") or m["chartPreviousClose"],
            "time": datetime.fromtimestamp(m["regularMarketTime"], db.IST).isoformat(),
            "low": m.get("regularMarketDayLow"), "high": m.get("regularMarketDayHigh"),
            "year_low": m.get("fiftyTwoWeekLow"), "year_high": m.get("fiftyTwoWeekHigh")}


def traded(held):
    return [h for h in held if h["isin"] and h["units"] > 0 and (h["kind"] == "Share" or " ETF" in h["name"].upper())]


def read_quotes(held, now=None):
    now = now or datetime.now(db.IST)

    def one(h):
        code = symbol(h["isin"])
        return quote(code) if code else None
    with ThreadPoolExecutor(6) as pool:
        nifty = pool.submit(attempt, quote, NIFTY)
        found = dict(zip([str(h["id"]) for h in held], pool.map(lambda h: attempt(one, h), held)))
    nifty = nifty.result()
    if not nifty and not any(found.values()):
        raise OSError("no live prices")
    # The index trades all day, so a fresh index price means the market is open, holidays included.
    is_open = bool(nifty) and now - datetime.fromisoformat(nifty["time"]) < timedelta(minutes=15) \
        and now.weekday() < 5 and (9, 15) <= (now.hour, now.minute) <= (15, 30)
    return {"read_at": now.isoformat(), "open": is_open, "nifty": nifty, "quotes": {k: v for k, v in found.items() if v}}


def live(held):
    held = traded(held)
    key = "prices " + ",".join(sorted(h["isin"] for h in held))
    return cached(key, lambda: read_quotes(held), lambda v: 55 if v["open"] else 300) or {"quotes": {}, "open": False}


def topic(h, quotes):
    """What to look for in the news: the company, or the fund without 'Fund'."""
    q = quotes.get(str(h["id"]))
    if h["kind"] == "Share":
        name = q["name"] if q else re.sub(r"-EQ.*| -EQ.*", "", h["name"])
        return re.sub(r"\s+(limited|ltd)\b\.?.*$", "", name, flags=re.I).strip()
    if q:
        return q["code"].split(".")[0]
    return re.sub(r"\s+fund\b.*$", "", h["name"], flags=re.I).strip()


def news_items(xml, name, others=()):
    """Headlines that name this holding. `others` are longer names, such as Acme Foods for Acme."""
    word = lambda n: re.compile(r"(?<!\w)" + re.escape(n) + r"(?!\w)", re.I)
    out = []
    for item in ET.fromstring(xml).iter("item"):
        source, link = (item.findtext("source") or "").strip(), item.findtext("link") or ""
        title = (item.findtext("title") or "").strip().removesuffix(" - " + source)
        rest = title
        for o in others:
            rest = word(o).sub("", rest)
        if not link.startswith("https://") or SKIP.search(title) or not word(name).search(rest):
            continue
        try:
            when = parsedate_to_datetime(item.findtext("pubDate")).astimezone(db.IST).isoformat()
        except (TypeError, ValueError):
            continue
        out.append({"holding": name, "title": title[:240], "source": source[:60], "link": link, "time": when})
    return out


def read_news(held, quotes):
    names = {topic(h, quotes): h for h in held}

    def one(name):
        extra = " (share OR shares OR stock)" if names[name]["kind"] == "Share" else ""
        xml = fetch(NEWS + urllib.parse.quote(f'"{name}"{extra} when:{DAYS}d'))
        longer = [n for n in names if n != name and name.lower() in n.lower()]
        return sorted(news_items(xml, name, longer), key=lambda n: n["time"], reverse=True)
    with ThreadPoolExecutor(5) as pool:
        lists = list(pool.map(lambda n: attempt(one, n), names))
    if lists and all(x is None for x in lists):
        raise OSError("no news")
    seen, out = set(), []
    for items in lists:
        kept = 0
        for n in items or []:
            key = re.sub(r"\W+", "", n["title"].lower())[:60]
            if key not in seen and kept < 6:
                seen.add(key)
                out.append(n)
                kept += 1
    return {"names": list(names), "items": sorted(out, key=lambda n: n["time"], reverse=True),
            "read_at": db.now_iso()}


def news(held):
    held = [h for h in held if h["kind"] in ("Share", "Mutual fund") and h["units"] > 0]
    quotes = live(held)["quotes"]
    key = "news " + ",".join(sorted(h["name"] for h in held))
    return cached(key, lambda: read_news(held, quotes), 1800) or {"names": [], "items": []}
