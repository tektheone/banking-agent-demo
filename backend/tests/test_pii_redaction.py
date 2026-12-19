"""PII detection, placeholders, restore, persistence, telemetry masking and log masking. All offline."""

from __future__ import annotations

import json
import logging

import pytest
from bank_backend.pii import (
    PlaceholderMap,
    PlaceholderStore,
    PresidioDetector,
    Redaction,
    Redactor,
    RegexDetector,
    SessionBusyError,
    install_log_redaction,
    redact_data_for_telemetry,
    redact_for_telemetry,
    set_default_redaction,
)
from fakeredis import FakeAsyncRedis

pytestmark = pytest.mark.anyio


@pytest.fixture(scope="module")
def presidio() -> PresidioDetector:
    detector = PresidioDetector()
    detector.warm_up()
    return detector


@pytest.fixture(params=["regex", "presidio"])
def detector(request: pytest.FixtureRequest):
    return RegexDetector() if request.param == "regex" else request.getfixturevalue("presidio")


def redact(detector, text: str, mapping: PlaceholderMap | None = None) -> str:
    mapping = PlaceholderMap() if mapping is None else mapping
    return Redactor(detector).redact(text, mapping.placeholder_for, known=mapping)


@pytest.mark.parametrize(
    ("text", "raw", "placeholder"),
    [
        ("Write to avery.sample@example.com please", "avery.sample@example.com", "<EMAIL_1>"),
        ("Call me on +1-202-555-0101 tomorrow", "+1-202-555-0101", "<PHONE_1>"),
        ("Call (202) 555-0101 tomorrow", "(202) 555-0101", "<PHONE_1>"),
        ("My card is 5555 5576 7985 0088.", "5555 5576 7985 0088", "<CARD_1>"),
        ("My card is 4000001520638594.", "4000001520638594", "<CARD_1>"),
        ("My SSN is 000-12-3401.", "000-12-3401", "<SSN_1>"),
        ("account number is 0001160501", "0001160501", "<ACCOUNT_1>"),
        ("routing number 000000000", "000000000", "<ROUTING_1>"),
        (
            "Please mail it to 12 Example Lane, Springfield IL 62701.",
            "12 Example Lane, Springfield IL 62701",
            "<ADDRESS_1>",
        ),
        ("Hello Avery Sample, your balance is 5", "Avery Sample", "<PERSON_1>"),
    ],
)
def test_each_pii_type_is_replaced_by_a_placeholder(detector, text: str, raw: str, placeholder: str) -> None:
    mapping = PlaceholderMap()
    out = redact(detector, text, mapping)
    assert raw not in out
    assert placeholder in out
    assert mapping.restore(out) == text


def test_ids_amounts_and_masked_numbers_are_left_alone(detector) -> None:
    text = '{"account_id": "acc_001_chk", "ticket_id": "tkt_1001", "current_balance": "13076.49", "last4": "0501"}'
    assert redact(detector, text) == text
    assert (
        redact(detector, "Card 5555 55xx, balance -2083.53 on txn_00001")
        == "Card 5555 55xx, balance -2083.53 on txn_00001"
    )


def test_json_field_names_type_the_values_and_numbers_are_kept(detector) -> None:
    record = {
        "cards": [{"card_id": "card_001_cc", "card_number": "5555557679850088", "cardholder_name": "AVERY SAMPLE"}],
        "routing_number": "000000000",
        "daily_limit": 5000,
        "merchant": "Blue Plate Diner",
    }
    mapping = PlaceholderMap()
    out = json.loads(redact(detector, json.dumps(record), mapping))
    assert out["cards"][0] == {
        "card_id": "card_001_cc",
        "card_number": "<CARD_1>",
        "cardholder_name": "<PERSON_1>",
    }
    assert out["routing_number"] == "<ROUTING_1>"
    assert out["daily_limit"] == 5000
    assert out["merchant"] == "Blue Plate Diner"
    assert json.loads(mapping.restore(json.dumps(out))) == record


def test_same_value_gets_the_same_placeholder_whatever_its_formatting(detector) -> None:
    mapping = PlaceholderMap()
    first = redact(detector, "Call +1-202-555-0101 or email a.b@example.com", mapping)
    second = redact(detector, "Phone 202-555-0101, mail A.B@Example.com, other 202-555-0102", mapping)
    assert first == "Call <PHONE_1> or email <EMAIL_1>"
    assert second == "Phone <PHONE_1>, mail <EMAIL_1>, other <PHONE_2>"


def test_names_seen_once_are_caught_in_any_casing_later(detector) -> None:
    mapping = PlaceholderMap()
    redact(detector, json.dumps({"cardholder_name": "AVERY SAMPLE"}), mapping)
    assert redact(detector, "Is avery sample the owner? Yes, Avery Sample.", mapping) == (
        "Is <PERSON_1> the owner? Yes, <PERSON_1>."
    )


def test_existing_placeholders_are_never_redacted_again(detector) -> None:
    text = "Card <CARD_1> belongs to <PERSON_2>; account <ACCOUNT_3>"
    assert redact(detector, text) == text


