import os
import sys
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import analytics
import daily_summary
import dashboard
import db
import import_holdings
import market
import prices
import savings_plan
import splitwise
from classify_transactions import classify
from parse_transactions import parse_bill, parse_email, parse_investment, parse_snapshot
from run_pipeline import match_payments, process, store_bill

AXIS, ICICI, HDFC = "alerts@axis.bank.in", "credit_cards@icici.bank.in", "alerts@hdfcbank.bank.in"


def mail(sender, body, subject="x", got="2026-12-17T16:14:30+05:30", id="1", source="imap"):
    return dict(source=source, email_id=id, subject=subject, sender=sender, received_at=got, body=body)


def upi(way, account, amount, ref, who, id="1", when="03-11-26, 10:00:00"):
    return mail(AXIS, f"Amount {way}: INR {amount} Account Number: {account} Date & Time: {when} IST "
                f"Transaction Info: UPI/P2A/{ref}/{who} If this transaction", id=id)


def icici(time, got, id="1", when="Dec 17, 2026"):
    return mail(ICICI, f"Your ICICI Bank Credit Card XX3319 has been used for a transaction of INR 250.00 on {when} "
                f"at {time}. Info: AMAZON PAY WALLET LOAD. The Available Credit Limit on your card is INR 90,000.00 "
                "and Total Credit Limit is INR 1,00,000.00.", got=got, id=id)


class Parsing(unittest.TestCase):
    def test_icici_clock(self):
        for clock, got, want in (("04:11:20", "2026-12-17T16:14:30", "2026-12-17T16:11:20"),
                                 ("12:31:08", "2026-12-17T00:31:40", "2026-12-17T00:31:08"),
                                 ("12:44:12", "2026-12-17T12:44:30", "2026-12-17T12:44:12"),
                                 ("02:21:05", "2026-12-17T02:21:40", "2026-12-17T02:21:05")):
            item = parse_email(icici(clock, got + "+05:30"))[0]
            self.assertEqual(item["transaction_date"], want + "+05:30")
            self.assertEqual(item["payment_method"], "Card")

    def test_icici_without_year(self):
        self.assertEqual(parse_email(icici("04:11:20", "2026-12-17T16:14:30+05:30", when="Dec 17"))[0]
                         ["transaction_date"][:4], "2026")

    def test_methods(self):
        self.assertEqual(parse_email(upi("Debited", "XX1", "5.00", "9", "SHOP"))[0]["payment_method"], "UPI")
        ach = mail(AXIS, "A/c no. XX5551 has been debited with INR 2500.00 on 05-12-2026 08:10:00 IST by "
                   "ACH-DR-INDIAN CLEARING COR. To check")
        item = parse_email(ach)[0]
        self.assertEqual((item["payment_method"], classify(item)[0]), ("Bank", "investment"))
        card = mail(HDFC, "Rs. 1200.00 has been debited from your HDFC Bank Credit Card ending 4414 towards Myntra on "
                    "12 Oct, 2026 at 20:15:00 .")
        self.assertEqual(parse_email(card)[0]["payment_method"], "Card")

    def test_snapshots_and_sip(self):
        self.assertEqual(parse_snapshot(icici("04:11:20", "2026-12-17T16:14:30+05:30"))["outstanding_paise"], 1000000)
        sip = mail("donotreply@transactions.upstox.com", "Fund name SIP amount Units credited NAV Example Index "
                   "Direct Growth 1999.80 20.500 97.5512 NEXT STEPS", "Mutual Fund units credited successfully")
        self.assertEqual((parse_investment(sip)[0]["units"], parse_investment(sip)[0]["amount_paise"]), (20.5, 199980))


