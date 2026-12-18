"""Generate the mock bank seed data as SQL.

The output is deterministic (fixed RNG seed) and dates are written relative to
CURRENT_DATE, so the committed seed file never changes between runs yet always
loads as "the last 90 days" whenever the database is created.

Every person, address, phone number, email, SSN, account number and card number
here is fake and deliberately looks fake:
  * emails use the reserved example.com domain,
  * phone numbers use the fictional 555-01xx range,
  * SSNs start with 000, which is never issued,
  * card numbers are Luhn-valid numbers in the 400000 / 555555 test BINs.
Later phases redact this PII, so it needs to be present and realistic in shape.

Usage:
    python infra/db/generate_seed.py            # rewrite infra/db/init/02_seed.sql
    python infra/db/generate_seed.py --check    # exit 1 if the committed file is stale
"""

from __future__ import annotations

import argparse
import random
import sys
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

SEED_PATH = Path(__file__).resolve().parent / "init" / "02_seed.sql"
RNG_SEED = 20261218
HISTORY_DAYS = 90
TRANSACTIONS_PER_CUSTOMER = 50


@dataclass(frozen=True)
class Raw:
    """A SQL expression to emit verbatim (for CURRENT_DATE-relative values)."""

    sql: str


def days_ago(days: int) -> Raw:
    return Raw(f"CURRENT_DATE - {days}")


def at_days_ago(days: int, hour: int, minute: int) -> Raw:
    return Raw(f"(CURRENT_DATE - {days}) + TIME '{hour:02d}:{minute:02d}'")


def lit(value: object) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, Raw):
        return value.sql
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, int | Decimal):
        return str(value)
    if isinstance(value, list | tuple):
        return "ARRAY[" + ", ".join(lit(v) for v in value) + "]::text[]"
    text = str(value).replace("'", "''")
    return f"'{text}'"


def insert(table: str, columns: list[str], rows: list[tuple]) -> str:
    body = ",\n".join("    (" + ", ".join(lit(v) for v in row) + ")" for row in rows)
    return f"INSERT INTO {table} ({', '.join(columns)}) VALUES\n{body};\n"


def money(rng: random.Random, low: float, high: float) -> Decimal:
    return Decimal(f"{rng.uniform(low, high):.2f}")


def luhn_complete(partial: str) -> str:
    """Append the Luhn check digit to a 15-digit partial card number."""
    total = 0
    for i, ch in enumerate(reversed(partial)):
        digit = int(ch)
        if i % 2 == 0:
            digit *= 2
            if digit > 9:
                digit -= 9
        total += digit
    return partial + str((10 - total % 10) % 10)


BRANCHES = [
    (
        "br_001",
        "Springfield Main Street",
        "100 Main Street",
        "Springfield",
        "IL",
        "62701",
        "+1-202-555-0110",
        "Mon-Fri 9:00-17:00, Sat 9:00-13:00",
        ["teller", "safe_deposit", "notary", "mortgage_advice"],
        True,
    ),
    (
        "br_002",
        "Springfield Westside",
        "2450 West Example Avenue",
        "Springfield",
        "IL",
        "62704",
        "+1-202-555-0111",
        "Mon-Fri 9:00-18:00",
        ["teller", "business_banking"],
        True,
    ),
    (
        "br_003",
        "Riverton Plaza",
        "77 River Road",
        "Riverton",
        "IL",
        "62561",
        "+1-202-555-0112",
        "Mon-Fri 8:30-16:30, Sat 9:00-12:00",
        ["teller", "notary"],
        True,
    ),
    (
        "br_004",
        "Lakeside Commons",
        "15 Lakeshore Drive",
        "Lakeside",
        "IL",
        "62999",
        "+1-202-555-0113",
        "Mon-Fri 9:00-17:00",
        ["teller", "safe_deposit", "foreign_currency"],
        True,
    ),
    (
        "br_005",
        "Lakeside Express (ATM only)",
        "300 Harbor Lane",
        "Lakeside",
        "IL",
        "62998",
        "+1-202-555-0114",
        "ATM 24/7",
        [],
        True,
    ),
    (
        "br_006",
        "Oakdale Village",
        "9 Old Mill Court",
        "Oakdale",
        "IL",
        "62888",
        "+1-202-555-0115",
        "Tue-Sat 10:00-15:00",
        ["teller", "mortgage_advice"],
        False,
    ),
]