def test_restore_leaves_unknown_placeholders_and_other_text_alone() -> None:
    mapping = PlaceholderMap()
    placeholder = mapping.placeholder_for("EMAIL", "a@example.com")
    assert (
        mapping.restore(f"{placeholder} and <EMAIL_9> and <b>bold</b>") == "a@example.com and <EMAIL_9> and <b>bold</b>"
    )


def test_p2p_counterparty_names_are_found() -> None:
    out = redact(RegexDetector(), "QuickPay to Jordan Placeholder (jordan.placeholder@example.com, +1-202-555-0102)")
    assert out == "QuickPay to <PERSON_1> (<EMAIL_1>, <PHONE_1>)"


async def test_placeholders_persist_across_turns_and_stay_per_session() -> None:
    redis = FakeAsyncRedis()
    redaction = Redaction(RegexDetector(), store=PlaceholderStore(redis, ttl_seconds=100))

    async with redaction.turn("session-0001"):
        assert redaction.redact("card 4000001520638594 mail a@example.com") == "card <CARD_1> mail <EMAIL_1>"
    async with redaction.turn("session-0001"):
        assert redaction.redact("again 4000001520638594, new 5555557679850088") == "again <CARD_1>, new <CARD_2>"
        assert redaction.restore("<EMAIL_1> <CARD_2>") == "a@example.com 5555557679850088"
    async with redaction.turn("session-0002"):
        assert redaction.redact("card 5555557679850088") == "card <CARD_1>"  # another session counts from 1
        assert redaction.restore("<EMAIL_1>") == "<EMAIL_1>"  # and cannot see the first session's values

    assert 0 < await redis.ttl("chat:session:session-0001:pii") <= 100
    await redis.aclose()


async def test_a_second_turn_waits_for_the_first_then_gets_busy() -> None:
    redis = FakeAsyncRedis()
    store = PlaceholderStore(redis, ttl_seconds=100, wait_seconds=0.2)
    redaction = Redaction(RegexDetector(), store=store)
    async with redaction.turn("session-0001"):
        with pytest.raises(SessionBusyError):
            async with redaction.turn("session-0001"):
                pass
    async with redaction.turn("session-0001"):  # the lock was released
        pass
    await redis.aclose()


def test_restore_on_return_is_a_setting() -> None:
    from bank_backend.pii import RedactingHooks

    for enabled in (True, False):
        redaction = Redaction(RegexDetector(), restore_on_return=enabled)
        hooks = RedactingHooks(redaction)
        # Outside a store-backed turn there is nothing to restore, so use the in-memory turn scope.
        import asyncio

        async def run(hooks=hooks, redaction=redaction, enabled=enabled) -> None:
            async with redaction.turn("session-0001"):
                red = hooks.filter_text("mail a@example.com", stage="final_answer", agent="coordinator")
                assert red == "mail <EMAIL_1>"
                shown = hooks.filter_text(red, stage="customer_view", agent="api")
                assert shown == ("mail a@example.com" if enabled else "mail <EMAIL_1>")
                # Tool arguments are always restored: the MCP server needs the real search term.
                assert hooks.filter_text("<EMAIL_1>", stage="tool_input", agent="service") == "a@example.com"

        asyncio.run(run())


def test_redact_for_telemetry_masks_pii_but_not_session_placeholders() -> None:
    out = redact_for_telemetry("card 4000001520638594, <CARD_1>, mail a@example.com, ssn 000-12-3401")
    assert out == "card [REDACTED:CARD], <CARD_1>, mail [REDACTED:EMAIL], ssn [REDACTED:SSN]"
    assert redact_data_for_telemetry({"a": ["call +1-202-555-0101", 3], "b": None}) == {
        "a": ["call [REDACTED:PHONE]", 3],
        "b": None,
    }


def test_log_records_never_carry_raw_pii(caplog: pytest.LogCaptureFixture) -> None:
    set_default_redaction(Redaction(RegexDetector()))
    install_log_redaction()
    install_log_redaction()  # idempotent
    log = logging.getLogger("bank_backend.test_pii")
    with caplog.at_level(logging.INFO, logger="bank_backend.test_pii"):
        log.warning("paid %s with card %s", "a@example.com", "4000001520638594")
        try:
            raise RuntimeError("rejected 000-12-3401")
        except RuntimeError:
            log.exception("failed for +1-202-555-0101")
    text = caplog.text
    for raw in ("a@example.com", "4000001520638594", "000-12-3401", "+1-202-555-0101"):
        assert raw not in text
    assert "[REDACTED:CARD]" in text and "[REDACTED:SSN]" in text
    assert "Traceback" in text


def test_uvicorn_access_records_still_format_and_are_masked() -> None:
    from uvicorn.logging import AccessFormatter

    set_default_redaction(Redaction(RegexDetector()))
    install_log_redaction()
    record = logging.getLogger("uvicorn.access").makeRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:41384", "GET", "/accounts?email=a@example.com", "1.1", 200),
        None,
    )
    line = AccessFormatter('%(client_addr)s - "%(request_line)s" %(status_code)s').format(record)
    assert line == '127.0.0.1:41384 - "GET /accounts?email=[REDACTED:EMAIL] HTTP/1.1" 200 OK'
