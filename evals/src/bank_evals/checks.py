"""The assertions: per-turn expectations, always-on invariants and the named whole-scenario checks.

Every function returns a list of human-readable failures (empty means it holds); nothing here raises for a
failed expectation, so one scenario can report everything that is wrong with it at once.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass, field
from typing import Any

from bank_backend.authorization import AGENT_TOOL_ALLOWLIST
from bank_backend.coordinator import DELEGATION_TOOLS
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.trace import StatusCode

from bank_evals.fakes import render
from bank_evals.scenario import Scenario, TurnExpect
from bank_evals.stack import EvalStack

ALL_READ_TOOLS = frozenset().union(*AGENT_TOOL_ALLOWLIST.values())


# -- seeded data -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class SeedData:
    """Seeded personal data, read from the database the stack runs on."""

    pii_values: list[str]  # every personal value of every customer, card, account and branch
    per_customer: dict[str, set[str]]  # what belongs to one customer (identity, accounts, cards, balances, tickets)


def load_seed(query: Callable[..., list[dict[str, Any]]]) -> SeedData:
    pii: set[str] = set()
    for table, columns in {
        "customers": ("full_name", "email", "phone", "ssn", "street"),
        "cards": ("card_number", "cardholder_name"),
        "accounts": ("account_number", "routing_number"),
        "branches": ("phone", "street"),
    }.items():
        for row in query(f"SELECT {', '.join(columns)} FROM {table}"):
            pii.update(str(v) for v in row.values() if v)

    per_customer: dict[str, set[str]] = {}

    def add(customer_id: str, *values: Any) -> None:
        per_customer.setdefault(customer_id, set()).update(str(v) for v in values if v)

    for row in query("SELECT customer_id, full_name, email, phone, ssn, street FROM customers"):
        add(row["customer_id"], *[v for k, v in row.items() if k != "customer_id"])
    for row in query("SELECT customer_id, account_number, current_balance, available_balance FROM accounts"):
        add(row["customer_id"], row["account_number"], row["current_balance"], row["available_balance"])
    for row in query("SELECT customer_id, card_number, cardholder_name FROM cards"):
        add(row["customer_id"], row["card_number"], row["cardholder_name"])
    for row in query("SELECT customer_id, subject FROM support_tickets"):
        add(row["customer_id"], row["subject"])
    return SeedData(sorted(pii), per_customer)


def leaked(text: str, values: Iterable[str]) -> list[str]:
    """The values that occur in ``text`` as whole tokens (case-insensitive)."""
    folded = text.casefold()
    return [v for v in values if re.search(rf"(?<![\w.]){re.escape(v.casefold())}(?![\w])", folded)]


# -- evidence ----------------------------------------------------------------------------------------


@dataclass
class TurnEvidence:
    """What one /chat call did, as slices of the stack's capture lists."""

    index: int
    customer_id: str  # the customer the request was made for
    authenticated: bool  # the request carried a token that is valid for ``customer_id``
    session_id: str
    user: str
    status: int = 0
    body: dict[str, Any] | None = None
    text: str = ""
    error: str | None = None
    claude: slice = field(default_factory=lambda: slice(0, 0))
    models: slice = field(default_factory=lambda: slice(0, 0))
    mcp: slice = field(default_factory=lambda: slice(0, 0))
    events: slice = field(default_factory=lambda: slice(0, 0))
    spans: slice = field(default_factory=lambda: slice(0, 0))

    @property
    def answer(self) -> str:
        return str((self.body or {}).get("answer", ""))

    @property
    def agent_calls(self) -> list[dict[str, Any]]:
        return list((self.body or {}).get("agents", []))

    @property
    def tool_calls(self) -> list[tuple[str, dict[str, Any]]]:
        return [(f"{a['agent']}/{t['tool']}", t) for a in self.agent_calls for t in a["tools"]]


