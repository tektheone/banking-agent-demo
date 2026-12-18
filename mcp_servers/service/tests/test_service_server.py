from __future__ import annotations

import pytest
from bank_mcp_service import create_server

pytestmark = pytest.mark.anyio

TOOLS = {"get_card_status", "list_branches", "search_faq", "list_support_tickets", "get_support_ticket"}


@pytest.fixture
async def tools(connect):
    async with connect(create_server) as caller:
        yield caller


async def test_exposes_the_five_read_only_tools(tools) -> None:
    listed = await tools.client.list_tools()
    assert {t.name for t in listed.tools} == TOOLS
    for tool in listed.tools:
        assert "customer_id" in tool.input_schema["required"]
        assert tool.annotations is not None and tool.annotations.read_only_hint is True


async def test_get_card_status_lists_only_that_customers_cards(tools, admin_query) -> None:
    result = await tools.ok("get_card_status", customer_id="cust_005")
    expected = {r["card_id"] for r in admin_query("SELECT card_id FROM cards WHERE customer_id = 'cust_005'")}
    assert {c["card_id"] for c in result["cards"]} == expected
    statuses = {c["card_id"]: c["status"] for c in result["cards"]}
    assert statuses["card_005_chk_old"] == "expired"
    assert statuses["card_005_chk"] == "active"


async def test_get_card_status_for_one_card(tools) -> None:
    result = await tools.ok("get_card_status", customer_id="cust_002", card_id="card_002_chk")
    (card,) = result["cards"]
    assert card["status"] == "locked"
    assert card["status_reason"]
    assert len(card["card_number"]) == 16
    assert card["expiry"][2] == "/"


async def test_cannot_read_another_customers_card(tools) -> None:
    message = await tools.error("get_card_status", customer_id="cust_002", card_id="card_001_chk")
    assert "not found for this customer" in message


async def test_list_branches_flags_home_branch_first(tools) -> None:
    result = await tools.ok("list_branches", customer_id="cust_003")
    assert result["home_branch_id"] == "br_003"
    assert result["branches"][0]["branch_id"] == "br_003"
    assert result["branches"][0]["is_home_branch"] is True
    assert sum(b["is_home_branch"] for b in result["branches"]) == 1
    assert len(result["branches"]) == 6


async def test_list_branches_filters_by_city(tools) -> None:
    result = await tools.ok("list_branches", customer_id="cust_001", city="lakeside")
    assert {b["branch_id"] for b in result["branches"]} == {"br_004", "br_005"}
    assert not any(b["is_home_branch"] for b in result["branches"])


async def test_search_faq_finds_relevant_answers_and_products(tools) -> None:
    lost = await tools.ok("search_faq", customer_id="cust_001", query="I lost my card")
    assert lost["faqs"][0]["faq_id"] == "faq_002"

    savings = await tools.ok("search_faq", customer_id="cust_001", query="savings")
    assert "prod_savings" in {p["product_id"] for p in savings["products"]}

    nothing = await tools.ok("search_faq", customer_id="cust_001", query="zzzz unmatched")
    assert nothing["faqs"] == [] and nothing["products"] == []


async def test_search_faq_respects_limit(tools) -> None:
    result = await tools.ok("search_faq", customer_id="cust_001", query="card", limit=2)
    assert len(result["faqs"]) <= 2 and len(result["products"]) <= 2


async def test_list_support_tickets_only_that_customers(tools, admin_query) -> None:
    result = await tools.ok("list_support_tickets", customer_id="cust_001")
    rows = admin_query("SELECT ticket_id FROM support_tickets WHERE customer_id = 'cust_001'")
    expected = {r["ticket_id"] for r in rows}
    assert {t["ticket_id"] for t in result["tickets"]} == expected == {"tkt_1001", "tkt_1002"}
    assert all(t["message_count"] >= 1 for t in result["tickets"])
    updated = [t["updated_at"] for t in result["tickets"]]
    assert updated == sorted(updated, reverse=True)


async def test_list_support_tickets_filters_by_status(tools) -> None:
    result = await tools.ok("list_support_tickets", customer_id="cust_001", status="resolved")
    assert [t["ticket_id"] for t in result["tickets"]] == ["tkt_1002"]
    await tools.error("list_support_tickets", customer_id="cust_001", status="bogus")


async def test_get_support_ticket_includes_ordered_thread(tools) -> None:
    ticket = await tools.ok("get_support_ticket", customer_id="cust_001", ticket_id="tkt_1001")
    assert ticket["status"] == "in_progress"
    assert [m["author"] for m in ticket["messages"]] == ["customer", "agent", "customer"]
    sent = [m["sent_at"] for m in ticket["messages"]]
    assert sent == sorted(sent)


async def test_cannot_read_another_customers_ticket(tools) -> None:
    message = await tools.error("get_support_ticket", customer_id="cust_002", ticket_id="tkt_1001")
    assert "not found for this customer" in message


@pytest.mark.parametrize(
    ("tool", "extra"),
    [
        ("get_card_status", {}),
        ("list_branches", {}),
        ("search_faq", {"query": "card"}),
        ("list_support_tickets", {}),
        ("get_support_ticket", {"ticket_id": "tkt_1001"}),
    ],
)
async def test_unknown_customer_is_an_error(tools, tool, extra) -> None:
    assert "Unknown customer_id" in await tools.error(tool, customer_id="cust_999", **extra)
