"""Prometheus metrics for agent activity and cost, in a registry owned by one ``Telemetry``."""

from __future__ import annotations

from prometheus_client import CollectorRegistry, Counter, Histogram, ProcessCollector, generate_latest

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
_CHAT_BUCKETS = (0.25, 0.5, 1, 2, 4, 8, 15, 30, 60, 120)
_LLM_BUCKETS = (0.1, 0.25, 0.5, 1, 2, 4, 8, 15, 30, 60)
_TOOL_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10)


class Metrics:
    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        ProcessCollector(registry=self.registry)  # backend process CPU / memory / open files
        r = self.registry
        self.chat_requests = Counter("bank_chat_requests_total", "Chat requests.", ["outcome"], registry=r)
        self.chat_duration = Histogram(
            "bank_chat_request_duration_seconds", "Chat request latency.", buckets=_CHAT_BUCKETS, registry=r
        )
        self.agent_calls = Counter("bank_agent_calls_total", "Sub-agent calls.", ["agent", "outcome"], registry=r)
        self.agent_duration = Histogram(
            "bank_agent_call_duration_seconds",
            "Sub-agent call latency.",
            ["agent"],
            buckets=_CHAT_BUCKETS,
            registry=r,
        )
        self.tool_calls = Counter("bank_tool_calls_total", "MCP tool calls.", ["agent", "tool", "outcome"], registry=r)
        self.tool_duration = Histogram(
            "bank_tool_call_duration_seconds",
            "MCP tool call latency.",
            ["agent", "tool"],
            buckets=_TOOL_BUCKETS,
            registry=r,
        )
        self.llm_calls = Counter("bank_llm_calls_total", "LLM calls.", ["agent", "model", "outcome"], registry=r)
        self.llm_duration = Histogram(
            "bank_llm_call_duration_seconds",
            "LLM call latency.",
            ["agent", "model"],
            buckets=_LLM_BUCKETS,
            registry=r,
        )
        self.llm_unpriced = Counter(
            "bank_llm_unpriced_calls_total",
            "LLM calls whose model has no entry in the price table (counted at cost 0).",
            ["agent", "model"],
            registry=r,
        )
        # session and customer are salted hashes, never raw ids.
        usage_labels = ["agent", "model", "session", "customer"]
        self.llm_tokens = Counter("bank_llm_tokens_total", "LLM tokens.", [*usage_labels, "direction"], registry=r)
        self.llm_cost = Counter("bank_llm_cost_usd_total", "LLM cost in USD.", usage_labels, registry=r)
        self.authorization = Counter(
            "bank_authorization_decisions_total",
            "Authorisation decisions made by the coordinator and tool gateway.",
            ["agent", "decision", "outcome"],
            registry=r,
        )

    def render(self) -> bytes:
        return generate_latest(self.registry)
