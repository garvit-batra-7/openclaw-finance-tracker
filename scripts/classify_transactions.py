"""Conservative rules. Anything uncertain is counted but marked for review."""

import re

MERCHANT_RULES = [
    (("SWIGGY INSTAMART", "SWIGGY GROC", "INSTAMART", "ZEPTO", "BLINKIT", "BBNOW",
      "BIGBASKET", "FRESH VEGETABLE", "FRESH TRADERS",
      "GENERAL STORE", "PROVISION STO"), "Groceries"),
    (("SWIGGY", "ZOMATO", "STARBUCKS", "THIRD WAVE", "CAFE", "COFFEE",
      "BURGER", "JUBILANT", "CHAI", "JUICE", "LASSI", "CAKE",
      "NATURALS", "CONFECTION", "CATERERS", "SWISH", "DISTRICT DINING"), "Food & Dining"),
    (("INDIAN OIL", "SHELL INDIA", "PETROL", "FUEL STATION"), "Fuel"),
    (("IRCTC", "INDIAN RAIL", "BMTC", "UBER", "RAPIDO", "NAMMA YATRI"), "Travel"),
    (("SUPERTAILS", "VETIC", "PETS "), "Pets"),
    (("FLIPKART", "EKART", "AMAZON", "MYNTRA"), "Shopping"),
    (("1MG", "APOLLO", "PHARM"), "Health"),
    (("AIRTEL", "EURONET"), "Recharge"),
    (("LIC BILLDESK",), "Insurance"),
]
REVIEW_MERCHANTS = {
    "GOOGLE INDIA DIGITA": "Google Pay bill or recharge: pick a category",
    "ICICI BANK LIMITED": "Bank charge or a payment?",
    "AMAZON PAY": "Wallet top-up or a purchase?",
}


def normalise(value):
    return re.sub(r"\s+", " ", str(value or "").upper()).strip()


def category_for(merchant):
    for names, category in MERCHANT_RULES:
        if any(name in merchant for name in names):
            return category
    return None


def is_own_name(name, owner):
    """Alerts cut names short, so 'ASHA R' also matches 'ASHA RAO'."""
    name, owner = normalise(name), normalise(owner)
    first = owner.split(" ")[0] if owner else ""
    return bool(first) and len(name) > len(first) and (
        owner.startswith(name) or name.startswith(owner))


def classify(item, owner=""):
    """Returns (transaction_type, category, review_reason or None)."""
    who = normalise(item["merchant"])
    mode, method = item.get("transaction_mode"), item.get("payment_method")

    if item.get("kind") == "refund":
        return "refund", "Refund", None
    if mode != "CARD" and is_own_name(who, owner):
        return "transfer", "Own transfer", None

    if item["direction"] == "in":
        if who == "BSE" or "CLEARING CORP" in who:
            return "investment_return", "Investments", None
        if mode == "P2A":
            return "income", "From people", "Money received: repayment, gift or income?"
        return "income", "Income", "Confirm what this credit was"

    if (mode == "ACH" and "CLEARING COR" in who) or re.search(r"UPSTOX|RKSV|\bPPF\b|PUBLIC PROVIDENT", who):
        return "investment", "Investments", None
    if method != "Card" and (who.startswith("CRED CLUB") or who == "CRED"):
        if item["amount_paise"] >= 50000:
            return "card_payment", "Card bill", None
        return "expense", "Other", "CRED payment too small to be a card bill"

    if "AMAZON PAY WALLET LOAD" in who:
        return "expense", "Shopping", None
    for name, reason in REVIEW_MERCHANTS.items():
        if name in who:
            return "expense", "Uncategorised", reason
    category = category_for(who + " ")
    if category:
        return "expense", category, None
    if mode == "P2A":
        return "expense", "To people", "Paid to a person: what was it for?"
    return "expense", "Uncategorised", (
        None if method == "Card" else "Unknown merchant: pick a category")