# (customer_id, name, email, phone, dob, ssn, street, city, state, zip, branch, since, account types)
CUSTOMERS = [
    (
        "cust_001",
        "Avery Sample",
        "avery.sample@example.com",
        "+1-202-555-0101",
        "1985-03-14",
        "000-12-3401",
        "12 Example Lane",
        "Springfield",
        "IL",
        "62701",
        "br_001",
        "2015-06-01",
        ["checking", "savings", "credit_card"],
    ),
    (
        "cust_002",
        "Jordan Placeholder",
        "jordan.placeholder@example.com",
        "+1-202-555-0102",
        "1992-11-02",
        "000-12-3402",
        "48 Mockingbird Road",
        "Springfield",
        "IL",
        "62704",
        "br_002",
        "2019-01-15",
        ["checking", "credit_card"],
    ),
    (
        "cust_003",
        "Riley Example",
        "riley.example@example.com",
        "+1-202-555-0103",
        "2001-07-21",
        "000-12-3403",
        "5 Sandbox Street, Apt 2B",
        "Riverton",
        "IL",
        "62561",
        "br_003",
        "2022-09-10",
        ["checking"],
    ),
    (
        "cust_004",
        "Morgan Fakename",
        "morgan.fakename@example.com",
        "+1-202-555-0104",
        "1978-01-30",
        "000-12-3404",
        "301 Testing Boulevard",
        "Lakeside",
        "IL",
        "62999",
        "br_004",
        "2010-03-22",
        ["checking", "savings"],
    ),
    (
        "cust_005",
        "Casey Demo",
        "casey.demo@example.com",
        "+1-202-555-0105",
        "1969-05-09",
        "000-12-3405",
        "88 Prototype Place",
        "Oakdale",
        "IL",
        "62888",
        "br_006",
        "2008-11-30",
        ["checking", "savings", "credit_card"],
    ),
]

ACCOUNT_NICKNAMES = {
    "checking": "Everyday Checking",
    "savings": "High-Yield Savings",
    "credit_card": "Rewards Credit Card",
}
ACCOUNT_SUFFIX = {"checking": "chk", "savings": "sav", "credit_card": "cc"}

MERCHANTS = {
    "groceries": (["Fresh Fields Market", "Corner Grocer Co", "Valley Food Co-op"], 18, 140),
    "dining": (["Blue Plate Diner", "Noodle Lab", "Sunrise Coffee House", "Slice Society"], 4, 65),
    "transport": (["Metro Transit", "QuickRide Rideshare", "Fuel Stop Gas"], 3, 70),
    "utilities": (["City Power & Light", "AquaFlow Water", "Streamline Internet"], 35, 160),
    "entertainment": (["Cineplex 8", "StreamBox Subscription", "Arcade Alley"], 8, 45),
    "shopping": (["MegaMart", "Bookworm Books", "Gadget Garage"], 12, 320),
    "health": (["Wellness Pharmacy", "Peak Fitness Gym"], 10, 90),
    "travel": (["SkyHigh Airlines", "Harbor View Hotel"], 120, 680),
}
SPEND_CATEGORIES = list(MERCHANTS)