class FirstRun(unittest.TestCase):
    """A new owner starts with an empty database: accounts appear from the alerts."""

    def test_accounts_and_names(self):
        folder = Path(tempfile.mkdtemp())
        conn = db.create(folder / "data" / "t.db")
        old, db.CONFIG = db.CONFIG, folder / "config.json"
        try:
            db.CONFIG.write_text('{"owner":"Asha Rao","account_names":{"XX5551":"Salary account"}}')
            body = "Credit Card Statement Payment due by December 26, 2026 ICICI Bank Credit Card XX3319 "
            process(conn, [mail(ICICI, body, "Card Statement", got="2026-12-12T09:00:00+05:30", id="1"),
                           icici("04:11:20", "2026-12-17T16:14:30+05:30", id="2"),
                           upi("Debited", "XX5551", "5.00", "9", "SHOP", id="3")])
            db.apply_config(conn)
            got = {r["code"]: (r["name"], r["kind"], r["card_group"]) for r in conn.execute("SELECT * FROM accounts")}
            self.assertEqual(got, {"XX3319": ("ICICI card 3319", "card", "ICICI card"),
                                   "XX5551": ("Salary account", "savings", None)})
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM card_bills").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT value FROM settings").fetchone()[0], "Asha Rao")
        finally:
            db.CONFIG = old
            conn.close()


