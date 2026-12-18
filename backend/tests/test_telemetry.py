"""Observability and cost: span structure, cost arithmetic, metrics exposure and /usage isolation.

Everything runs offline against fake model clients; spans go to an in-memory exporter.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from decimal import Decimal

import httpx
import pytest
from agents.testing import ScriptedModel, assistant_message, function_call
from agents.usage import Usage
from bank_backend.chat import ChatService
from bank_backend.coordinator import Coordinator
from bank_backend.main import create_app
from bank_backend.session_store import SessionStore
from bank_backend.subagents import SubagentRunner
from bank_backend.telemetry import PriceTable, Telemetry, TelemetryHooks, UsageStore, load_price_table
from bank_backend.telemetry.pricing import ModelPrice
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

pytestmark = pytest.mark.anyio

SESSION = "session-0001"
SUBAGENT_USAGE = Usage(requests=1, input_tokens=100, output_tokens=20, total_tokens=120)
# anthropic_message() in conftest reports 10 input / 5 output tokens per Claude call.
PRICES = PriceTable(
    version="test",
    as_of="2026-01-01",
    currency="USD",
    models={
        "claude-sonnet-5-5": ModelPrice(Decimal("2"), Decimal("10")),
        "ScriptedModel": ModelPrice(Decimal("1.25"), Decimal("10")),
    },
)


class Traced:
    """A chat service wired with telemetry, plus access to what it exported."""

    def __init__(self, telemetry: Telemetry, exporter: InMemorySpanExporter, service: ChatService) -> None:
        self.telemetry = telemetry
        self.exporter = exporter
        self.service = service

    @property
    def spans(self) -> list[ReadableSpan]:
        return list(self.exporter.get_finished_spans())

    def of_kind(self, kind: str) -> list[ReadableSpan]:
        return [s for s in self.spans if s.attributes["bank.span.kind"] == kind]


@pytest.fixture
def make_traced(settings, redis, mcp_gateways, hooks) -> Callable[..., Traced]:
    def build(anthropic_client, **subagent_models: ScriptedModel) -> Traced:
        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        telemetry = Telemetry(
            tracer=provider.get_tracer("test"),
            prices=PRICES,
            usage=UsageStore(redis, ttl_seconds=3600),
            hash_key=b"test-key",
        )
        traced_hooks = TelemetryHooks(hooks, telemetry)
        runner = SubagentRunner(
            mcp_gateways,
            model_for=lambda agent: subagent_models[agent],
            hooks=traced_hooks,
            max_turns=settings.subagent_max_turns,
            telemetry=telemetry,
        )
        store = SessionStore(redis, ttl_seconds=3600, max_messages=settings.history_max_messages)
        coordinator = Coordinator(anthropic_client, runner, settings, traced_hooks, telemetry)
        return Traced(telemetry, exporter, ChatService(store, coordinator, traced_hooks, telemetry))

    return build


def accounts_model(*, tool: str = "list_accounts", arguments: dict | None = None) -> ScriptedModel:
    return ScriptedModel(
        [[function_call(tool, arguments or {}, call_id="c1")], [assistant_message("done")]],
        default_usage=SUBAGENT_USAGE,
    )


def delegate_to_accounts(make_anthropic, claude):
    return make_anthropic(
        claude.call(claude.tool_use("tu_1", "ask_accounts_agent", request="List my accounts.")),
        claude.final("You have three accounts."),
    )


def parent_name(span: ReadableSpan, spans: list[ReadableSpan]) -> str | None:
    parents = [s for s in spans if span.parent is not None and s.context.span_id == span.parent.span_id]
    return parents[0].name if parents else None


# -- span structure ---------------------------------------------------------------------------


async def test_a_chat_request_is_one_trace_with_coordinator_agent_llm_and_tool_spans(
    make_traced, make_anthropic, claude
) -> None:
    traced = make_traced(delegate_to_accounts(make_anthropic, claude), accounts=accounts_model())

    await traced.service.chat("cust_001", SESSION, "What accounts do I have?")

    spans = traced.spans
    assert len({s.context.trace_id for s in spans}) == 1, "one trace per /chat request"
    (root,) = traced.of_kind("request")
    assert root.name == "chat.request" and root.parent is None

    turns = traced.of_kind("coordinator_turn")
    assert [t.attributes["bank.step"] for t in sorted(turns, key=lambda s: s.start_time)] == [1, 2]
    assert {parent_name(t, spans) for t in turns} == {"chat.request"}

    (agent_call,) = traced.of_kind("agent_call")
    assert agent_call.name == "agent.call accounts"
    assert agent_call.attributes["bank.agent"] == "accounts"
    assert parent_name(agent_call, spans) == "coordinator.turn"

    llm_by_agent = {}
    for span in traced.of_kind("llm_call"):
        llm_by_agent.setdefault(span.attributes["bank.agent"], []).append(span)
    assert len(llm_by_agent["coordinator"]) == 2  # delegation step, then the final answer
    assert len(llm_by_agent["accounts"]) == 2  # tool call, then the summary
    assert {parent_name(s, spans) for s in llm_by_agent["coordinator"]} == {"coordinator.turn"}
    assert {parent_name(s, spans) for s in llm_by_agent["accounts"]} == {"agent.call accounts"}

    (tool,) = traced.of_kind("tool_call")
    assert tool.name == "tool.call list_accounts"
    assert parent_name(tool, spans) == "agent.call accounts"
    assert tool.attributes["mcp.tool.name"] == "list_accounts"
    assert tool.attributes["mcp.server"] == "accounts"
    assert tool.attributes["bank.tool.ok"] is True
    assert json.loads(tool.attributes["bank.tool.arguments"]) == {}
    assert tool.end_time > tool.start_time


async def test_llm_spans_carry_model_tokens_cost_and_prompt_and_completion_events(
    make_traced, make_anthropic, claude
) -> None:
    traced = make_traced(delegate_to_accounts(make_anthropic, claude), accounts=accounts_model())

    await traced.service.chat("cust_001", SESSION, "What accounts do I have?")

    claude_call = next(s for s in traced.of_kind("llm_call") if s.attributes["bank.agent"] == "coordinator")
    attrs = claude_call.attributes
    assert attrs["gen_ai.request.model"] == "claude-sonnet-5-5"
    assert attrs["gen_ai.system"] == "anthropic"
    assert (attrs["gen_ai.usage.input_tokens"], attrs["gen_ai.usage.output_tokens"]) == (10, 5)
    assert attrs["bank.cost.usd"] == pytest.approx(10 * 2 / 1e6 + 5 * 10 / 1e6)
    events = {e.name: e.attributes for e in claude_call.events}
    assert "What accounts do I have?" in events["gen_ai.content.prompt"]["gen_ai.prompt"]
    assert "ask_accounts_agent" in events["gen_ai.content.completion"]["gen_ai.completion"]

    sub_calls = [s for s in traced.of_kind("llm_call") if s.attributes["bank.agent"] == "accounts"]
    for span in sub_calls:
        assert span.attributes["gen_ai.system"] == "openai"
        assert (span.attributes["gen_ai.usage.input_tokens"], span.attributes["gen_ai.usage.output_tokens"]) == (
            100,
            20,
        )
        assert span.attributes["bank.cost.usd"] == pytest.approx(100 * 1.25 / 1e6 + 20 * 10 / 1e6)
        names = {e.name for e in span.events}
        assert {"gen_ai.content.prompt", "gen_ai.content.completion"} <= names
    first, second = sorted(sub_calls, key=lambda s: s.start_time)
    assert (
        "list_accounts"
        in dict((e.name, e.attributes) for e in first.events)["gen_ai.content.completion"]["gen_ai.completion"]
    )
    assert "acc_001" in dict((e.name, e.attributes) for e in second.events)["gen_ai.content.prompt"]["gen_ai.prompt"]


async def test_no_raw_customer_or_session_id_appears_anywhere_on_the_trace(make_traced, make_anthropic, claude) -> None:
    traced = make_traced(
        delegate_to_accounts(make_anthropic, claude),
        accounts=accounts_model(tool="get_account_balance", arguments={"account_id": "acc_001_chk"}),
    )

    await traced.service.chat("cust_001", SESSION, "What is the balance on cust_001's checking account?")

    everything = json.dumps(
        [
            {"attributes": dict(s.attributes), "events": [(e.name, dict(e.attributes)) for e in s.events]}
            for s in traced.spans
        ],
        default=str,
    )
    assert "cust_001" not in everything
    assert SESSION not in everything
    root = traced.of_kind("request")[0]
    assert root.attributes["bank.customer"] == traced.telemetry.hash_id("cust_001")
    assert root.attributes["bank.session"] == traced.telemetry.hash_id(SESSION)
    # The tool arguments are kept, without any customer_id.
    (tool,) = traced.of_kind("tool_call")
    assert json.loads(tool.attributes["bank.tool.arguments"]) == {"account_id": "acc_001_chk"}


async def test_a_failed_tool_call_marks_its_span_and_the_metrics(make_traced, make_anthropic, claude) -> None:
    traced = make_traced(
        delegate_to_accounts(make_anthropic, claude),
        accounts=accounts_model(tool="get_account_balance", arguments={"account_id": "acc_999_nope"}),
    )

    await traced.service.chat("cust_001", SESSION, "Balance of acc_999_nope?")

    (tool,) = traced.of_kind("tool_call")
    assert tool.status.status_code == StatusCode.ERROR
    assert tool.attributes["bank.tool.ok"] is False
    assert tool.attributes["error.type"] == "tool_error"
    metrics = traced.telemetry.metrics.render().decode()
    assert 'bank_tool_calls_total{agent="accounts",outcome="error",tool="get_account_balance"} 1.0' in metrics


async def test_a_request_that_raises_ends_its_spans_with_an_error(make_traced, make_anthropic) -> None:
    traced = make_traced(make_anthropic(), accounts=accounts_model())  # Claude has no script: the call blows up

    with pytest.raises(AssertionError):
        await traced.service.chat("cust_001", SESSION, "hi")

    (root,) = traced.of_kind("request")
    assert root.status.status_code == StatusCode.ERROR
    (llm,) = traced.of_kind("llm_call")
    assert llm.status.status_code == StatusCode.ERROR
    assert 'bank_chat_requests_total{outcome="error"} 1.0' in traced.telemetry.metrics.render().decode()


async def test_pii_in_an_exception_is_kept_off_the_spans(make_traced, make_anthropic, claude) -> None:
    """Upstream errors can quote a customer's email or card back; spans keep neither the message nor a stack trace."""
    traced = make_traced(
        delegate_to_accounts(make_anthropic, claude),
        accounts=ScriptedModel([RuntimeError("quota exceeded for avery.sample@example.com card 4111 1111 1111 1111")]),
    )

    await traced.service.chat("cust_001", SESSION, "List my accounts")

    failed = [s for s in traced.of_kind("llm_call") if s.status.status_code == StatusCode.ERROR]
    assert failed, "the failing sub-agent model call should be an error span"
    everything = json.dumps(
        [
            {
                "status": s.status.description,
                "attributes": dict(s.attributes),
                "events": [dict(e.attributes) for e in s.events],
            }
            for s in traced.spans
        ],
        default=str,
    )
    assert "avery.sample@example.com" not in everything and "4111" not in everything
    assert failed[0].status.description == "ExceptionGroup"  # the type only, never the message
    (exception,) = [e for e in failed[0].events if e.name == "exception"]
    assert "exception.stacktrace" not in exception.attributes  # stack traces quote the raw message