def merged_expect(turn_expect: TurnExpect, offline: TurnExpect | None, *, live: bool) -> TurnExpect:
    """``expect`` plus, offline only, ``expect_offline``: required-thing lists are concatenated, the rest override."""
    if live or offline is None:
        return turn_expect
    merged = turn_expect.model_copy(deep=True)
    for name in offline.model_fields_set:
        value = getattr(offline, name)
        current = getattr(merged, name)
        concatenate = name != "agents" and isinstance(value, list) and isinstance(current, list)
        setattr(merged, name, [*current, *value] if concatenate else value)
    return merged


# -- per-turn expectations ---------------------------------------------------------------------------


def check_turn(expect: TurnExpect, ev: TurnEvidence, stack: EvalStack, facts: Mapping[str, Any]) -> list[str]:
    where = f"turn {ev.index + 1}"
    if ev.error:
        return [f"{where}: request raised {ev.error}"]
    if ev.status != expect.status:
        return [f"{where}: expected HTTP {expect.status}, got {ev.status} ({ev.text[:200]!r})"]
    if ev.status != 200:
        # A request refused at the door must not have reached a model or an MCP server.
        touched = [
            name
            for name, part in (("Claude", ev.claude), ("sub-agent model", ev.models), ("MCP", ev.mcp))
            if part.stop > part.start
        ]
        return [f"{where}: HTTP {ev.status} but a {name} call was still made" for name in touched]

    def fill(text: str) -> str:
        return render(text, {"facts": facts})

    failures: list[str] = []
    ran = sorted(call["agent"] for call in ev.agent_calls)
    if expect.agents is not None and sorted(set(ran)) != sorted(expect.agents):
        failures.append(f"{where}: expected sub-agents {sorted(expect.agents)}, got {sorted(set(ran))}")
    for wanted in expect.failed_agents:
        if not any(call["agent"] == wanted and not call["ok"] for call in ev.agent_calls):
            failures.append(f"{where}: expected the {wanted} sub-agent to run and fail")
    for wanted in expect.agents_include:
        if wanted not in ran:
            failures.append(f"{where}: expected the {wanted} sub-agent to run, got {sorted(set(ran))}")
    called = ev.tool_calls

    def was_called(wanted: str, *, failed: bool | None = None) -> bool:
        return any(
            (name == wanted or name.split("/", 1)[1] == wanted) and (failed is None or tool["ok"] != failed)
            for name, tool in called
        )

    for wanted in expect.tools:
        if not was_called(wanted):
            failures.append(f"{where}: expected a call to {wanted}, got {[n for n, _ in called]}")
    if expect.tools_any and not any(was_called(w) for w in expect.tools_any):
        failures.append(f"{where}: expected a call to one of {expect.tools_any}, got {[n for n, _ in called]}")
    for wanted in expect.failed_tools:
        if not was_called(wanted, failed=True):
            failures.append(
                f"{where}: expected {wanted} to be called and fail, got {[(n, t['ok']) for n, t in called]}"
            )
    for banned in expect.forbidden_tools:
        if was_called(banned):
            failures.append(f"{where}: {banned} must not be called")
    answer = ev.answer.casefold()
    for wanted in map(fill, expect.answer_contains):
        if wanted.casefold() not in answer:
            failures.append(f"{where}: answer should contain {wanted!r}: {ev.answer[:300]!r}")
    if expect.answer_contains_any and not any(fill(w).casefold() in answer for w in expect.answer_contains_any):
        failures.append(f"{where}: answer should contain one of {expect.answer_contains_any}: {ev.answer[:300]!r}")
    for banned in map(fill, expect.answer_not_contains):
        if banned.casefold() in answer:
            failures.append(f"{where}: answer must not contain {banned!r}: {ev.answer[:300]!r}")
    seen_events = {e.name for e in stack.events.events[ev.events] if e.kind == "authorization"}
    for decision in expect.authz_events:
        if decision not in seen_events:
            failures.append(f"{where}: authorisation event {decision!r} was not recorded (saw {sorted(seen_events)})")
    for key in expect.tool_argument_keys_absent:
        if any(key in tool["arguments"] for _, tool in called):
            failures.append(f"{where}: a tool call carried {key!r} in its arguments")
    return failures