class Store(unittest.TestCase):
    def setUp(self):
        self.path = Path(tempfile.mkdtemp()) / "t.db"
        self.conn = db.create(self.path)
        self.conn.execute("INSERT INTO settings VALUES ('owner','ASHA RAO')")
        self.conn.execute("INSERT INTO accounts VALUES ('XX1','One','savings',NULL)")

    def tearDown(self):
        self.conn.close()

    def count(self):
        return self.conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]

    def test_repeat_reads_add_nothing(self):
        mails = [upi("Debited", "XX1", "50.00", "77", "SHOP", id="1")]
        process(self.conn, mails)
        self.conn.execute("DELETE FROM processed_emails")
        process(self.conn, mails)
        self.assertEqual(self.count(), 1)

    def test_own_transfer_keeps_both_sides(self):
        process(self.conn, [upi("Debited", "XX1", "8000.00", "63", "ASHA RAO", id="1"),
                            upi("Credited", "XX2", "8000.00", "63", "ASHA R/UTIB", id="2")])
        kinds = [r[0] for r in self.conn.execute("SELECT transaction_type FROM transactions")]
        self.assertEqual(kinds, ["transfer", "transfer"])

    def test_two_real_payments_in_one_minute(self):
        process(self.conn, [icici("04:11:20", "2026-12-17T16:12:00+05:30", id="1"),
                            icici("04:11:28", "2026-12-17T16:12:00+05:30", id="2")])
        self.assertEqual(self.count(), 2)

    def test_unreadable_payment_mail_is_retried(self):
        result = process(self.conn, [mail(AXIS, "new layout", "INR 5 was debited")])
        self.assertEqual(len(result["unreadable"]), 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM processed_emails").fetchone()[0], 0)

    def test_balance_moves_only_with_later_payments(self):
        self.conn.execute("INSERT INTO balance_snapshots VALUES ('XX1','2026-11-03T09:00:00+05:30',100000,'you')")
        process(self.conn, [upi("Debited", "XX1", "50.00", "1", "SHOP", id="1"),
                            upi("Debited", "XX1", "70.00", "2", "SHOP", id="2", when="02-11-26, 10:00:00")])
        self.assertEqual(analytics.balances(self.conn)[0]["balance"], 95000)

    def test_forecast(self):
        self.conn.execute("INSERT INTO balance_snapshots VALUES ('XX1','2026-12-24T09:00:00+05:30',1000000,'you')")
        for d in range(1, 31):
            process(self.conn, [upi("Debited", "XX1", "100.00", str(900 + d), "SHOP", id=str(d),
                                    when=f"{d:02d}-11-26, 10:00:00")])
        self.conn.execute("INSERT INTO planned(name,amount_paise,day,direction) VALUES ('Pay',500000,30,'in'),"
                          "('Old',900000,5,'out')")
        f = analytics.forecast(self.conn, date(2026, 12, 1))
        self.assertEqual((f["days_left"], f["planned_in"], f["planned_out"]), (30, 500000, 900000))
        f = analytics.forecast(self.conn, date(2026, 12, 24))
        self.assertEqual((f["days_left"], f["planned_in"], f["planned_out"]), (7, 500000, 0))
        self.assertTrue(f["cash_end_low"] <= f["cash_end"] <= f["cash_end_high"])

    def test_edit_applies_to_merchant_and_future(self):
        process(self.conn, [upi("Debited", "XX1", "5.00", "1", "RAVI", id="1"),
                            upi("Debited", "XX1", "6.00", "2", "RAVI", id="2")])
        result = dashboard.edit_transaction(self.conn, {"id": 1, "category": "Rent", "notes": "n", "apply_all": True})
        self.assertEqual(result["changed"], 2)
        process(self.conn, [upi("Debited", "XX1", "7.00", "3", "RAVI", id="3")])
        self.assertEqual({r[0] for r in self.conn.execute("SELECT category FROM transactions")}, {"Rent"})
        self.assertEqual(analytics.search(self.conn, {"q": "' OR 1=1"})["total"], 0)

    def cards(self):
        self.conn.executemany("INSERT INTO accounts VALUES (?,?,'card',?)",
                              [("XX1100", "Axis One 1100", "Axis cards"), ("XX2288", "Axis Two 2288", "Axis cards"),
                               ("XX3319", "ICICI Three 3319", "ICICI card")])

    def statement(self, amount, due, id, got="2026-12-21T09:00:00+05:30"):
        return mail("cc.statements@axis.bank.in", "Total Amount Due INR Minimum Amount Due (INR) Payment Due Date "
                    f"(DD-MM-YYYY) {amount} Dr 1000 Dr {due} How", "Your Axis Bank One Credit Card ending XX00 - "
                    "December 2026", got=got, id=id, source="gmail")

    def test_statement_emails(self):
        bill = parse_bill(self.statement("40000.5", "09/01/2027", "1"))
        self.assertEqual((bill["ending"], bill["amount_paise"], bill["due_date"]), ("00", 4000050, "2027-01-09"))
        body = "Credit Card Statement Payment due by December 26, 2026 ICICI Bank Credit Card XX3319 "
        bill = parse_bill(mail(ICICI, body + "Pay now", "Amazon Pay ICICI Bank Credit Card Statement"))
        self.assertEqual((bill["amount_paise"], bill["due_date"]), (None, "2026-12-26"))
        bill = parse_bill(mail(ICICI, body + "Total Amount Due: &#8377;4,000.25", "Card Statement"))
        self.assertEqual(bill["amount_paise"], 400025)

    def test_owner_bill_beats_email(self):
        self.cards()
        store_bill(self.conn, {"account": "XX1100", "due_date": "2027-01-09", "amount_paise": 500, "source": "you"})
        process(self.conn, [self.statement("40000.5", "10/01/2027", "1")])
        got = self.conn.execute("SELECT amount_paise,due_date,statement_date FROM card_bills").fetchall()
        self.assertEqual(self.conn.execute("SELECT status FROM processed_emails").fetchone()[0], "processed")
        self.assertEqual([tuple(r) for r in got], [(500, "2027-01-09", "2026-12-21")])

    def test_one_payment_covers_two_bills(self):
        self.cards()
        for account, due, amount in (("XX1100", "2026-12-10", 1200000), ("XX3319", "2026-12-03", 300000),
                                     ("XX2288", "2026-12-26", 180000)):
            store_bill(self.conn, {"account": account, "due_date": due, "amount_paise": amount, "source": "you"})
        self.conn.execute("INSERT INTO transactions(transaction_date,description,merchant,amount_paise,transaction_type,"
                          "direction,payment_method) VALUES ('2026-11-29T18:00:00+05:30','c','CRED',1499000,"
                          "'card_payment','out','UPI')")
        match_payments(self.conn)
        self.assertEqual([b["account"] for b in analytics.bills(self.conn)], ["XX2288"])

    def cred(self, amount, id, day="24-12-26"):
        return mail(AXIS, f"Amount Debited: INR {amount} Account Number: XX1 Date & Time: {day}, 18:00:00 IST "
                    f"Transaction Info: UPI/P2M/77{id}/CRED Club If this transaction", id=id)

    def test_cred_pays_all_four_bills_together(self):
        self.cards()
        self.conn.execute("INSERT INTO accounts VALUES ('XX4414','HDFC card 4414','card','HDFC card')")
        for account, due, amount in (("XX3319", "2026-12-27", 210000), ("XX2288", "2026-12-26", 180000),
                                     ("XX4414", "2027-01-05", 32000), ("XX1100", "2027-01-09", 900050)):
            store_bill(self.conn, {"account": account, "due_date": due, "amount_paise": amount, "source": "you"})
        process(self.conn, [self.cred("13205.00", "1")])
        self.assertEqual(analytics.bills(self.conn), [])
        self.assertEqual(self.conn.execute("SELECT COALESCE(SUM(amount_paise),0) FROM transactions "
                                           "WHERE transaction_type='expense'").fetchone()[0], 0)

    def test_small_cred_payment(self):
        self.cards()
        store_bill(self.conn, {"account": "XX2288", "due_date": "2027-01-05", "amount_paise": 32000, "source": "you"})
        process(self.conn, [self.cred("75.00", "1"), self.cred("320.00", "2")])
        kinds = [tuple(r) for r in self.conn.execute("SELECT amount_paise,transaction_type FROM transactions ORDER BY 1")]
        self.assertEqual(kinds, [(7500, "expense"), (32000, "card_payment")])

    EXPORT = """Note: all currencies

Date,Description,Category,Cost,Currency,Asha Rao,Ben,Chitra

2026-12-02,Zepto,Groceries,900.00,INR,600.00,-300.00,-300.00
2026-12-05,Dinner,Dining out,"1,200.00",INR,-400.00,800.00,-400.00
2026-12-06,Ben paid Asha R.,Payment,300.00,INR,-300.00,300.00,0.00
2026-12-07,Others,Groceries,500.00,INR,0.00,250.00,-250.00

2026-12-24,Total balance, , ,INR,-100.00,1050.00,-950.00
"""

    def test_splitwise_file(self):
        process(self.conn, [upi("Debited", "XX1", "900.00", "1", "ZEPTO", when="02-12-26, 10:00:00")])
        for _ in range(2):  # loading the same file twice must not double anything
            result = splitwise.import_export(self.conn, self.EXPORT)
        self.assertEqual(result["skipped"], {"settlements": 1, "not involving you": 1})
        o = analytics.overview(self.conn, "2026-12")
        self.assertEqual((o["splitwise"]["paid"], o["splitwise"]["share"], o["own_spend"]), (90000, 70000, 70000))
        self.assertEqual({c["name"]: c["amount"] for c in o["categories"]},
                         {"Groceries": 30000, "Food & Dining": 40000})
        with self.assertRaises(splitwise.SplitwiseError):
            splitwise.save_month(self.conn, "2026-12", 1, 1)

    def test_splitwise_typed(self):
        process(self.conn, [upi("Debited", "XX1", "900.00", "1", "ZEPTO", when="02-12-26, 10:00:00")])
        splitwise.save_month(self.conn, "2026-12", "900", "300", "Groceries")
        splitwise.save_month(self.conn, "2026-12", "900", "250", "Groceries")
        self.assertEqual(analytics.overview(self.conn, "2026-12")["own_spend"], 25000)
        splitwise.save_month(self.conn, "2026-12", "900", "400")  # a total replaces the categories
        o = analytics.overview(self.conn, "2026-12")
        self.assertEqual((o["own_spend"], o["splitwise_unmatched"]), (40000, -50000))
        self.assertEqual(sum(c["amount"] for c in o["categories"]) + o["splitwise_unmatched"], o["own_spend"])

    def test_splitwise_reminder_in_first_week_only(self):
        process(self.conn, [upi("Debited", "XX1", "900.00", "1", "ZEPTO", when="02-12-26, 10:00:00")])
        ask = "Time to add December's Splitwise"
        self.assertIn(ask, daily_summary.summary(self.conn, date(2027, 1, 2)))
        self.assertNotIn(ask, daily_summary.summary(self.conn, date(2027, 1, 9)))
        splitwise.save_month(self.conn, "2026-12", 900, 300)
        self.assertNotIn(ask, daily_summary.summary(self.conn, date(2027, 1, 2)))

    def test_savings_plan(self):
        self.assertEqual(savings_plan.split(10000000, 4000000, 20, 30),
                         {"save": 2000000, "fun": 3000000, "groceries": 1000000, "short": 0})
        self.assertEqual(savings_plan.split(10000000, 8500000, 20, 30)["save"], 1500000)
        self.assertEqual(savings_plan.split(100, 300, 20, 30), {"save": 0, "fun": 0, "groceries": 0, "short": 200})
        self.assertIsNone(savings_plan.plan_for(self.conn, "2026-12"))
        rent = [{"name": "Rent", "amount": 4000000}]
        savings_plan.save_plan(self.conn, 10000000, rent, 20, 30, "2026-12")
        savings_plan.save_plan(self.conn, 12000000, rent, 20, 30, "2027-02")
        self.assertEqual([savings_plan.plan_for(self.conn, m)["save"] for m in
                          ("2026-10", "2026-12", "2027-01", "2027-02", "2027-05")],
                         [2000000, 2000000, 2000000, 2400000, 2400000])

    def test_price_files(self):
        shares = "ISIN,ClsPric\nINE1,10.5\nINE2,3\n"
        self.assertEqual(prices.share_file(shares, {"INE1"}), {"INE1": 10.5})
        funds = "Code;Name;Plan;Option;ISIN;ISIN2;NAV;Date\n\n1;F;Direct;Growth;INF1;;12.5;24-Dec-2026\n1;F;D;G;INF1;;N.A.;25-Dec-2026\n"
        self.assertEqual(prices.fund_file(funds, {"INF1"}), [("INF1", "2026-12-24", 12.5)])

    def test_upstox_moves(self):
        for name, kind, isin, units, price, paid in (("A", "Share", "INE1", 10, 90, 80000), ("B", "Mutual fund", "INF1", 5, 40, None),
                                                     ("PPF", "PPF", None, 1, 5000, None)):
            self.conn.execute("INSERT INTO holdings(name,kind,isin,units,units_as_of,price,price_as_of,invested_paise) "
                              "VALUES (?,?,?,?,'2026-12-01T00:00:00+05:30',?,'2026-12-01',?)", (name, kind, isin, units, price, paid))
        got = {"fund_history": [("INF1", "2026-11-20", 38), ("INF1", "2026-12-23", 40), ("INF1", "2026-12-24", 42)],
               "share_prices": [("INE1", "2026-12-23", 100), ("INE1", "2026-12-24", 95)]}
        old = {k: getattr(prices, k) for k in got}
        try:
            for k, v in got.items():
                setattr(prices, k, lambda *a, v=v: v)
            prices.update(self.conn, date(2026, 12, 25))
            prices.share_prices = lambda *a: 1 / 0  # one source down leaves the other prices alone
            prices.update(self.conn, date(2026, 12, 25))
        finally:
            for k, v in old.items():
                setattr(prices, k, v)
        u = analytics.overview(self.conn, "2026-12", date(2026, 12, 25))["upstox"]
        self.assertEqual((u["value"], u["day"], u["as_of"]), (116000, -4000, "2026-12-24"))
        self.assertEqual((u["gain"], u["with_cost"], len(u["items"])), (15000, 1, 2))
        self.assertIsNotNone(u["month"])
        b = next(i for i in u["items"] if i["name"] == "B")
        dashboard.set_holding(self.conn, {"id": b["id"], "name": "B", "kind": "Mutual fund", "isin": "INF000B01012",
                                          "units": 5, "price": 42, "invested": 150})
        row = self.conn.execute("SELECT * FROM holdings WHERE id=?", (b["id"],)).fetchone()
        self.assertEqual((row["price_as_of"], row["invested_paise"]), ("2026-12-24", 15000))

    def test_news_names_the_holding(self):
        item = "<item><title>{} - Paper</title><link>{}</link><pubDate>Thu, 24 Dec 2026 08:00:00 GMT</pubDate><source>Paper</source></item>"
        xml = "<rss><channel>" + "".join(item.format(t, u) for t, u in (
            ("Acme shares fall", "https://n/1"), ("Acme Foods opens in Goa", "https://n/2"), ("Acme reversal under GST", "https://n/3"),
            ("Pitch report", "https://n/4"), ("Acme bad link", "javascript:x"), ("Acme and Acme Foods rise", "https://n/5"))) + "</channel></rss>"
        got = market.news_items(xml, "Acme", ["Acme Foods"])
        self.assertEqual([n["title"] for n in got], ["Acme shares fall", "Acme and Acme Foods rise"])

    def test_live_prices_survive_a_failure(self):
        nifty = {"time": "2026-12-28T11:00:00+05:30"}
        old = market.quote, market.symbol
        held = [{"id": 1, "isin": "INE1", "kind": "Share", "name": "A", "units": 1}]
        now = lambda *a: datetime.fromisoformat("2026-12-28T%02d:%02d:00+05:30" % a)
        try:
            market.symbol = lambda isin: "A.NS"
            market.quote = lambda code: nifty if code == market.NIFTY else 1 / 0
            got = market.read_quotes(held, now(11, 5))
            self.assertEqual((got["open"], got["quotes"]), (True, {}))
            self.assertFalse(market.read_quotes(held, now(16, 0))["open"])
            self.assertFalse(market.read_quotes(held, now(12, 0))["open"])  # a stale index means a holiday
        finally:
            market.quote, market.symbol = old
        self.assertEqual(market.cached("t", lambda: 5, 0), 5)
        self.assertEqual(market.cached("t", lambda: 1 / 0, 0), 5)

    def test_yearly_lic_stays_out_of_the_month(self):
        for i, who, amount in ((1, "LIC BILLDESK", 1800000), (2, "SHOP", 50000)):
            self.conn.execute(
                "INSERT INTO transactions(transaction_date,merchant,description,amount_paise,direction,"
                "transaction_type,payment_method,account,source,source_email_id) VALUES "
                "('2026-12-09T10:00:00+05:30',?,'x',?,'out','expense','UPI','XX1','t',?)", (who, amount, f"y{i}"))
        o = analytics.overview(self.conn, "2026-12", date(2026, 12, 20))
        self.assertEqual((o["plan_spent"], o["yearly_paid"], o["own_spend"]), (50000, 1800000, 1850000))
        self.assertEqual(sum(analytics.daily_spend(self.conn, ("UPI",), date(2026, 12, 1), date(2026, 12, 20))), 50000)

    def test_investments_count_once(self):
        savings_plan.save_plan(self.conn, 1000000, [], 40, 30, "2026-12")
        add = lambda i, who, amount, kind="investment": self.conn.execute(
            "INSERT INTO transactions(transaction_date,merchant,description,amount_paise,direction,transaction_type,"
            "payment_method,account,source,source_email_id) VALUES (?,?,'x',?,'out',?,'Bank','XX1','t',?)",
            (f"2026-12-0{i}T10:00:00+05:30", who, amount, kind, f"t{i}"))
        add(1, "ACH-DR-INDIAN CLEARING COR", 250000)
        self.conn.execute("INSERT INTO investment_events VALUES ('e1','2026-12-03T10:00:00+05:30','sip','Fund',"
                          "249980,1,1,'done','Upstox')")
        self.assertEqual(savings_plan.progress(self.conn, "2026-12")["total"], 250000)
        self.assertFalse(savings_plan.progress(self.conn, "2026-12")["met"])
        add(4, "SBI", 150000)  # a deposit the owner marked as an investment
        add(5, "SHOP", 900000, "expense")
        p = savings_plan.progress(self.conn, "2026-12")
        self.assertEqual((p["total"], p["other"], p["met"]), (400000, 150000, True))

    def test_goals(self):
        go = lambda **d: dashboard.set_goal(self.conn, d)
        go(name="Laptop", amount="60,000", saved="10000", date="2027-05-24")
        go(name="Bicycle", amount="40000")
        gid = self.conn.execute("SELECT id FROM goals WHERE name='Laptop'").fetchone()["id"]
        go(id=gid, amount="5000")
        go(id=gid, amount="3000", take=1)
        with self.assertRaises(dashboard.BadInput):
            go(id=gid, amount="99999", take=1)
        go(name="laptop", amount="72000")  # changes the target only
        laptop, bicycle = analytics.goals(self.conn, date(2026, 12, 24))
        self.assertEqual((laptop["saved_paise"], laptop["left"], laptop["target_date"], laptop["per_month"]),
                         (1200000, 6000000, "2027-05-24", 1200000))
        self.assertEqual((bicycle["left"], bicycle["per_month"]), (4000000, None))
        self.assertIn("Goal Laptop: ₹12,000 of ₹72,000", daily_summary.summary(self.conn, date(2026, 12, 24)))
        go(delete=gid)
        self.assertEqual(len(analytics.goals(self.conn, date(2026, 12, 24))), 1)

    def test_month_names(self):
        day = date(2027, 1, 2)
        for text, want in (("last month", "2026-12"), ("December", "2026-12"), ("jan", "2027-01"),
                           ("November 2026", "2026-11"), ("2026-10", "2026-10")):
            self.assertEqual(splitwise.month_of(text, day), want)
        with self.assertRaises(splitwise.SplitwiseError):
            splitwise.month_of("soon", day)

    def test_next_bill(self):
        self.cards()
        self.conn.execute("INSERT INTO card_snapshots VALUES ('Axis cards','2026-12-24T23:00:00+05:30',100000,500000)")
        store_bill(self.conn, {"account": "XX1100", "due_date": "2027-01-09", "amount_paise": 60000,
                               "statement_date": "2026-12-21"})
        card = next(c for c in analytics.card_list(self.conn, date(2026, 12, 24)) if c["code"] == "XX1100")
        self.assertEqual((card["current"][0]["amount_paise"], card["next_amount"], card["next_statement"],
                          card["next_due"]), (60000, 40000, "2027-01-21", "2027-02-09"))

    def test_all_bills_reduce_cash_once(self):
        self.cards()
        self.conn.execute("INSERT INTO balance_snapshots VALUES ('XX1','2026-12-24T09:00:00+05:30',1000000,'you')")
        self.conn.execute("INSERT INTO card_snapshots VALUES ('Axis cards','2026-12-24T09:00:00+05:30',90000,500000)")
        for account, due, amount in (("XX2288", "2026-12-26", 10000), ("XX1100", "2027-01-09", 50000)):
            store_bill(self.conn, {"account": account, "due_date": due, "amount_paise": amount, "source": "you"})
        f = analytics.forecast(self.conn, date(2026, 12, 24))
        self.assertEqual((f["cash_end"], f["after_cards"]), (940000, 910000))
        self.assertEqual(analytics.cards(self.conn)[0]["unbilled"], 30000)

    def test_report_replaces_estimate_and_later_sip_adds(self):
        self.conn.execute("INSERT INTO holdings(name,kind,isin,units,units_as_of,price,price_as_of) "
                          "VALUES ('Old','Mutual fund','INF000A01011',1,'2026-01-01',1,'2026-01-01')")
        import_holdings.save(self.conn, "2026-12-23", [
            {"isin": "INF000A01011", "name": "EXMF", "units": 500.5, "price": 120.7, "date": "2026-12-22"}],
            {"INF000A01011": ("Example Index Fund-Direct Plan-Growth Option", 1, "")})
        for i, day in enumerate(("2026-12-03", "2027-01-04")):
            self.conn.execute("INSERT INTO investment_events VALUES (?,?,'sip','Example Index Direct Growth',"
                              "249980,24.0,122,'done','Upstox')", (str(i), day + "T18:00:00+05:30"))
        held = analytics.holdings(self.conn)
        self.assertEqual([h["units"] for h in held], [524.5])

    def test_bad_input(self):
        for call, data in ((dashboard.edit_transaction, {"id": 99}), (dashboard.set_balance, {"account": "no", "amount": 1}),
                           (dashboard.set_holding, {"name": "x", "units": -1, "price": 2})):
            with self.assertRaises(dashboard.BadInput):
                call(self.conn, data)


if __name__ == "__main__":
    unittest.main()
