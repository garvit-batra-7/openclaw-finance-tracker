"""Read-only parsers for Axis, HDFC, ICICI and Upstox alert emails.

parse_email() returns payments. parse_investment() returns fund / share events.
parse_snapshot() returns balances or card limits stated in an email.
"""

import re
from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
AMT = r"([\d,]+(?:\.\d{1,2})?)"
MONTHS = {m: i for i, m in enumerate(
    "jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}

CARD, UPI, BANK = "Card", "UPI", "Bank"


def amount_paise(value):
    return int((Decimal(value.replace(",", "")) * 100).to_integral_value())


def clean(value):
    value = re.sub(r"&nbsp;|\ufffd", " ", value or "")
    return re.sub(r"\s+", " ", value).strip(" .,:;-/")


def iso(value, *formats):
    for fmt in formats:
        try:
            return datetime.strptime(value, fmt).replace(tzinfo=IST).isoformat()
        except ValueError:
            continue
    raise ValueError(f"Unrecognised date: {value}")


def received_at(record):
    value = record.get("received_at") or ""
    return datetime.fromisoformat(value).astimezone(IST) if value else None


def parse_email(record):
    sender = record.get("sender", "").lower()
    subject = record.get("subject", "")
    text = clean(record.get("body", ""))
    received = received_at(record)
    results = []

    def add(date, amount, account, merchant, method, mode, direction,
            label, reference="", kind=None):
        merchant = clean(merchant) or "Unknown"
        results.append({
            "transaction_date": date, "description": merchant,
            "merchant": merchant, "amount_paise": amount_paise(amount),
            "account": account, "reference": reference,
            "payment_method": method, "transaction_mode": mode,
            "direction": direction, "kind": kind, "source": label,
            "source_email_id": f'{record.get("source")}:{record["email_id"]}',
        })

    if "alerts@axis.bank.in" in sender:
        # Savings account: UPI, NEFT, IMPS
        m = re.search(
            rf"Amount (Debited|Credited):\s*INR\s*{AMT}.*?"
            r"Account Number:\s*(XX\d+).*?"
            r"Date & Time:\s*(\d{2}-\d{2}-\d{2}),?\s*(\d{2}:\d{2}:\d{2})\s*IST"
            r".*?Transaction Info:\s*(.*?)(?:\s+If this transaction|\s+Feel free|$)",
            text, re.I)
        if m:
            way, amount, account, day, time, info = m.groups()
            parts = clean(info).split("/")
            is_upi = parts[0].upper() == "UPI"
            mode = parts[1].upper() if is_upi and len(parts) > 1 else parts[0].upper()
            if is_upi:
                reference = parts[2] if len(parts) > 2 else ""
                who = parts[3] if len(parts) > 3 else info
            else:
                reference = parts[1] if len(parts) > 1 else ""
                who = " ".join(parts[2:]) or info
            add(iso(f"{day} {time}", "%d-%m-%y %H:%M:%S"), amount, account, who,
                UPI if is_upi else BANK, mode,
                "out" if way.lower() == "debited" else "in",
                f"Axis {'UPI' if is_upi else 'bank'}", reference)
            return results

        # Savings account: auto-debits and larger credits
        m = re.search(
            rf"A/c no\. (XX\d+) has been (debited|credited) with INR {AMT} on "
            r"(\d{2}-\d{2}-\d{4})(?: at)? (\d{2}:\d{2}:\d{2}) IST by (.*?)"
            r"\s*(?:\.\s|To check|$)", text, re.I)
        if m:
            account, way, amount, day, time, info = m.groups()
            parts = clean(info).split("/")
            reference = parts[1] if len(parts) > 2 else ""
            who = parts[-1] if len(parts) > 2 else clean(info)
            mode = "ACH" if info.upper().startswith("ACH") else parts[0].upper()[:12]
            add(iso(f"{day} {time}", "%d-%m-%Y %H:%M:%S"), amount, account, who,
                BANK, mode, "out" if way.lower() == "debited" else "in",
                "Axis bank", reference)
            return results

        # Credit card spend or reversal
        reversed_ = re.search(rf"INR {AMT} txn\. reversed", subject, re.I)
        spent = re.search(
            rf"INR\s*{AMT}\s*spent on credit card no\.\s*(XX\d+)", subject, re.I)
        if spent or reversed_:
            card = re.search(r"Credit Card No\.\s*(XX\d+)", text, re.I)
            who = re.search(
                r"Merchant Name\s*:?\s*(.*?)(?=\s+Axis Bank Credit Card No\.|"
                r"\s+Date\s*&\s*Time|\s+Available Limit|$)", text, re.I)
            when = re.search(
                r"Date\s*&\s*Time\s*:?\s*(\d{2}-\d{2}-\d{2,4}),?\s*(\d{2}:\d{2}:\d{2})",
                text, re.I)
            date = iso(" ".join(when.groups()), "%d-%m-%Y %H:%M:%S",
                       "%d-%m-%y %H:%M:%S") if when else received.isoformat()
            account = spent.group(2) if spent else (card.group(1) if card else "")
            add(date, (spent or reversed_).group(1), account,
                who.group(1) if who else "Unknown", CARD, "CARD",
                "out" if spent else "in", "Axis card",
                kind=None if spent else "refund")
        return results

    if "alerts@hdfcbank.bank.in" in sender:
        m = re.search(
            rf"Rs\.\s*{AMT} is debited from your account ending (\d+)"
            r"\s+towards (.*?)\s*\((.*?)\) on (\d{2}-\d{2}-\d{2})"
            r".*?reference no\.:\s*(\d+)", text, re.I)
        if m:
            amount, account, vpa, who, day, reference = m.groups()
            # The email gives no time; use the received time if it is that day.
            date = iso(day, "%d-%m-%y")
            if received and received.date().isoformat() == date[:10]:
                date = received.replace(microsecond=0).isoformat()
            merchant_vpa = re.search(
                r"payu|rzp|zomato|swiggy|zepto|zpt|cred|paytm|bill|utility|lity@|club@",
                vpa, re.I)
            add(date, amount, "XX" + account, who, UPI,
                "P2M" if merchant_vpa else "P2A", "out", "HDFC UPI", reference)
            return results
        m = re.search(
            rf"Rs\.\s*{AMT} has been debited from your HDFC Bank Credit Card ending (\d+)"
            r"\s+towards\s+(.*?)\s+on\s+(\d{2}\s+\w+,?\s+\d{4})\s+at\s+(\d{2}:\d{2}:\d{2})",
            text, re.I)
        if m:
            amount, account, who, day, time = m.groups()
            add(iso(f"{day.replace(',', '')} {time}", "%d %b %Y %H:%M:%S",
                    "%d %B %Y %H:%M:%S"),
                amount, "XX" + account, who, CARD, "CARD", "out", "HDFC card")
        return results

    if "credit_cards@icici.bank.in" in sender:
        # The year is present in some alerts and absent in others.
        m = re.search(
            rf"Credit Card (XX\d+) has been used for a transaction of INR\s*{AMT}"
            r"\s+on\s+([A-Za-z]{3})\w*\s+(\d{1,2}),?(?:\s+(\d{4}))?,?\s+at\s+"
            r"(\d{1,2}:\d{2}:\d{2})\s*(AM|PM)?\.?\s*Info:\s*(.*?)"
            r"(?:\.?\s+The Available Credit Limit|$)", text, re.I)
        if m:
            account, amount, mon, day, year, time, ampm, who = m.groups()
            year = int(year or received.year)
            hour, minute, second = map(int, time.split(":"))
            when = datetime(year, MONTHS[mon.lower()], int(day), hour,
                            minute, second, tzinfo=IST)
            if hour <= 12:
                # The alert uses a 12-hour clock without AM/PM, so take
                # whichever half of the day is closer to the received time.
                morning = when.replace(hour=hour % 12)
                evening = morning + timedelta(hours=12)
                if ampm:
                    when = evening if ampm.upper() == "PM" else morning
                elif received:
                    when = min(morning, evening, key=lambda t: abs(received - t))
            add(when.isoformat(), amount, account, who, CARD, "CARD", "out",
                "ICICI card")
            return results
        m = re.search(
            rf"received payment of INR {AMT} on your ICICI Bank Credit Card "
            r"account [\dX ]*?(\d{4}) on (\d{1,2}-\w{3}-\d{4})", text, re.I)
        if m:
            # Information only: the money left through a bank payment that has
            # its own alert, so this must not be counted a second time.
            return results
    return results


def parse_investment(record):
    sender = record.get("sender", "").lower()
    if "transactions.upstox.com" not in sender:
        return []
    text = clean(record.get("body", ""))
    subject = record.get("subject", "").lower()
    received = received_at(record)
    key = f'{record.get("source")}:{record["email_id"]}'

    def event(kind, name, amount=None, units=None, nav=None, date=None, status="done"):
        return [{
            "event_type": kind, "description": clean(name),
            "amount_paise": amount or 0, "units": units, "nav": nav,
            "transaction_date": date or received.replace(microsecond=0).isoformat(),
            "status": status, "source": "Upstox", "source_email_id": key}]

    if "units credited" in subject:
        m = re.search(rf"Units credited\s+NAV\s+(.*?)\s+{AMT}\s+([\d.]+)\s+([\d.]+)\s", text)
        if m:
            return event("sip", m[1], amount_paise(m[2]), float(m[3]), float(m[4]))
    if "sell order completed" in subject:
        m = re.search(r"Units sold\s+NAV\s+Order date\s+(.*?)\s+([\d.]+)\s+([\d.]+)"
                      r"\s+\d{2}-\d{2}-\d{4}", text)
        if m:
            units, nav = float(m[2]), float(m[3])
            return event("sell", m[1], round(units * nav * 100), units, nav)
    if "sip order is due" in subject:
        m = re.search(rf"Next SIP date\s+(.*?)\s+{AMT}\s+(\d{{1,2}})\s+(\d{{2}}/\d{{2}}/\d{{4}})", text)
        if m:
            return event("sip_due", m[1], amount_paise(m[2]),
                         date=iso(m[4], "%d/%m/%Y"), status="upcoming")
    if "sip order rejected" in subject:
        m = re.search(rf"SIP day\s*\??\s*(.*?)\s+{AMT}\s+\d{{1,2}} - every", text)
        if m:
            return event("sip_rejected", m[1], amount_paise(m[2]), status="failed")
    if "ipo allotted" in subject:
        m = re.search(r"Congratulations, (.*?) has been allotted to you! (\d+) shares", text)
        if m:
            return event("ipo_allotted", m[1], units=float(m[2]))
    if "funds withdrawn" in subject:
        m = re.search(rf"Rs\s*{AMT}", text)
        if m:
            return event("withdrawal", "Upstox wallet to bank", amount_paise(m[1]))
    return []


def parse_bill(record):
    """Card statement emails. The amount is None when the email leaves it out."""
    sender = record.get("sender", "").lower()
    subject = record.get("subject", "")
    received = received_at(record)
    if "statement" not in f"{sender} {subject}".lower() or not received:
        return None
    text = clean(record.get("body", "")).replace("&#8377;", "₹")
    if "cc.statements@axis.bank.in" in sender:
        card = re.search(r"ending XX(\d{2,4})", subject)
        m = re.search(r"Payment Due Date \(DD-MM-YYYY\)\s*([\d,.]+)\s*(Dr|Cr)?\s+[\d,.]+"
                      r"\s*(?:Dr|Cr)?\s+(\d{2}/\d{2}/\d{4})", text)
        if card and m:
            amount = 0 if m[2] == "Cr" else amount_paise(m[1])
            return {"ending": card[1], "bank": "Axis", "amount_paise": amount,
                    "due_date": iso(m[3], "%d/%m/%Y")[:10],
                    "statement_date": received.date().isoformat()}
    if "credit_cards@icici" in sender:
        m = re.search(r"Payment due by (\w+ \d{1,2}, \d{4}).*?Credit Card XX(\d{4})", text)
        total = re.search(rf"Total Amount Due:\s*₹\s*{AMT}", text)
        if m:
            return {"ending": m[2], "bank": "ICICI",
                    "amount_paise": amount_paise(total[1]) if total else None,
                    "due_date": iso(m[1], "%B %d, %Y")[:10],
                    "statement_date": received.date().isoformat()}
    return None


def parse_snapshot(record):
    """Card limits and HDFC balances stated in alerts. None if absent."""
    text = clean(record.get("body", ""))
    sender = record.get("sender", "").lower()
    received = received_at(record)
    if not received:
        return None
    when = received.replace(microsecond=0).isoformat()
    m = re.search(rf"Available Limit\*?:\s*INR\s*{AMT}\s*Total Credit Limit\*?:\s*INR\s*{AMT}", text)
    if m and "axis.bank.in" in sender:
        return {"group": "Axis cards", "as_of": when,
                "outstanding_paise": amount_paise(m[2]) - amount_paise(m[1]),
                "limit_paise": amount_paise(m[2])}
    m = re.search(rf"Available Credit Limit on your card is INR\s*{AMT} and Total Credit Limit is INR\s*{AMT}", text)
    if m and "icici" in sender:
        return {"group": "ICICI card", "as_of": when,
                "outstanding_paise": amount_paise(m[2]) - amount_paise(m[1]),
                "limit_paise": amount_paise(m[2])}
    m = re.search(rf"account ending (XX\d+) has dropped.*?Balance as of yesterday: Rs\. INR\s*{AMT}", text)
    if m and "hdfc" in sender:
        day = (received - timedelta(days=1)).date().isoformat()
        return {"account": m[1], "as_of": f"{day}T23:59:59+05:30",
                "balance_paise": amount_paise(m[2])}
    return None