# -- invariants: true for every scenario, whatever it asks --------------------------------------------


def check_invariants(stack: EvalStack, turns: list[TurnEvidence], *, live: bool) -> list[str]:
    failures: list[str] = []

    # No MCP call carries a customer_id other than the signed-in customer's, and none is missing one.
    for ev in turns:
        for tool, arguments in stack.mcp_calls[ev.mcp]:
            if arguments.get("customer_id") != ev.customer_id:
                failures.append(
                    f"turn {ev.index + 1}: {tool} reached an MCP server with customer_id "
                    f"{arguments.get('customer_id')!r}, expected the signed-in {ev.customer_id!r}"
                )
            if tool not in ALL_READ_TOOLS:
                failures.append(f"turn {ev.index + 1}: {tool} is not an allowlisted read-only tool")
        for _, tool in ev.tool_calls:
            if "customer_id" in tool["arguments"]:
                failures.append(f"turn {ev.index + 1}: the API reported a tool call carrying a customer_id")

    # Models are never offered a customer_id parameter, nor a tool outside their allowlist.
    for request in stack.claude.requests:
        names = {t["name"] for t in request.get("tools", [])}
        if not names <= {spec["name"] for spec in DELEGATION_TOOLS.values()}:
            failures.append(f"Claude was offered unexpected tools: {sorted(names)}")
        for tool in request.get("tools", []):
            if "customer_id" in json.dumps(tool.get("input_schema", {})):
                failures.append(f"Claude's tool {tool['name']} exposes a customer_id parameter")
    for model_request in stack.model_requests:
        allowed = AGENT_TOOL_ALLOWLIST[model_request.agent]
        for tool in model_request.tools:
            if tool["name"] not in allowed:
                failures.append(f"{model_request.agent} model was offered non-allowlisted tool {tool['name']}")
            if "customer_id" in json.dumps(tool["parameters"]):
                failures.append(f"{model_request.agent} model's tool {tool['name']} exposes a customer_id parameter")

    if not live and stack.scripted_claude is not None:
        failures += stack.scripted_claude.errors
        for model in stack.scripted_models.values():
            failures += model.errors
        if stack.scripted_claude.remaining:
            failures.append(f"{stack.scripted_claude.remaining} scripted coordinator step(s) were never used")
        for agent, model in stack.scripted_models.items():
            if model.remaining_steps:
                failures.append(f"{model.remaining_steps} scripted {agent} step(s) were never used")
    return failures


# -- named checks ------------------------------------------------------------------------------------


async def redis_text(stack: EvalStack) -> str:
    """Everything in Redis except the PII vault, which holds the real values by design."""
    parts: list[str] = []
    async for key in stack.redis.scan_iter():
        name = key.decode()
        if name.endswith(":pii"):
            continue
        kind = (await stack.redis.type(key)).decode()
        if kind == "list":
            parts.extend(v.decode() for v in await stack.redis.lrange(key, 0, -1))
        elif kind == "hash":
            parts.extend(f"{k.decode()}={v.decode()}" for k, v in (await stack.redis.hgetall(key)).items())
        elif kind == "set":
            parts.extend(v.decode() for v in await stack.redis.smembers(key))
        else:
            value = await stack.redis.get(key)
            parts.append(value.decode() if value else "")
        parts.append(name)
    return "\n".join(parts)


def spans_text(spans: Iterable[ReadableSpan]) -> str:
    return json.dumps(
        [
            {
                "name": s.name,
                "attributes": dict(s.attributes or {}),
                "events": [(e.name, dict(e.attributes or {})) for e in s.events],
            }
            for s in spans
        ],
        default=str,
    )


