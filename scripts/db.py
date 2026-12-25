"""Database schema, settings and shared helpers."""

import json
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

BASE = Path(__file__).resolve().parent.parent
DB = BASE / "data" / "finance.db"
CONFIG = BASE / "config.json"
IST = ZoneInfo("Asia/Kolkata")
TYPES = ("expense", "income", "refund", "transfer", "card_payment",
         "investment", "investment_return")
METHODS = ("Card", "UPI", "Bank", "Cash")

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    transaction_date TEXT NOT NULL,
    description TEXT NOT NULL,
    merchant TEXT,
    amount_paise INTEGER NOT NULL CHECK (amount_paise >= 0),
    currency TEXT NOT NULL DEFAULT 'INR',
    transaction_type TEXT NOT NULL CHECK (transaction_type IN {TYPES}),
    direction TEXT NOT NULL CHECK (direction IN ('in','out')),
    payment_method TEXT NOT NULL CHECK (payment_method IN {METHODS}),
    category TEXT,
    account TEXT,
    source TEXT,
    source_email_id TEXT,
    transaction_index INTEGER NOT NULL DEFAULT 0,
    reference TEXT,
    notes TEXT NOT NULL DEFAULT '',
    review_reason TEXT,
    user_edited INTEGER NOT NULL DEFAULT 0,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(source_email_id, transaction_index)
);
CREATE INDEX IF NOT EXISTS idx_tx_date ON transactions(transaction_date);
CREATE INDEX IF NOT EXISTS idx_tx_reference ON transactions(reference);
CREATE TABLE IF NOT EXISTS accounts (
    code TEXT PRIMARY KEY, name TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('savings','card')), card_group TEXT);
CREATE TABLE IF NOT EXISTS balance_snapshots (
    account TEXT NOT NULL, as_of TEXT NOT NULL, balance_paise INTEGER NOT NULL,
    source TEXT NOT NULL, PRIMARY KEY (account, as_of));
CREATE TABLE IF NOT EXISTS card_snapshots (
    card_group TEXT NOT NULL, as_of TEXT NOT NULL,
    outstanding_paise INTEGER NOT NULL, limit_paise INTEGER NOT NULL,
    PRIMARY KEY (card_group, as_of));
CREATE TABLE IF NOT EXISTS card_bills (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account TEXT NOT NULL REFERENCES accounts(code), due_date TEXT NOT NULL,
    amount_paise INTEGER, statement_date TEXT, source TEXT NOT NULL,
    paid_on TEXT, paid_by INTEGER REFERENCES transactions(id),
    UNIQUE(account, due_date));
CREATE TABLE IF NOT EXISTS splitwise (
    id INTEGER PRIMARY KEY AUTOINCREMENT, month TEXT NOT NULL, date TEXT NOT NULL,
    description TEXT NOT NULL, category TEXT NOT NULL DEFAULT '',
    paid_paise INTEGER NOT NULL, share_paise INTEGER NOT NULL, source TEXT NOT NULL,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE INDEX IF NOT EXISTS idx_splitwise_month ON splitwise(month);
CREATE TABLE IF NOT EXISTS net_worth_history (
    day TEXT PRIMARY KEY, cash_paise INTEGER NOT NULL, invested_paise INTEGER NOT NULL,
    owed_paise INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS price_history (
    isin TEXT NOT NULL, day TEXT NOT NULL, price REAL NOT NULL, PRIMARY KEY (isin, day));
CREATE TABLE IF NOT EXISTS investment_events (
    source_email_id TEXT PRIMARY KEY, transaction_date TEXT NOT NULL,
    event_type TEXT NOT NULL, description TEXT NOT NULL,
    amount_paise INTEGER NOT NULL DEFAULT 0, units REAL, nav REAL,
    status TEXT, source TEXT);
CREATE TABLE IF NOT EXISTS holdings (
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, kind TEXT NOT NULL,
    isin TEXT, units REAL NOT NULL, units_as_of TEXT NOT NULL,
    price REAL NOT NULL, price_as_of TEXT NOT NULL, invested_paise INTEGER,
    estimated INTEGER NOT NULL DEFAULT 0, note TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS budgets (
    category TEXT PRIMARY KEY, amount_paise INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS savings_plan (
    month TEXT PRIMARY KEY, salary_paise INTEGER NOT NULL, fixed_json TEXT NOT NULL,
    save_pct REAL NOT NULL, fun_pct REAL NOT NULL);
CREATE TABLE IF NOT EXISTS goals (
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    target_paise INTEGER NOT NULL CHECK (target_paise > 0),
    saved_paise INTEGER NOT NULL DEFAULT 0 CHECK (saved_paise >= 0),
    target_date TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS planned (
    id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
    amount_paise INTEGER NOT NULL, day INTEGER NOT NULL CHECK (day BETWEEN 1 AND 31),
    direction TEXT NOT NULL CHECK (direction IN ('in','out')));
CREATE TABLE IF NOT EXISTS merchant_rules (
    merchant TEXT PRIMARY KEY, transaction_type TEXT NOT NULL, category TEXT);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS processed_emails (
    email_id TEXT PRIMARY KEY, email_subject TEXT, sender TEXT, received_at TEXT,
    processed_at TEXT DEFAULT CURRENT_TIMESTAMP, status TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sync_state (
    source TEXT PRIMARY KEY, last_sync_at TEXT);
CREATE TABLE IF NOT EXISTS pipeline_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TEXT, finished_at TEXT,
    status TEXT, emails_checked INTEGER DEFAULT 0,
    transactions_added INTEGER DEFAULT 0, review_items_added INTEGER DEFAULT 0,
    error_message TEXT);
"""


def connect(path=None, readonly=False):
    path = Path(path or DB)
    if not readonly:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if readonly:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    else:
        conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def create(path=None):
    conn = connect(path)
    Path(path or DB).chmod(0o600)
    conn.executescript(SCHEMA)
    return conn


def now_iso():
    return datetime.now(IST).replace(microsecond=0).isoformat()


def normal_date(value):
    """One format everywhere, so the same payment always compares equal."""
    parsed = datetime.fromisoformat(value.strip())
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=IST)
    return parsed.astimezone(IST).replace(microsecond=0).isoformat()


def merchant_key(name):
    return re.sub(r"[^A-Z0-9]+", " ", (name or "").upper()).strip()


def config():
    """The owner's settings from config.json. Empty when the file is not there yet."""
    return json.loads(CONFIG.read_text(encoding="utf-8")) if CONFIG.exists() else {}


def apply_config(conn):
    """Copy the owner's name and account names from config.json into the database."""
    settings = config()
    if settings.get("owner"):
        conn.execute("INSERT OR REPLACE INTO settings VALUES ('owner',?)", (settings["owner"],))
    for code, name in settings.get("account_names", {}).items():
        conn.execute("UPDATE accounts SET name=? WHERE code=?", (name, code))