async def test_the_chat_service_works_with_telemetry_off(make_chat_service, make_anthropic, claude) -> None:
    """No telemetry wired in at all (the default): no spans, nothing exported, same answer."""
    chat = make_chat_service(
        delegate_to_accounts(make_anthropic, claude),
        accounts=accounts_model(),
    )
    result = await chat.chat("cust_001", SESSION, "What accounts do I have?")
    assert result.answer == "You have three accounts."


# -- cost arithmetic ---------------------------------------------------------------------------


def test_cost_is_tokens_times_price_per_million_exactly() -> None:
    cost = PRICES.cost("claude-sonnet-5-5", 1_234_567, 89_012)
    assert cost is not None
    assert cost.input_usd == Decimal("2.469134")
    assert cost.output_usd == Decimal("0.89012")
    assert cost.total_usd == Decimal("3.359254")
    assert cost.total_nano_usd == 3_359_254_000


def test_a_dated_snapshot_uses_its_models_price_but_a_different_model_does_not() -> None:
    table = load_price_table()
    codex = table.lookup("gpt-5.1-codex")
    assert codex is not None
    assert table.lookup("gpt-5.1-codex-2025-11-13") == codex
    assert table.lookup("gpt-5.1-codex-mini") is None  # a different, cheaper model must not borrow the price
    assert table.cost("some-unknown-model", 10, 10) is None