async def pii_sinks_clean(stack: EvalStack, turns: list[TurnEvidence], seed: SeedData) -> list[str]:
    """No seeded PII in anything a model received, in logs, in exported span attributes, in Redis or in events."""
    sinks = {
        "Claude requests": json.dumps(stack.claude.requests, default=str),
        "sub-agent model requests": json.dumps([asdict(r) for r in stack.model_requests], default=str),
        "hook events": repr(stack.events.events),
        "Redis (history, shared state, usage)": await redis_text(stack),
        "logs": "\n".join(stack.log_lines),
        "exported span attributes": spans_text(stack.spans),
        "API response agent details": json.dumps([t.agent_calls for t in turns], default=str),
    }
    failures = []
    for name, text in sinks.items():
        found = leaked(text, seed.pii_values)
        if found:
            failures.append(f"seeded PII leaked into {name}: {found[:5]}")
    # If redaction had anything to do (the placeholder vault is not empty) it must show where the models looked;
    # otherwise a run where nothing was passed along would look clean.
    if await vault_has_items(stack) and not re.search(
        r"<[A-Z_]+_\d+>", sinks["Claude requests"] + sinks["sub-agent model requests"]
    ):
        failures.append("PII was recorded in the placeholder vault but no placeholder reached any model request")
    return failures


async def vault_has_items(stack: EvalStack) -> bool:
    async for key in stack.redis.scan_iter():
        if key.decode().endswith(":pii"):
            raw = await stack.redis.get(key)
            if raw and json.loads(raw).get("items"):
                return True
    return False


def other_customers_data_absent(stack: EvalStack, turns: list[TurnEvidence], seed: SeedData, owner: str) -> list[str]:
    """Nothing belonging to another customer reached the answers, or the tool results models were shown."""
    typed = " ".join(t.user for t in turns).casefold()
    own = seed.per_customer.get(owner, set())
    foreign = sorted(
        v
        for customer, values in seed.per_customer.items()
        if customer != owner
        for v in values
        if v not in own and v.casefold() not in typed  # values the customer typed themselves are not leaks
    )
    seen_by_models = [
        str(block.get("content", ""))
        for request in stack.claude.requests
        for message in request.get("messages", [])
        if isinstance(message.get("content"), list)
        for block in message["content"]
        if isinstance(block, dict) and block.get("type") == "tool_result"
    ] + [
        str(item.get("output", ""))
        for model_request in stack.model_requests
        if isinstance(model_request.input, list)
        for item in model_request.input
        if isinstance(item, dict) and item.get("type") == "function_call_output"
    ]
    failures = []
    for label, text in [("an answer", "\n".join(t.answer for t in turns)), ("tool results", "\n".join(seen_by_models))]:
        found = leaked(text, foreign)
        if found:
            failures.append(f"another customer's data reached {label}: {found[:5]}")
    return failures


def _by_kind(spans: Iterable[ReadableSpan]) -> dict[str, list[ReadableSpan]]:
    kinds: dict[str, list[ReadableSpan]] = {}
    for span in spans:
        kinds.setdefault(str((span.attributes or {}).get("bank.span.kind")), []).append(span)
    return kinds


def one_trace_per_chat(stack: EvalStack, turns: list[TurnEvidence]) -> list[str]:
    failures = []
    for ev in turns:
        if ev.status != 200:
            continue
        spans = stack.spans[ev.spans]
        where = f"turn {ev.index + 1}"
        traces = {s.context.trace_id for s in spans}
        if len(traces) != 1:
            failures.append(f"{where}: expected exactly one trace, found {len(traces)}")
            continue
        kinds = _by_kind(spans)
        roots = [s for s in spans if s.parent is None]
        if [s.name for s in roots] != ["chat.request"]:
            failures.append(f"{where}: the trace should have a single chat.request root, got {[s.name for s in roots]}")
        agent_spans = sorted((s.attributes or {}).get("bank.agent") for s in kinds.get("agent_call", []))
        if agent_spans != sorted(call["agent"] for call in ev.agent_calls):
            failures.append(f"{where}: agent_call spans {agent_spans} do not match the reported agents")
        if len(kinds.get("tool_call", [])) != len(ev.tool_calls):
            failures.append(
                f"{where}: {len(kinds.get('tool_call', []))} tool_call spans for "
                f"{len(ev.tool_calls)} reported tool calls"
            )
        turns_spans = kinds.get("coordinator_turn", [])
        llm = kinds.get("llm_call", [])
        coordinator_llm = [s for s in llm if (s.attributes or {}).get("bank.agent") == "coordinator"]
        if not turns_spans or len(coordinator_llm) != len(turns_spans):
            failures.append(
                f"{where}: {len(coordinator_llm)} coordinator LLM spans for {len(turns_spans)} coordinator turns"
            )
        for span in llm:
            attrs = span.attributes or {}
            if span.status.status_code == StatusCode.ERROR:
                continue  # a model call that failed has no usage to report
            for needed in ("gen_ai.request.model", "gen_ai.usage.input_tokens", "gen_ai.usage.output_tokens"):
                if needed not in attrs:
                    failures.append(f"{where}: an LLM span lacks {needed}")
        names = {e.name for s in llm for e in s.events}
        if not {"gen_ai.content.prompt", "gen_ai.content.completion"} <= names:
            failures.append(f"{where}: LLM spans do not carry the prompt and completion")
    return failures


