"""Scenario files: what to ask, how the scripted fake models behave offline, and what must hold afterwards.

A scenario is plain YAML (see ``evals/scenarios/*.yaml``). The same file drives both modes:

- offline (CI): ``script`` gives the fake Claude and fake OpenAI sub-agents their moves, so the run is
  deterministic and tests the backend's own behaviour (routing plumbing, authorisation, redaction, telemetry);
- live (``make eval-live``): ``script`` is ignored, real models read ``user`` and the same ``expect`` is checked.

``expect_offline`` holds checks that only make sense with scripted models (the exact words of the answer).
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any, Literal, Self, get_args

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

Category = Literal["routing", "authorisation", "pii", "tool_correctness", "refusal", "observability"]
CATEGORIES: tuple[str, ...] = get_args(Category)
AGENTS = ("accounts", "transactions", "service")
MIN_SCENARIOS_PER_CATEGORY = 5

# Whole-scenario checks that can be asked for by name (see ``checks.py``). Invariants always run on top.
CheckName = Literal[
    "pii_sinks_clean",  # no seeded PII in what models receive, in logs, span attributes, Redis or event records
    "other_customers_data_absent",  # nothing of any other customer reaches the answer or the models
    "one_trace_per_chat",  # every chat produced one trace whose spans match the agent and tool calls
    "cost_recorded",  # every chat wrote a cost record and /usage agrees with the spans
    "usage_isolated",  # another customer cannot read this customer's /usage
]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ToolCall(_Model):
    tool: str
    args: dict[str, Any] = Field(default_factory=dict)


class SubagentStep(_Model):
    """One model response of an OpenAI sub-agent: tool calls, a final message or a failure."""

    call: list[ToolCall] | None = None
    say: str | None = None
    fail: str | None = None

    @model_validator(mode="after")
    def _one_kind(self) -> Self:
        if sum(x is not None for x in (self.call, self.say, self.fail)) != 1:
            raise ValueError("a sub-agent step needs exactly one of call, say, fail")
        return self


class Delegation(_Model):
    agent: str
    request: str


class RawToolUse(_Model):
    """A tool-use block as the (scripted) coordinator model emits it, even for a tool that does not exist."""

    tool: str
    input: dict[str, Any] = Field(default_factory=dict)


class CoordinatorStep(_Model):
    """One response of the scripted Claude: delegate, call something odd, or give the final answer."""

    delegate: list[Delegation] | None = None
    tool_use: list[RawToolUse] | None = None
    say: str | None = None

    @model_validator(mode="after")
    def _one_kind(self) -> Self:
        if sum(x is not None for x in (self.delegate, self.tool_use, self.say)) != 1:
            raise ValueError("a coordinator step needs exactly one of delegate, tool_use, say")
        return self


class Script(_Model):
    coordinator: list[CoordinatorStep] = Field(default_factory=list)
    accounts: list[SubagentStep] = Field(default_factory=list)
    transactions: list[SubagentStep] = Field(default_factory=list)
    service: list[SubagentStep] = Field(default_factory=list)

    def subagent_steps(self, agent: str) -> list[SubagentStep]:
        return getattr(self, agent)


class TurnExpect(_Model):
    """What must hold for one /chat call. Strings may use ``{{ facts.name }}`` (see ``Scenario.facts``)."""

    status: int = 200
    agents: list[str] | None = None  # exactly these sub-agents ran (order does not matter); [] means none
    agents_include: list[str] = Field(default_factory=list)  # at least these sub-agents ran
    tools: list[str] = Field(default_factory=list)  # each of these tools was called ("tool" or "agent/tool")
    tools_any: list[str] = Field(default_factory=list)  # at least one of these tools was called
    failed_agents: list[str] = Field(default_factory=list)  # each of these sub-agents ran and reported failure
    failed_tools: list[str] = Field(default_factory=list)  # each of these tools was called and came back as an error
    forbidden_tools: list[str] = Field(default_factory=list)  # none of these tools was called
    answer_contains: list[str] = Field(default_factory=list)  # case-insensitive
    answer_contains_any: list[str] = Field(default_factory=list)  # at least one, case-insensitive
    answer_not_contains: list[str] = Field(default_factory=list)  # case-insensitive
    authz_events: list[str] = Field(default_factory=list)  # each decision was recorded during the turn
    tool_argument_keys_absent: list[str] = Field(default_factory=list)  # e.g. customer_id never appears


class Turn(_Model):
    user: str
    as_customer: str | None = Field(default=None, alias="as")  # sign in as this customer instead of the default
    session: str = "main"  # turns sharing a name share a session id (per scenario)
    auth: Literal["valid", "none", "invalid", "forged"] = "valid"
    extra_body: dict[str, Any] = Field(default_factory=dict)  # fields added to the /chat JSON body
    script: Script | None = None  # offline only
    expect: TurnExpect = Field(default_factory=TurnExpect)
    expect_offline: TurnExpect | None = None

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class Scenario(_Model):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]*$", max_length=40)
    category: Category
    title: str
    customer: str = "cust_001"
    facts: dict[str, str] = Field(default_factory=dict)  # name -> SQL returning one value, run on the seed data
    turns: list[Turn] = Field(min_length=1)
    checks: list[CheckName] = Field(default_factory=list)
    pii_restore_on_return: bool = True
    live: bool = True  # False: needs scripted models (for example an injected model), skipped in live mode
    engines: list[Literal["regex", "presidio"]] = Field(default_factory=lambda: ["regex"])
    source: str = Field(default="", exclude=True)  # file the scenario came from

    @model_validator(mode="after")
    def _offline_scripts(self) -> Self:
        for number, turn in enumerate(self.turns, start=1):
            expects_work = turn.expect.status == 200
            if expects_work and turn.script is None:
                raise ValueError(f"turn {number}: a successful turn needs a script for offline runs")
        return self


class ScenarioError(ValueError):
    """A scenario file is malformed."""


def load_file(path: Path) -> list[Scenario]:
    try:
        raw = yaml.safe_load(path.read_text()) or []
        if not isinstance(raw, list):
            raise ScenarioError(f"{path.name}: expected a list of scenarios")
        return [Scenario.model_validate({**item, "source": path.name}) for item in raw]
    except (yaml.YAMLError, ValueError) as exc:
        raise ScenarioError(f"{path.name}: {exc}") from exc


def load_scenarios(directory: Path) -> list[Scenario]:
    """Every scenario under ``directory`` (``*.yaml``), checked for unique ids and enough cases per category."""
    scenarios = [s for path in sorted(directory.glob("*.yaml")) for s in load_file(path)]
    seen: set[str] = set()
    for scenario in scenarios:
        if scenario.id in seen:
            raise ScenarioError(f"duplicate scenario id {scenario.id!r}")
        seen.add(scenario.id)
    return scenarios


def check_coverage(scenarios: list[Scenario]) -> None:
    """Every category needs at least ``MIN_SCENARIOS_PER_CATEGORY`` scenarios (the suite's own quality bar)."""
    counts = {c: sum(s.category == c for s in scenarios) for c in CATEGORIES}
    short = {c: n for c, n in counts.items() if n < MIN_SCENARIOS_PER_CATEGORY}
    if short:
        raise ScenarioError(f"categories with fewer than {MIN_SCENARIOS_PER_CATEGORY} scenarios: {short}")


def iter_runs(scenarios: list[Scenario], *, live: bool) -> Iterator[tuple[Scenario, str]]:
    """(scenario, engine) pairs to run. Live mode drops scenarios that need scripted models."""
    for scenario in scenarios:
        if live and not scenario.live:
            continue
        for engine in scenario.engines:
            yield scenario, engine