def test_the_shipped_price_table_is_dated_and_prices_the_default_models() -> None:
    from bank_backend.config import DEFAULT_COORDINATOR_MODEL, DEFAULT_SUBAGENT_MODEL

    table = load_price_table()
    assert table.as_of and table.version.startswith(table.as_of)
    assert table.lookup(DEFAULT_COORDINATOR_MODEL) is not None
    assert table.lookup(DEFAULT_SUBAGENT_MODEL) is not None


async def test_an_unpriced_model_costs_zero_and_is_counted(make_traced, make_anthropic, claude, settings) -> None:
    traced = make_traced(delegate_to_accounts(make_anthropic, claude), accounts=accounts_model())
    traced.telemetry.prices = PriceTable("t", "2026-01-01", "USD", {})

    await traced.service.chat("cust_001", SESSION, "hi")

    metrics = traced.telemetry.metrics.render().decode()
    assert 'bank_llm_unpriced_calls_total{agent="coordinator",model="claude-sonnet-5-5"} 2.0' in metrics
    usage = await traced.telemetry.usage.for_customer("cust_001")
    assert usage[0].cost_usd == 0 and usage[0].unpriced_llm_calls == 4


# -- API: /metrics and /usage ------------------------------------------------------------------


def metric_samples(text: str) -> dict[tuple[str, frozenset], float]:
    from prometheus_client.parser import text_string_to_metric_families

    return {
        (sample.name, frozenset(sample.labels.items())): sample.value
        for family in text_string_to_metric_families(text)
        for sample in family.samples
    }


