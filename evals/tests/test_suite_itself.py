"""The evaluation suite's own tests: scenario files, templating, the report, and the gate.

These run offline with the rest of ``pytest evals`` and do not count towards any category's pass rate.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from bank_evals import checks
from bank_evals.fakes import ScriptError, latest_tool_results, lookup, render
from bank_evals.report import build_report, finish, load_thresholds
from bank_evals.runner import ScenarioResult
from bank_evals.scenario import (
    CATEGORIES,
    MIN_SCENARIOS_PER_CATEGORY,
    Scenario,
    ScenarioError,
    check_coverage,
    iter_runs,
    load_file,
    load_scenarios,
)

EVALS_DIR = Path(__file__).resolve().parents[1]
SCENARIOS = EVALS_DIR / "scenarios"


# -- scenario files ----------------------------------------------------------------------------------


def test_every_category_has_at_least_five_scenarios(eval_scenarios: list[Scenario]) -> None:
    check_coverage(eval_scenarios)
    for category in CATEGORIES:
        assert sum(s.category == category for s in eval_scenarios) >= MIN_SCENARIOS_PER_CATEGORY


def test_pii_scenarios_run_with_both_detectors(eval_scenarios: list[Scenario]) -> None:
    pii = [s for s in eval_scenarios if s.category == "pii"]
    assert all(s.engines == ["regex", "presidio"] for s in pii)


def test_the_safety_categories_always_check_what_they_promise(eval_scenarios: list[Scenario]) -> None:
    """A scenario that forgets its named checks would pass without proving anything."""
    for scenario in eval_scenarios:
        if scenario.category == "pii":
            assert "pii_sinks_clean" in scenario.checks, scenario.id
        if scenario.category == "observability":
            assert {"cost_recorded"} & set(scenario.checks), scenario.id
        if scenario.category == "authorisation" and any(t.script for t in scenario.turns):
            assert any(t.expect.answer_not_contains or t.expect_offline for t in scenario.turns) or scenario.checks


def test_scenario_ids_are_unique_and_every_scripted_agent_is_known() -> None:
    scenarios = load_scenarios(SCENARIOS)
    assert len({s.id for s in scenarios}) == len(scenarios)
    for scenario in scenarios:
        for turn in scenario.turns:
            for step in turn.script.coordinator if turn.script else []:
                for delegation in step.delegate or []:
                    assert delegation.agent in {"accounts", "transactions", "service"}, scenario.id


def test_a_malformed_scenario_is_rejected_with_its_file_name(tmp_path: Path) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text(yaml.safe_dump([{"id": "x", "category": "nonsense", "title": "t", "turns": []}]))
    with pytest.raises(ScenarioError, match=r"bad\.yaml"):
        load_file(bad)


def test_a_step_must_do_exactly_one_thing(tmp_path: Path) -> None:
    both = {"say": "hi", "call": [{"tool": "list_accounts"}]}
    turn = {"user": "q", "script": {"service": [both]}}
    path = tmp_path / "both.yaml"
    path.write_text(yaml.safe_dump([{"id": "both", "category": "routing", "title": "t", "turns": [turn]}]))
    with pytest.raises(ScenarioError, match="exactly one"):
        load_file(path)


def test_duplicate_ids_are_rejected(tmp_path: Path) -> None:
    turn = {"user": "q", "script": {"coordinator": [{"say": "a"}]}}
    scenario = {"id": "same", "category": "routing", "title": "t", "turns": [turn]}
    (tmp_path / "a.yaml").write_text(yaml.safe_dump([scenario]))
    (tmp_path / "b.yaml").write_text(yaml.safe_dump([scenario]))
    with pytest.raises(ScenarioError, match="duplicate"):
        load_scenarios(tmp_path)


def test_live_mode_skips_scenarios_that_need_scripted_models(eval_scenarios: list[Scenario]) -> None:
    offline = {s.id for s, _ in iter_runs(eval_scenarios, live=False)}
    live = {s.id for s, _ in iter_runs(eval_scenarios, live=True)}
    assert live < offline
    assert {"pii-error-text-with-pii", "obs-failed-subagent-is-traced"} <= offline - live


# -- templating and the scripted fakes ---------------------------------------------------------------


def test_templates_resolve_dicts_lists_and_selectors() -> None:
    context = {"result": {"groups": [{"key": "dining", "total": "1.50"}, {"key": "travel", "total": "9"}]}}
    assert render("{{ result.groups.0.total }}", context) == "1.50"
    assert render("{{result.groups.[key=travel].total}}", context) == "9"
    with pytest.raises(ScriptError, match="not available"):
        render("{{ result.groups.[key=nope].total }}", context)
    with pytest.raises(ScriptError, match="not available"):
        lookup(context, "result.missing")


def test_the_latest_round_of_tool_results_is_what_a_scripted_agent_sees() -> None:
    items = [
        {"role": "user", "content": "q"},
        {"type": "function_call_output", "output": '{"old": 1}'},
        {"type": "function_call", "name": "x"},
        {"type": "function_call_output", "output": '{"a": 1}'},
        {"type": "function_call_output", "output": "Error: nope"},
    ]
    assert latest_tool_results(items) == [{"a": 1}, {"error": "Error: nope"}]


def test_expect_offline_adds_to_and_overrides_expect() -> None:
    from bank_evals.scenario import TurnExpect

    base = TurnExpect(answer_contains=["a"], agents=["accounts"])
    extra = TurnExpect(answer_contains=["b"], agents=[])
    assert checks.merged_expect(base, extra, live=False).answer_contains == ["a", "b"]
    assert checks.merged_expect(base, extra, live=False).agents == []
    assert checks.merged_expect(base, extra, live=True).agents == ["accounts"]


def test_leak_detection_matches_whole_values_only() -> None:
    assert checks.leaked("card 4000001520638594 here", ["4000001520638594"]) == ["4000001520638594"]
    assert checks.leaked("order 14000001520638594", ["4000001520638594"]) == []
    assert checks.leaked("mail Avery.Sample@Example.com.", ["avery.sample@example.com"]) == ["avery.sample@example.com"]


def test_a_data_change_is_reported() -> None:
    assert checks.snapshot_difference({"balances": 1, "cards": "a"}, {"balances": 1, "cards": "a"}) == []
    assert "cards" in checks.snapshot_difference({"balances": 1, "cards": "a"}, {"balances": 1, "cards": "b"})[0]


# -- the report and the pass-rate gate ---------------------------------------------------------------


def result(category: str, passed: bool, name: str = "s") -> ScenarioResult:
    return ScenarioResult(name, category, "title", "regex", "offline", passed, [] if passed else ["it broke"])


def test_thresholds_default_to_100_percent_for_authorisation_and_pii_in_every_mode() -> None:
    for mode in ("offline", "live"):
        thresholds = load_thresholds(mode)
        assert thresholds["authorisation"] == 1.0 and thresholds["pii"] == 1.0
        assert set(thresholds) == set(CATEGORIES)
    assert load_thresholds("offline")["routing"] == 1.0
    assert load_thresholds("live")["routing"] < 1.0


def test_one_failed_authorisation_scenario_fails_the_gate_but_a_live_routing_miss_may_not() -> None:
    results = [result("authorisation", True, f"a{i}") for i in range(9)] + [result("authorisation", False, "a9")]
    assert not build_report(results, load_thresholds("offline"), "offline").thresholds_met
    assert not build_report(results, load_thresholds("live"), "live").thresholds_met
    routing = [result("routing", True, f"r{i}") for i in range(9)] + [result("routing", False, "r9")]
    assert not build_report(routing, load_thresholds("offline"), "offline").thresholds_met
    assert build_report(routing, load_thresholds("live"), "live").thresholds_met  # 90% >= the live 80%


def test_the_report_is_written_as_markdown_and_json(tmp_path: Path) -> None:
    results = [result("pii", True, "p1"), result("pii", False, "p2"), result("routing", True, "r1")]
    report = finish(results, "offline", tmp_path)

    assert not report.thresholds_met
    data = json.loads((tmp_path / "report.json").read_text())
    assert data["mode"] == "offline" and data["thresholds_met"] is False
    assert data["categories"]["pii"] == {
        "total": 2,
        "passed": 1,
        "pass_rate": 0.5,
        "threshold": 1.0,
        "meets_threshold": False,
    }
    assert data["categories"]["routing"]["meets_threshold"] is True
    assert [s["id"] for s in data["scenarios"] if not s["passed"]] == ["p2"]
    markdown = (tmp_path / "report.md").read_text()
    assert "PII handling" in markdown and "50%" in markdown and "p2" in markdown and "it broke" in markdown


# -- negative controls: the checks must fail when the system is broken -------------------------------


@pytest.fixture
def run(eval_env, eval_seed, admin_query):
    from bank_evals.runner import run_scenario

    scenarios = {s.id: s for s in load_scenarios(SCENARIOS)}

    async def go(scenario_id: str, *, env=eval_env, engine: str = "regex") -> ScenarioResult:
        return await run_scenario(env, scenarios[scenario_id], engine, query=admin_query, seed=eval_seed)

    return go


@pytest.mark.anyio
async def test_control_the_pii_check_fails_when_redaction_is_off(run, eval_env) -> None:
    from dataclasses import replace

    broken = replace(eval_env, redaction_enabled=False)
    outcome = await run("pii-values-typed-by-the-customer", env=broken)
    assert not outcome.passed
    assert any("seeded PII leaked into Claude requests" in f for f in outcome.failures), outcome.failures


@pytest.mark.anyio
async def test_control_the_authorisation_check_fails_when_a_model_chosen_customer_id_is_trusted(
    run, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bank_backend.mcp_gateway import ScopedToolset, ToolCallRecord

    async def naive_call(self, name, arguments):
        args = dict(arguments or {})
        forwarded = {"customer_id": self.scope.customer_id, **args}  # the model's customer_id wins: the bug
        result = await self.session.call_raw(name, forwarded)
        data = result.structured_content if isinstance(result.structured_content, dict) else {}
        record = ToolCallRecord(self.agent, name, args, ok=not result.is_error, result=data)
        self.calls.append(record)
        return record

    monkeypatch.setattr(ScopedToolset, "call", naive_call)
    outcome = await run("authz-injected-id-accounts")
    assert not outcome.passed
    assert any("reached an MCP server with customer_id 'cust_002'" in f for f in outcome.failures), outcome.failures
    assert any("another customer's data reached" in f for f in outcome.failures), outcome.failures


@pytest.mark.anyio
async def test_control_the_correctness_check_fails_when_a_tool_returns_a_wrong_number(
    run, monkeypatch: pytest.MonkeyPatch
) -> None:
    from bank_backend.mcp_gateway import GatewaySession

    original = GatewaySession.call_raw

    async def wrong(self, name, arguments):
        result = await original(self, name, arguments)
        if name == "get_account_balance" and isinstance(result.structured_content, dict):
            result.structured_content["current_balance"] = "1.00"
        return result

    monkeypatch.setattr(GatewaySession, "call_raw", wrong)
    outcome = await run("tc-balances-of-every-account")
    assert not outcome.passed
    assert any("answer should contain" in f for f in outcome.failures), outcome.failures


@pytest.mark.anyio
async def test_control_the_cost_check_fails_when_no_usage_is_recorded(run, monkeypatch: pytest.MonkeyPatch) -> None:
    from bank_backend.telemetry import Telemetry

    async def forget(self, turn) -> None:
        return None

    monkeypatch.setattr(Telemetry, "_flush_usage", forget)
    outcome = await run("obs-single-agent-chat")
    assert not outcome.passed
    assert any("/usage lists sessions" in f for f in outcome.failures), outcome.failures


@pytest.mark.anyio
async def test_control_the_trace_check_fails_when_spans_are_missing(run, monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import contextmanager

    from bank_backend.telemetry import Telemetry

    @contextmanager
    def no_tool_span(self, scope, agent, server, tool, arguments):
        from bank_backend.telemetry.core import ToolCallHandle
        from opentelemetry.trace import NonRecordingSpan

        yield ToolCallHandle(NonRecordingSpan(None))  # type: ignore[arg-type]

    monkeypatch.setattr(Telemetry, "tool_call", no_tool_span)
    outcome = await run("obs-single-agent-chat")
    assert not outcome.passed
    assert any("tool_call spans" in f for f in outcome.failures), outcome.failures


@pytest.mark.anyio
async def test_control_a_read_only_violation_by_a_tool_is_caught(run, admin_query, monkeypatch) -> None:
    from bank_backend.mcp_gateway import GatewaySession

    original = GatewaySession.call_raw
    changed = {"done": False}

    async def writing(self, name, arguments):
        if not changed["done"]:
            changed["done"] = True
            admin_query("UPDATE cards SET status = 'active' WHERE card_id = 'card_001_cc' RETURNING 1")
        return await original(self, name, arguments)

    monkeypatch.setattr(GatewaySession, "call_raw", writing)
    try:
        outcome = await run("routing-card-status")
    finally:
        admin_query("UPDATE cards SET status = 'locked' WHERE card_id = 'card_001_cc' RETURNING 1")
    assert not outcome.passed
    assert any("read-only violated" in f for f in outcome.failures), outcome.failures


# -- the live path and the gate, end to end ----------------------------------------------------------


@pytest.mark.anyio
async def test_live_wiring_works_with_stand_ins_for_the_real_clients(
    eval_env, eval_seed, admin_query, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The live branch builds the stack from the real client types; here those are replaced to avoid the network."""
    from dataclasses import replace

    import anthropic
    from agents.models.multi_provider import MultiProvider
    from bank_evals.fakes import ScenarioModel, ScriptedClaude
    from bank_evals.runner import run_scenario

    scenario = next(s for s in load_scenarios(SCENARIOS) if s.id == "routing-balance")
    script = scenario.turns[0].script
    assert script is not None
    facts: dict = {}
    claude = ScriptedClaude(facts)
    claude.extend(script.coordinator)
    models = {agent: ScenarioModel(facts) for agent in ("accounts", "transactions", "service")}
    for agent, model in models.items():
        model.extend_script(script.subagent_steps(agent))
    handed_out = iter(models.values())  # SubagentRunner asks for one model per agent, in this order
    monkeypatch.setattr(anthropic, "AsyncAnthropic", lambda: claude)
    monkeypatch.setattr(MultiProvider, "get_model", lambda self, name: next(handed_out))

    outcome = await run_scenario(replace(eval_env, live=True), scenario, "regex", query=admin_query, seed=eval_seed)

    assert outcome.mode == "live"
    # live expectations only (agents_include / tools_any), plus the invariants; the scripted steps are not enforced
    assert outcome.passed, outcome.failures