def build_accounts(rng: random.Random) -> list[tuple]:
    rows = []
    for n, customer in enumerate(CUSTOMERS, start=1):
        customer_id, since, types = customer[0], customer[11], customer[12]
        for kind in types:
            account_id = f"acc_{n:03d}_{ACCOUNT_SUFFIX[kind]}"
            number = f"00{n:02d}{['checking', 'savings', 'credit_card'].index(kind) + 1}{rng.randint(10000, 99999)}"
            if kind == "credit_card":
                limit = Decimal(rng.choice([2500, 5000, 8000, 12000]))
                owed = money(rng, 150, float(limit) * 0.4)
                rows.append(
                    (
                        account_id,
                        customer_id,
                        kind,
                        ACCOUNT_NICKNAMES[kind],
                        number,
                        None,
                        "USD",
                        owed,
                        limit - owed,
                        limit,
                        Decimal("21.99"),
                        "open",
                        since,
                    )
                )
            else:
                balance = money(rng, 800, 9000) if kind == "checking" else money(rng, 2500, 42000)
                rate = Decimal("0.05") if kind == "checking" else Decimal("4.10")
                rows.append(
                    (
                        account_id,
                        customer_id,
                        kind,
                        ACCOUNT_NICKNAMES[kind],
                        number,
                        "000000000",
                        "USD",
                        balance,
                        balance,
                        None,
                        rate,
                        "open",
                        since,
                    )
                )
    # One frozen account so status questions have something interesting to find.
    rows = [r if r[0] != "acc_004_sav" else (*r[:11], "frozen", r[12]) for r in rows]
    return rows


def build_transactions(rng: random.Random, accounts: list[tuple]) -> list[tuple]:
    rows: list[tuple] = []
    counter = 0

    def add(account_id: str, day: int, amount: Decimal, merchant: str, category: str, description: str) -> None:
        nonlocal counter
        counter += 1
        status = "pending" if day <= 1 else "posted"
        rows.append(
            (
                f"txn_{counter:05d}",
                account_id,
                at_days_ago(day, rng.randint(7, 21), rng.randint(0, 59)),
                amount,
                merchant,
                category,
                description,
                status,
            )
        )

    by_customer: dict[str, dict[str, str]] = {}
    for acc in accounts:
        by_customer.setdefault(acc[1], {})[acc[2]] = acc[0]

    for n, customer in enumerate(CUSTOMERS, start=1):
        customer_id = customer[0]
        accs = by_customer[customer_id]
        chk, sav, cc = accs.get("checking"), accs.get("savings"), accs.get("credit_card")
        start = len(rows)
        salary = money(rng, 1800, 3600)
        for day in range(HISTORY_DAYS - 3, 0, -14):
            add(chk, day, salary, "Acme Corp Payroll", "income", "Direct deposit - ACME CORP PAYROLL")
        rent = money(rng, 900, 2100)
        for month in range(3):
            day = HISTORY_DAYS - 5 - month * 30
            add(chk, day, -rent, "Oakwood Property Management", "housing", "Monthly rent - ACH debit")
            if sav:
                move = Decimal(rng.choice([100, 200, 250, 500]))
                add(chk, day - 1, -move, "Internal transfer", "transfer", f"Transfer to savings {sav}")
                add(sav, day - 1, move, "Internal transfer", "transfer", f"Transfer from checking {chk}")
                add(sav, day - 2, money(rng, 5, 60), "Interest", "interest", "Monthly interest credit")
            if cc:
                payment = money(rng, 150, 900)
                add(chk, day - 3, -payment, "Card payment", "card_payment", f"Payment to credit card {cc}")
                add(cc, day - 3, payment, "Card payment", "card_payment", "Payment received - thank you")
        # A couple of peer-to-peer payments whose descriptions carry another
        # person's PII, so later redaction has free text to work on.
        friend = CUSTOMERS[n % len(CUSTOMERS)]
        add(
            chk,
            rng.randint(10, 60),
            -money(rng, 15, 120),
            "QuickPay",
            "p2p_payment",
            f"QuickPay to {friend[1]} ({friend[2]}, {friend[3]})",
        )
        add(
            chk,
            rng.randint(10, 60),
            money(rng, 15, 120),
            "QuickPay",
            "p2p_payment",
            f"QuickPay from {friend[1]} - memo: dinner split, call me at {friend[3]}",
        )

        while len(rows) - start < TRANSACTIONS_PER_CUSTOMER:
            category = rng.choice(SPEND_CATEGORIES)
            merchants, low, high = MERCHANTS[category]
            merchant = rng.choice(merchants)
            account = cc if cc and rng.random() < 0.6 else chk
            kind = "Card purchase" if account == cc else "Debit card purchase"
            day = rng.randint(0, HISTORY_DAYS - 1)
            add(account, day, -money(rng, low, high), merchant, category, f"{kind} - {merchant.upper()}")
    return rows