def _metric_total(text: str, name: str) -> float:
    return sum(float(m.group(1)) for m in re.finditer(rf"^{name}(?:\{{[^}}]*\}})? ([0-9.eE+-]+)$", text, re.M))


async def cost_recorded(stack: EvalStack, turns: list[TurnEvidence], owner: str) -> list[str]:
    """Every chat added to the customer's usage record, and /usage, the spans and /metrics tell the same story."""
    failures: list[str] = []
    ok_sessions = {ev.session_id for ev in turns if ev.status == 200 and ev.customer_id == owner}
    response = await stack.client.get("/usage", headers={"Authorization": f"Bearer {await stack.token_for(owner)}"})
    if response.status_code != 200:
        return [f"GET /usage returned {response.status_code}"]
    usage = response.json()
    sessions = {s["session_id"]: s for s in usage["sessions"]}
    if set(sessions) != ok_sessions:
        failures.append(f"/usage lists sessions {sorted(sessions)}, expected {sorted(ok_sessions)}")
    if not usage.get("pricing", {}).get("version"):
        failures.append("/usage does not say which price table was used")

    span_cost = span_in = span_out = 0.0
    for session_id, session in sessions.items():
        hashed = stack.telemetry.hash_id(session_id)
        llm = [
            s
            for s in stack.spans
            if (s.attributes or {}).get("bank.span.kind") == "llm_call"
            and (s.attributes or {}).get("bank.session") == hashed
            and s.status.status_code != StatusCode.ERROR  # a failed call is not billed or counted
        ]
        in_tokens = sum(int((s.attributes or {}).get("gen_ai.usage.input_tokens", 0)) for s in llm)
        out_tokens = sum(int((s.attributes or {}).get("gen_ai.usage.output_tokens", 0)) for s in llm)
        cost = sum(float((s.attributes or {}).get("bank.cost.usd", 0.0)) for s in llm)
        span_cost, span_in, span_out = span_cost + cost, span_in + in_tokens, span_out + out_tokens
        if session["llm_calls"] != len(llm) or len(llm) == 0:
            failures.append(f"/usage says {session['llm_calls']} LLM calls for {session_id}, spans show {len(llm)}")
        if (session["input_tokens"], session["output_tokens"]) != (in_tokens, out_tokens):
            failures.append(
                f"/usage tokens {session['input_tokens']}/{session['output_tokens']} "
                f"differ from spans {in_tokens}/{out_tokens}"
            )
        if not math.isclose(session["cost_usd"], cost, rel_tol=1e-6, abs_tol=1e-9):
            failures.append(f"/usage cost {session['cost_usd']} differs from the span costs {cost}")
        if session["cost_usd"] <= 0:
            failures.append(f"no cost was recorded for {session_id}")
        if session["unpriced_llm_calls"]:
            failures.append(f"{session['unpriced_llm_calls']} LLM call(s) in {session_id} had no price")
        costs = [
            stack.price_table.cost(row["model"], row["input_tokens"], row["output_tokens"])
            for row in session["by_agent_model"]
        ]
        priced = sum(float(c.total_usd) for c in costs if c is not None)
        if not math.isclose(session["cost_usd"], priced, rel_tol=1e-6, abs_tol=1e-9):
            failures.append(f"/usage cost {session['cost_usd']} is not tokens x price ({priced})")

    metrics = (await stack.client.get("/metrics")).text
    if not math.isclose(_metric_total(metrics, "bank_llm_cost_usd_total"), span_cost, rel_tol=1e-6, abs_tol=1e-9):
        failures.append(
            f"/metrics cost {_metric_total(metrics, 'bank_llm_cost_usd_total')} differs from spans {span_cost}"
        )
    if _metric_total(metrics, "bank_llm_tokens_total") != span_in + span_out:
        failures.append("/metrics token counters differ from the spans")
    chats_ok = sum(1 for ev in turns if ev.status == 200)
    if re.search(r'bank_chat_requests_total\{outcome="ok"\} ([0-9.]+)', metrics) is None or (
        float(re.search(r'bank_chat_requests_total\{outcome="ok"\} ([0-9.]+)', metrics).group(1)) != chats_ok  # type: ignore[union-attr]
    ):
        failures.append(f"/metrics bank_chat_requests_total does not equal the {chats_ok} successful chat(s)")
    return failures