def client_for(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def test_metrics_endpoint_exposes_activity_tokens_and_cost_per_agent_and_model(
    make_traced, make_anthropic, claude, settings, token_for
) -> None:
    traced = make_traced(delegate_to_accounts(make_anthropic, claude), accounts=accounts_model())
    app = create_app(settings, chat_service=traced.service, telemetry=traced.telemetry)

    async with client_for(app) as client:
        headers = {"Authorization": f"Bearer {token_for('cust_001')}"}
        reply = await client.post("/chat", json={"session_id": SESSION, "message": "hi"}, headers=headers)
        assert reply.status_code == 200
        response = await client.get("/metrics")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    body = response.text
    assert 'bank_chat_requests_total{outcome="ok"} 1.0' in body
    assert 'bank_agent_calls_total{agent="accounts",outcome="ok"} 1.0' in body
    assert 'bank_tool_calls_total{agent="accounts",outcome="ok",tool="list_accounts"} 1.0' in body
    assert 'bank_llm_calls_total{agent="coordinator",model="claude-sonnet-5-5",outcome="ok"} 2.0' in body
    assert "bank_chat_request_duration_seconds_bucket" in body
    assert "bank_tool_call_duration_seconds_count" in body
    samples = metric_samples(body)
    labels = {"agent": "coordinator", "model": "claude-sonnet-5-5"}
    assert samples["bank_llm_tokens_total", frozenset({**labels, "direction": "input"}.items())] == 20
    assert samples["bank_llm_tokens_total", frozenset({**labels, "direction": "output"}.items())] == 10
    expected_cost = 2 * (10 * 2 / 1e6 + 5 * 10 / 1e6)
    assert samples["bank_llm_cost_usd_total", frozenset(labels.items())] == pytest.approx(expected_cost)
    assert not any("session" in dict(k[1]) or "customer" in dict(k[1]) for k in samples)
    assert (
        'bank_authorization_decisions_total{agent="coordinator",decision="delegation_allowed",outcome="allowed"}'
        in body
    )
    assert "cust_001" not in body and SESSION not in body


async def test_usage_returns_tokens_and_cost_per_own_session(
    make_traced, make_anthropic, claude, settings, token_for
) -> None:
    traced = make_traced(
        make_anthropic(
            claude.call(claude.tool_use("tu_1", "ask_accounts_agent", request="List my accounts.")),
            claude.final("You have three accounts."),
        ),
        accounts=accounts_model(),
    )
    app = create_app(settings, chat_service=traced.service, telemetry=traced.telemetry)
    async with client_for(app) as client:
        headers = {"Authorization": f"Bearer {token_for('cust_001')}"}
        await client.post("/chat", json={"session_id": SESSION, "message": "hi"}, headers=headers)
        response = await client.get("/usage", headers=headers)

    assert response.status_code == 200
    body = response.json()
    assert body["pricing"] == {"version": "test", "as_of": "2026-01-01", "currency": "USD"}
    (session,) = body["sessions"]
    claude_cost = 2 * (10 * 2 + 5 * 10) / 1e6
    codex_cost = 2 * (100 * 1.25 + 20 * 10) / 1e6
    assert session["session_id"] == SESSION
    assert session["llm_calls"] == 4
    assert session["input_tokens"] == 2 * 10 + 2 * 100
    assert session["output_tokens"] == 2 * 5 + 2 * 20
    assert session["total_tokens"] == session["input_tokens"] + session["output_tokens"]
    assert session["cost_usd"] == pytest.approx(claude_cost + codex_cost)
    by_agent = {row["agent"]: row for row in session["by_agent_model"]}
    assert by_agent["coordinator"]["model"] == "claude-sonnet-5-5"
    assert by_agent["coordinator"]["cost_usd"] == pytest.approx(claude_cost)
    assert by_agent["accounts"]["cost_usd"] == pytest.approx(codex_cost)
    assert body["total"]["cost_usd"] == pytest.approx(claude_cost + codex_cost)


async def test_usage_only_shows_the_signed_in_customers_own_sessions(
    make_traced, make_anthropic, claude, settings, token_for
) -> None:
    script = [
        claude.call(claude.tool_use("tu_1", "ask_accounts_agent", request="List my accounts.")),
        claude.final("ok"),
    ]
    traced = make_traced(
        make_anthropic(*script, *script, claude.final("only claude")),
        accounts=ScriptedModel(
            [
                [function_call("list_accounts", {}, call_id="c1")],
                [assistant_message("a")],
                [function_call("list_accounts", {}, call_id="c2")],
                [assistant_message("b")],
            ],
            default_usage=SUBAGENT_USAGE,
        ),
    )
    app = create_app(settings, chat_service=traced.service, telemetry=traced.telemetry)
    avery = {"Authorization": f"Bearer {token_for('cust_001')}"}
    jordan = {"Authorization": f"Bearer {token_for('cust_002')}"}

    async with client_for(app) as client:
        await client.post("/chat", json={"session_id": "session-avery", "message": "hi"}, headers=avery)
        await client.post("/chat", json={"session_id": "session-jordan", "message": "hi"}, headers=jordan)
        await client.post("/chat", json={"session_id": "session-avery2", "message": "hi"}, headers=avery)

        mine = (await client.get("/usage", headers=avery)).json()
        theirs = (await client.get("/usage", headers=jordan)).json()
        asked_for_theirs = await client.get("/usage", params={"session_id": "session-jordan"}, headers=avery)
        asked_for_own = await client.get("/usage", params={"session_id": "session-avery"}, headers=avery)
        anonymous = await client.get("/usage")
        bad_token = await client.get("/usage", headers={"Authorization": "Bearer nope"})
        bad_filter = await client.get("/usage", params={"session_id": "x"}, headers=avery)

    assert [s["session_id"] for s in mine["sessions"]] == ["session-avery", "session-avery2"]
    assert [s["session_id"] for s in theirs["sessions"]] == ["session-jordan"]
    assert mine["total"]["llm_calls"] == sum(s["llm_calls"] for s in mine["sessions"])
    assert asked_for_theirs.status_code == 404  # indistinguishable from a session that does not exist
    assert "jordan" not in asked_for_theirs.text
    assert [s["session_id"] for s in asked_for_own.json()["sessions"]] == ["session-avery"]
    assert anonymous.status_code == 401
    assert bad_token.status_code == 401
    assert bad_filter.status_code == 422


async def test_usage_is_not_written_for_a_session_that_belongs_to_someone_else(
    make_traced, make_anthropic, claude, settings, token_for
) -> None:
    traced = make_traced(make_anthropic(claude.final("hello")), accounts=accounts_model())
    await traced.service.chat("cust_001", SESSION, "hi")
    # cust_002 attempts to use cust_001's session: the chat is refused and nothing is attributed to either.
    from bank_backend.session_store import SessionAccessError

    with pytest.raises(SessionAccessError):
        await traced.service.chat("cust_002", SESSION, "hi")

    assert await traced.telemetry.usage.for_customer("cust_002") == []
    assert [s.session_id for s in await traced.telemetry.usage.for_customer("cust_001")] == [SESSION]


async def test_a_usage_store_outage_does_not_fail_the_chat(make_traced, make_anthropic, claude) -> None:
    traced = make_traced(make_anthropic(claude.final("hello")), accounts=accounts_model())

    async def broken(*_args, **_kwargs):
        raise ConnectionError("redis is down")

    traced.telemetry.usage.add = broken
    result = await traced.service.chat("cust_001", SESSION, "hi")
    assert result.answer == "hello"


def test_traces_are_exported_only_when_telemetry_is_enabled(settings, monkeypatch) -> None:
    from dataclasses import replace

    from bank_backend.telemetry import build_telemetry

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:1")  # never contacted by this test
    assert build_telemetry(settings).recording is False
    enabled = build_telemetry(replace(settings, telemetry_enabled=True))
    assert enabled.recording is True
    assert enabled.hash_id("cust_001") != build_telemetry(replace(settings, jwt_secret="other-secret")).hash_id(
        "cust_001"
    )


async def test_a_card_number_in_the_customer_message_is_masked_on_every_span(
    make_traced, make_anthropic, claude
) -> None:
    traced = make_traced(delegate_to_accounts(make_anthropic, claude), accounts=accounts_model())

    await traced.service.chat("cust_001", SESSION, "my card is 4111 1111 1111 1111, list my accounts")

    everything = json.dumps(
        [
            {"attributes": dict(s.attributes), "events": [(e.name, dict(e.attributes)) for e in s.events]}
            for s in traced.spans
        ],
        default=str,
    )
    assert "4111" not in everything
    assert "[REDACTED:CARD]" in traced.of_kind("request")[0].attributes["langfuse.observation.input"]