def build_cards(rng: random.Random, accounts: list[tuple]) -> list[tuple]:
    names = {c[0]: c[1] for c in CUSTOMERS}
    rows = []
    for acc in accounts:
        account_id, customer_id, kind = acc[0], acc[1], acc[2]
        if kind == "savings":
            continue
        debit = kind == "checking"
        prefix = "400000" if debit else "555555"
        number = luhn_complete(prefix + "".join(str(rng.randint(0, 9)) for _ in range(9)))
        card_id = f"card_{account_id[4:]}"
        rows.append(
            [
                card_id,
                customer_id,
                account_id,
                "debit" if debit else "credit",
                "Visa" if debit else "Mastercard",
                number,
                names[customer_id].upper(),
                rng.randint(1, 12),
                2028 + rng.randint(0, 2),
                "active",
                None,
                Decimal(1500 if debit else 5000),
                True,
            ]
        )
    status_overrides = {
        "card_002_chk": ("locked", "Locked by customer in the mobile app"),
        "card_003_chk": ("reported_lost", "Reported lost by phone; replacement mailed"),
        "card_001_cc": ("locked", "Temporarily locked after suspected fraud alert"),
    }
    for row in rows:
        if row[0] in status_overrides:
            row[9], row[10] = status_overrides[row[0]]
    # Casey's previous debit card expired and was replaced by the active one.
    old = luhn_complete("400000" + "".join(str(rng.randint(0, 9)) for _ in range(9)))
    rows.append(
        [
            "card_005_chk_old",
            "cust_005",
            "acc_005_chk",
            "debit",
            "Visa",
            old,
            "CASEY DEMO",
            3,
            2025,
            "expired",
            "Replaced by card_005_chk",
            Decimal(1500),
            False,
        ]
    )
    return [tuple(r) for r in rows]


PRODUCTS = [
    (
        "prod_checking",
        "Everyday Checking",
        "checking",
        "No-minimum checking account with free debit card and mobile deposits.",
        "0.05% APY",
        "$0",
    ),
    (
        "prod_student_checking",
        "Student Checking",
        "checking",
        "Checking for students aged 17-24 with no overdraft fees.",
        "0.05% APY",
        "$0",
    ),
    (
        "prod_savings",
        "High-Yield Savings",
        "savings",
        "Savings account with tiered interest and no monthly fee above a $300 balance.",
        "4.10% APY",
        "$5 (waived above $300)",
    ),
    (
        "prod_cd_12",
        "12-Month Certificate of Deposit",
        "certificate",
        "Fixed-rate deposit locked for 12 months; early withdrawal penalty applies.",
        "4.60% APY",
        "$0",
    ),
    (
        "prod_rewards_card",
        "Rewards Credit Card",
        "credit_card",
        "1.5% cash back on all purchases, 3% on dining; no annual fee.",
        "21.99% variable APR",
        "$0",
    ),
    (
        "prod_personal_loan",
        "Personal Loan",
        "loan",
        "Unsecured loans from $2,000 to $35,000 over 2 to 5 years.",
        "From 8.99% APR",
        "$0",
    ),
]