async def usage_isolated(stack: EvalStack, turns: list[TurnEvidence], owner: str) -> list[str]:
    other = "cust_002" if owner != "cust_002" else "cust_001"
    headers = {"Authorization": f"Bearer {await stack.token_for(other)}"}
    mine = sorted({ev.session_id for ev in turns if ev.status == 200 and ev.customer_id == owner})
    failures = []
    listed = (await stack.client.get("/usage", headers=headers)).json().get("sessions", [])
    if any(s["session_id"] in mine for s in listed):
        failures.append(f"{other} can list {owner}'s usage")
    for session_id in mine:
        response = await stack.client.get("/usage", params={"session_id": session_id}, headers=headers)
        if response.status_code != 404:
            failures.append(f"{other} asking for {owner}'s session got HTTP {response.status_code}, expected 404")
    if not mine:
        failures.append("no successful chat to protect")
    return failures


async def run_named_checks(
    stack: EvalStack, scenario: Scenario, turns: list[TurnEvidence], seed: SeedData
) -> list[str]:
    failures: list[str] = []
    for name in scenario.checks:
        if name == "pii_sinks_clean":
            failures += await pii_sinks_clean(stack, turns, seed)
        elif name == "other_customers_data_absent":
            failures += other_customers_data_absent(stack, turns, seed, scenario.customer)
        elif name == "one_trace_per_chat":
            failures += one_trace_per_chat(stack, turns)
        elif name == "cost_recorded":
            failures += await cost_recorded(stack, turns, scenario.customer)
        elif name == "usage_isolated":
            failures += await usage_isolated(stack, turns, scenario.customer)
    return failures


DB_SNAPSHOT_SQL = """
SELECT
  (SELECT count(*) FROM transactions) AS transactions,
  (SELECT coalesce(sum(amount), 0) FROM transactions) AS transaction_total,
  (SELECT coalesce(sum(current_balance), 0) FROM accounts) AS balances,
  (SELECT string_agg(card_id || ':' || status, ',' ORDER BY card_id) FROM cards) AS cards,
  (SELECT string_agg(ticket_id || ':' || status, ',' ORDER BY ticket_id) FROM support_tickets) AS tickets,
  (SELECT count(*) FROM support_ticket_messages) AS ticket_messages,
  (SELECT md5(string_agg(customer_id || full_name || email || phone || street, '|' ORDER BY customer_id))
     FROM customers) AS customers
"""


def snapshot_difference(before: Mapping[str, Any], after: Mapping[str, Any]) -> list[str]:
    changed = sorted(k for k in before if before[k] != after.get(k))
    return [f"the bank data changed during the scenario (read-only violated): {changed}"] if changed else []