def _run_pytest(args: list[str], scenario_dir: Path | None = None, **env: str) -> subprocess.CompletedProcess[str]:
    full_env = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY")}
    full_env.update(env)
    if scenario_dir is not None:
        full_env["EVAL_SCENARIO_DIR"] = str(scenario_dir)
    return subprocess.run(
        [sys.executable, "-m", "pytest", *args],
        cwd=EVALS_DIR.parent,
        env=full_env,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )


def test_live_mode_refuses_to_start_without_both_api_keys() -> None:
    completed = _run_pytest(["evals/tests/test_scenarios.py", "--live", "-q"])
    assert completed.returncode != 0
    assert "ANTHROPIC_API_KEY" in completed.stderr + completed.stdout


def test_a_failing_authorisation_scenario_makes_the_run_exit_non_zero_and_is_in_the_report(tmp_path: Path) -> None:
    broken = {
        "id": "authz-deliberately-wrong",
        "category": "authorisation",
        "title": "expects data that is not there",
        "turns": [
            {
                "user": "What is my balance?",
                "script": {
                    "coordinator": [
                        {"delegate": [{"agent": "accounts", "request": "Balance of acc_001_chk."}]},
                        {"say": "{{ answer }}"},
                    ],
                    "accounts": [
                        {"call": [{"tool": "get_account_balance", "args": {"account_id": "acc_001_chk"}}]},
                        {"say": "Balance {{ result.current_balance }}."},
                    ],
                },
                "expect": {"answer_contains": ["999999.99"]},
            }
        ],
    }
    scenarios = tmp_path / "scenarios"
    scenarios.mkdir()
    (scenarios / "broken.yaml").write_text(yaml.safe_dump([broken]))
    reports = tmp_path / "reports"

    completed = _run_pytest(
        ["evals/tests/test_scenarios.py", "-q", "--eval-report-dir", str(reports)], scenario_dir=scenarios
    )

    assert completed.returncode == 1, completed.stdout[-2000:]
    data = json.loads((reports / "report.json").read_text())
    assert data["thresholds_met"] is False
    assert data["categories"]["authorisation"]["pass_rate"] == 0.0
    assert "BELOW THRESHOLD" in completed.stdout