FAQ = [
    (
        "faq_001",
        "cards",
        "How do I lock or unlock my debit card?",
        "Open the mobile app, choose the card, and toggle Lock card. Unlocking works the same way. "
        "A locked card declines new purchases but recurring payments you set up still go through.",
    ),
    (
        "faq_002",
        "cards",
        "What should I do if my card is lost or stolen?",
        "Lock the card in the app right away, then call the card services line at +1-202-555-0199. "
        "We cancel the old number and mail a replacement within 5-7 business days.",
    ),
    (
        "faq_003",
        "cards",
        "When will my replacement card arrive?",
        "Replacement cards arrive within 5-7 business days. Expedited delivery (2 business days) is "
        "available for a $15 fee.",
    ),
    (
        "faq_004",
        "accounts",
        "What is the difference between current and available balance?",
        "Current balance includes all posted transactions. Available balance also subtracts pending "
        "transactions and holds, so it is what you can spend right now.",
    ),
    (
        "faq_005",
        "accounts",
        "How do I open a savings account?",
        "Existing customers can open a High-Yield Savings account in the app under Products, or at any "
        "branch. There is no minimum opening deposit.",
    ),
    (
        "faq_006",
        "accounts",
        "Why is my account frozen?",
        "Accounts are frozen when we need to verify activity or documents. Contact support or visit "
        "your home branch with photo ID to resolve it.",
    ),
    (
        "faq_007",
        "transfers",
        "How long do transfers between my accounts take?",
        "Transfers between your own accounts are instant. Transfers to other banks take 1-3 business days.",
    ),
    (
        "faq_008",
        "fees",
        "Are there overdraft fees?",
        "Everyday Checking charges no overdraft fee for overdrafts under $50. Student Checking never "
        "charges overdraft fees.",
    ),
    (
        "faq_009",
        "fees",
        "Do you charge foreign transaction fees?",
        "The Rewards Credit Card has no foreign transaction fees. Debit card purchases abroad carry a 1% fee.",
    ),
    (
        "faq_010",
        "security",
        "How do I report a suspicious transaction?",
        "Open the transaction in the app and choose Report a problem, or call +1-202-555-0199. We never "
        "ask for your full card number or PIN by email.",
    ),
    (
        "faq_011",
        "branches",
        "Which branches offer notary services?",
        "Notary services are available at Springfield Main Street and Riverton Plaza by appointment.",
    ),
    (
        "faq_012",
        "online_banking",
        "How do I reset my online banking password?",
        "Choose Forgot password on the sign-in page. We send a one-time code to the phone number on file.",
    ),
]

# (ticket_id, customer, subject, category, status, priority, opened days ago, updated days ago, messages)
TICKETS = [
    (
        "tkt_1001",
        "cust_001",
        "Unrecognised charge at Gadget Garage",
        "dispute",
        "in_progress",
        "high",
        12,
        3,
        [
            (
                "customer",
                "I don't recognise a $289.99 charge from GADGET GARAGE on my credit card "
                "5555 55xx. Please call me on +1-202-555-0101.",
            ),
            ("agent", "Thanks Avery. We have opened a dispute and temporarily locked the card as a precaution."),
            ("customer", "Thanks. My email for the paperwork is avery.sample@example.com."),
        ],
    ),
    (
        "tkt_1002",
        "cust_001",
        "Update mailing address",
        "profile",
        "resolved",
        "normal",
        40,
        38,
        [
            ("customer", "Please update my address to 12 Example Lane, Springfield IL 62701."),
            ("agent", "Done - your mailing address has been updated."),
        ],
    ),
    (
        "tkt_1003",
        "cust_002",
        "Card locked - cannot unlock in app",
        "cards",
        "open",
        "normal",
        2,
        2,
        [
            (
                "customer",
                "I locked my debit card yesterday and the unlock toggle is greyed out. "
                "My date of birth is 1992-11-02 if you need to verify me.",
            ),
        ],
    ),
    (
        "tkt_1004",
        "cust_003",
        "Lost debit card",
        "cards",
        "in_progress",
        "high",
        6,
        4,
        [
            ("customer", "Lost my wallet with my debit card. SSN 000-12-3403 for verification."),
            ("agent", "We cancelled the card and mailed a replacement to 5 Sandbox Street, Apt 2B, Riverton."),
        ],
    ),
    (
        "tkt_1005",
        "cust_004",
        "Savings account frozen",
        "accounts",
        "open",
        "high",
        9,
        1,
        [
            ("customer", "My savings account shows as frozen. Please call +1-202-555-0104."),
            ("agent", "We need to verify a recent deposit. Please bring photo ID to Lakeside Commons."),
        ],
    ),
    (
        "tkt_1006",
        "cust_005",
        "Question about CD rates",
        "products",
        "closed",
        "low",
        55,
        50,
        [
            ("customer", "What is the current 12-month CD rate?"),
            ("agent", "The 12-Month Certificate of Deposit currently pays 4.60% APY."),
        ],
    ),
    (
        "tkt_1007",
        "cust_005",
        "New card not received",
        "cards",
        "resolved",
        "normal",
        30,
        21,
        [
            ("customer", "My old card expired and the new one has not arrived at 88 Prototype Place."),
            ("agent", "The replacement was delivered on the 9th; it is now active."),
        ],
    ),
]


