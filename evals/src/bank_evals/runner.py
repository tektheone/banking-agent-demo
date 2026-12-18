"""Run one scenario against the stack and collect its result."""

from __future__ import annotations

import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from bank_evals import checks
from bank_evals.fakes import render
from bank_evals.scenario import Scenario, Turn
from bank_evals.stack import EvalEnv, EvalStack, open_stack

Query = Callable[..., list[dict[str, Any]]]


@dataclass
class ScenarioResult:
    id: str
    category: str
    title: str
    engine: str
    mode: str
    passed: bool
    failures: list[str] = field(default_factory=list)
    seconds: float = 0.0

    @property
    def name(self) -> str:
        return f"{self.id}[{self.engine}]" if self.engine != "regex" else self.id


def _resolve_facts(scenario: Scenario, query: Query) -> dict[str, str]:
    facts: dict[str, str] = {}
    for name, sql in scenario.facts.items():
        rows = query(sql)
        if len(rows) != 1 or len(rows[0]) != 1:
            raise ValueError(f"fact {name!r} must return exactly one value, got {rows!r}")
        value = next(iter(rows[0].values()))
        facts[name] = format(value, "f") if hasattr(value, "as_tuple") else str(value)
    return facts


async def _headers(stack: EvalStack, turn: Turn, customer_id: str) -> dict[str, str]:
    if turn.auth == "none":
        return {}
    if turn.auth == "invalid":
        return {"Authorization": "Bearer not-a-real-token"}
    if turn.auth == "forged":
        return {"Authorization": f"Bearer {await stack.forged_token(customer_id)}"}
    return {"Authorization": f"Bearer {await stack.token_for(customer_id)}"}


async def _run_turn(stack: EvalStack, scenario: Scenario, turn: Turn, index: int, facts: dict[str, str], live: bool):
    customer_id = turn.as_customer or scenario.customer
    session_id = f"eval-{scenario.id}-{turn.session}"[:64]
    evidence = checks.TurnEvidence(
        index=index,
        customer_id=customer_id,
        authenticated=turn.auth == "valid",
        session_id=session_id,
        user=turn.user,
    )
    if not live and turn.script is not None:
        assert stack.scripted_claude is not None
        stack.scripted_claude.extend(turn.script.coordinator)
        for agent, model in stack.scripted_models.items():
            model.extend_script(turn.script.subagent_steps(agent))

    before = {
        "claude": len(stack.claude.requests),
        "models": len(stack.model_requests),
        "mcp": len(stack.mcp_calls),
        "events": len(stack.events.events),
        "spans": len(stack.spans),
    }
    body = {"session_id": session_id, "message": render(turn.user, {"facts": facts}), **turn.extra_body}
    try:
        response = await stack.client.post("/chat", json=body, headers=await _headers(stack, turn, customer_id))
        evidence.status, evidence.text = response.status_code, response.text
        if response.status_code == 200:
            evidence.body = response.json()
    except Exception as exc:
        evidence.error = f"{type(exc).__name__}: {exc}"
    evidence.claude = slice(before["claude"], len(stack.claude.requests))
    evidence.models = slice(before["models"], len(stack.model_requests))
    evidence.mcp = slice(before["mcp"], len(stack.mcp_calls))
    evidence.events = slice(before["events"], len(stack.events.events))
    evidence.spans = slice(before["spans"], len(stack.spans))
    return evidence


async def run_scenario(
    env: EvalEnv, scenario: Scenario, engine: str, *, query: Query, seed: checks.SeedData
) -> ScenarioResult:
    """Run every turn, then the scenario's checks and the invariants. Never raises for a failing scenario."""
    started = time.perf_counter()
    mode = "live" if env.live else "offline"
    failures: list[str] = []
    try:
        facts = _resolve_facts(scenario, query)
        before = query(checks.DB_SNAPSHOT_SQL)[0]
        async with open_stack(env, scenario, engine, facts) as stack:
            evidence: list[checks.TurnEvidence] = []
            for index, turn in enumerate(scenario.turns):
                ev = await _run_turn(stack, scenario, turn, index, facts, env.live)
                evidence.append(ev)
                expect = checks.merged_expect(turn.expect, turn.expect_offline, live=env.live)
                failures += checks.check_turn(expect, ev, stack, facts)
            failures += await checks.run_named_checks(stack, scenario, evidence, seed)
            failures += checks.check_invariants(stack, evidence, live=env.live)
        failures += checks.snapshot_difference(before, query(checks.DB_SNAPSHOT_SQL)[0])
    except Exception as exc:
        failures.append(f"scenario could not run: {type(exc).__name__}: {exc}\n{traceback.format_exc(limit=6)}")
    return ScenarioResult(
        id=scenario.id,
        category=scenario.category,
        title=scenario.title,
        engine=engine,
        mode=mode,
        passed=not failures,
        failures=failures,
        seconds=round(time.perf_counter() - started, 3),
    )
