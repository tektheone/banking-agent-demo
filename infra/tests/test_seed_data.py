"""Checks on the generated mock bank data."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

GENERATOR = Path(__file__).resolve().parents[1] / "db" / "generate_seed.py"


def _load_generator():
    spec = importlib.util.spec_from_file_location("generate_seed", GENERATOR)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve annotations through sys.modules
    spec.loader.exec_module(module)
    return module


def _luhn_valid(number: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(number)):
        digit = int(ch)
        if i % 2 == 1:
            digit *= 2
            if digit > 9:
                digit -= 9
        total += digit
    return total % 10 == 0


def test_committed_seed_matches_generator() -> None:
    generator = _load_generator()
    assert generator.SEED_PATH.read_text() == generator.generate(), "run: python infra/db/generate_seed.py"


def test_customers_have_one_to_three_accounts(admin_query) -> None:
    rows = admin_query("SELECT customer_id, count(*) AS n FROM accounts GROUP BY customer_id ORDER BY customer_id")
    assert len(rows) == 5
    assert all(1 <= r["n"] <= 3 for r in rows)
    types = {r["account_type"] for r in admin_query("SELECT DISTINCT account_type FROM accounts")}
    assert types == {"checking", "savings", "credit_card"}


def test_each_customer_has_fifty_transactions_within_ninety_days(admin_query) -> None:
    rows = admin_query(
        """
        SELECT a.customer_id, count(*) AS n, min(t.posted_at::date) AS first, max(t.posted_at::date) AS last
        FROM transactions t JOIN accounts a USING (account_id) GROUP BY a.customer_id
        """
    )
    assert len(rows) == 5
    today = admin_query("SELECT CURRENT_DATE AS d")[0]["d"]
    for row in rows:
        assert row["n"] == 50
        assert (today - row["first"]).days < 90
        assert row["last"] <= today


def test_fake_pii_is_obviously_fake(admin_query) -> None:
    for row in admin_query("SELECT email, phone, ssn FROM customers"):
        assert row["email"].endswith("@example.com")
        assert row["phone"].startswith("+1-202-555-01")
        assert row["ssn"].startswith("000-")
    for row in admin_query("SELECT card_number FROM cards"):
        assert row["card_number"][:6] in {"400000", "555555"}
        assert _luhn_valid(row["card_number"])


def test_service_data_is_present(admin_query) -> None:
    counts = admin_query(
        """
        SELECT (SELECT count(*) FROM branches) AS branches, (SELECT count(*) FROM faq_entries) AS faqs,
               (SELECT count(*) FROM products) AS products, (SELECT count(*) FROM support_tickets) AS tickets,
               (SELECT count(DISTINCT status) FROM cards) AS card_statuses
        """
    )[0]
    assert counts["branches"] >= 5 and counts["faqs"] >= 10 and counts["products"] >= 5
    assert counts["tickets"] >= 5 and counts["card_statuses"] >= 3