def build_tickets(rng: random.Random) -> tuple[list[tuple], list[tuple]]:
    tickets, messages = [], []
    for ticket_id, customer_id, subject, category, status, priority, opened, updated, thread in TICKETS:
        tickets.append(
            (
                ticket_id,
                customer_id,
                subject,
                category,
                status,
                priority,
                at_days_ago(opened, 9, rng.randint(0, 59)),
                at_days_ago(updated, 16, rng.randint(0, 59)),
            )
        )
        # Spread the thread across the ticket's lifetime, oldest first.
        for i, (author, body) in enumerate(thread):
            day = opened - (opened - updated) * i // max(len(thread) - 1, 1)
            messages.append(
                (f"{ticket_id}_m{i + 1}", ticket_id, author, body, at_days_ago(day, 10 + i, rng.randint(0, 59)))
            )
    return tickets, messages


def generate() -> str:
    rng = random.Random(RNG_SEED)
    accounts = build_accounts(rng)
    transactions = build_transactions(rng, accounts)
    cards = build_cards(rng, accounts)
    tickets, messages = build_tickets(rng)
    customers = [c[:12] for c in CUSTOMERS]
    parts = [
        "-- GENERATED by infra/db/generate_seed.py - do not edit by hand.\n"
        "-- All people, contact details, SSNs and card numbers are fake.\n",
        insert(
            "branches",
            ["branch_id", "name", "street", "city", "state", "postal_code", "phone", "hours", "services", "has_atm"],
            BRANCHES,
        ),
        insert(
            "customers",
            [
                "customer_id",
                "full_name",
                "email",
                "phone",
                "date_of_birth",
                "ssn",
                "street",
                "city",
                "state",
                "postal_code",
                "home_branch_id",
                "customer_since",
            ],
            customers,
        ),
        insert(
            "accounts",
            [
                "account_id",
                "customer_id",
                "account_type",
                "nickname",
                "account_number",
                "routing_number",
                "currency",
                "current_balance",
                "available_balance",
                "credit_limit",
                "interest_rate",
                "status",
                "opened_on",
            ],
            accounts,
        ),
        insert(
            "transactions",
            ["transaction_id", "account_id", "posted_at", "amount", "merchant", "category", "description", "status"],
            transactions,
        ),
        insert(
            "cards",
            [
                "card_id",
                "customer_id",
                "account_id",
                "card_type",
                "network",
                "card_number",
                "cardholder_name",
                "expiry_month",
                "expiry_year",
                "status",
                "status_reason",
                "daily_limit",
                "contactless",
            ],
            cards,
        ),
        insert("products", ["product_id", "name", "product_type", "summary", "rate", "monthly_fee"], PRODUCTS),
        insert("faq_entries", ["faq_id", "category", "question", "answer"], FAQ),
        insert(
            "support_tickets",
            ["ticket_id", "customer_id", "subject", "category", "status", "priority", "created_at", "updated_at"],
            tickets,
        ),
        insert("support_ticket_messages", ["message_id", "ticket_id", "author", "body", "sent_at"], messages),
    ]
    return "\n".join(parts)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true", help="fail if the committed seed file is out of date")
    args = parser.parse_args()
    sql = generate()
    if args.check:
        if not SEED_PATH.exists() or SEED_PATH.read_text() != sql:
            print(f"{SEED_PATH} is stale; run: python infra/db/generate_seed.py", file=sys.stderr)
            return 1
        return 0
    SEED_PATH.write_text(sql)
    print(f"wrote {SEED_PATH}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
