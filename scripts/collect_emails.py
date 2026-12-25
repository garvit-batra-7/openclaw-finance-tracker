"""Read-only mail collector. Only fetches the senders listed below.

"imap" works with any mailbox that allows app passwords (iCloud, Gmail, Yahoo, ...).
"gmail" uses Google's own sign-in instead. Pick them in config.json.
"""

import base64
import email
import imaplib
import json
import re
import time
from email.header import decode_header
from email.utils import parsedate_to_datetime
from pathlib import Path
from zoneinfo import ZoneInfo

BASE = Path(__file__).resolve().parent.parent
IST = ZoneInfo("Asia/Kolkata")
GMAIL_TOKEN = BASE / "credentials/gmail_token.json"
IMAP_LOGIN = BASE / "credentials/imap.json"
SENDERS = (
    "alerts@axis.bank.in", "cc.statements@axis.bank.in", "alerts@hdfcbank.bank.in",
    "credit_cards@icici.bank.in", "donotreply@transactions.upstox.com",
)


def html_text(html):
    html = re.sub(r"(?is)<(style|script|title).*?</\1>|<!--.*?-->|<[^>]+>", " ", html)
    return html.replace("&nbsp;", " ").replace("&amp;", "&")


def clean_text(value):
    return re.sub(r"\s+", " ", value or "").strip()


def decode_header_text(value):
    return "".join(
        part.decode(enc or "utf-8", "replace") if isinstance(part, bytes) else part
        for part, enc in decode_header(value or ""))


def parse_date(value):
    try:
        return parsedate_to_datetime(value).astimezone(IST)
    except (TypeError, ValueError):
        return None


def message_body(message):
    found = {}
    for part in message.walk():
        kind = part.get_content_type()
        if kind in ("text/plain", "text/html") and kind not in found:
            raw = part.get_payload(decode=True) or b""
            found[kind] = raw.decode(part.get_content_charset() or "utf-8", "replace")
    plain = clean_text(found.get("text/plain"))
    return plain or clean_text(html_text(found.get("text/html", "")))


def message_record(source, email_id, message):
    received = parse_date(message.get("Date", ""))
    return {
        "source": source, "email_id": email_id,
        "subject": clean_text(decode_header_text(message.get("Subject"))),
        "sender": decode_header_text(message.get("From")),
        "received_at": received.isoformat() if received else "",
        "body": message_body(message),
    }


def collect_gmail(since, skip=()):
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    creds = Credentials.from_authorized_user_file(
        str(GMAIL_TOKEN), ["https://www.googleapis.com/auth/gmail.readonly"])
    api = build("gmail", "v1", credentials=creds).users().messages()
    ids, token = [], None
    query = f"after:{since:%Y/%m/%d} {{{' '.join('from:' + s for s in SENDERS)}}}"
    while True:
        page = api.list(userId="me", q=query, maxResults=100,
                        pageToken=token).execute(num_retries=5)
        ids += [m["id"] for m in page.get("messages", [])]
        token = page.get("nextPageToken")
        if not token:
            break
    records = []
    for email_id in ids:
        if f"gmail:{email_id}" in skip:
            continue
        raw = api.get(userId="me", id=email_id, format="raw").execute(num_retries=5)
        message = email.message_from_bytes(base64.urlsafe_b64decode(raw["raw"]))
        records.append(message_record("gmail", email_id, message))
        time.sleep(1.1)  # stays inside Gmail's per-minute quota
    return records


def collect_imap(since, skip=()):
    login = json.loads(IMAP_LOGIN.read_text())
    mail = imaplib.IMAP4_SSL(login["host"], int(login.get("port", 993)), timeout=60)
    records = []
    try:
        mail.login(login["email"], login["password"])
        folder = login.get("folder", "INBOX")
        if mail.select(f'"{folder}"', readonly=True)[0] != "OK":
            raise RuntimeError(f"Could not open the mail folder {folder}")
        uids = set()
        for sender in SENDERS:
            status, data = mail.uid("search", None, "FROM", f'"{sender}"',
                                    "SINCE", since.strftime("%d-%b-%Y"))
            if status != "OK":
                raise RuntimeError(f"Mail search failed for {sender}")
            uids.update((data[0] or b"").decode().split())
        todo = sorted((u for u in uids if f"imap:{u}" not in skip), key=int)
        for start in range(0, len(todo), 20):
            batch = todo[start:start + 20]
            status, data = mail.uid("fetch", ",".join(batch), "(UID BODY.PEEK[])")
            if status != "OK":
                raise RuntimeError("Mail fetch failed")
            for part in data:
                if isinstance(part, tuple):
                    uid = re.search(rb"UID (\d+)", part[0]).group(1).decode()
                    records.append(message_record(
                        "imap", uid, email.message_from_bytes(part[1])))
    finally:
        try:
            mail.logout()
        except Exception:
            pass
    return records


COLLECTORS = {"gmail": collect_gmail, "imap": collect_imap}
