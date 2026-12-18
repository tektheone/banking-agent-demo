"""Every scenario under ``evals/scenarios`` as one test, grouped by category marker (``pytest evals -m pii``)."""

from __future__ import annotations

import pytest
from bank_evals.runner import ScenarioResult, run_scenario

pytestmark = pytest.mark.anyio


async def test_scenario(case, eval_env, eval_seed, admin_query, eval_results, eval_live) -> None:
    scenario, engine = case
    result: ScenarioResult = await run_scenario(eval_env, scenario, engine, query=admin_query, seed=eval_seed)
    eval_results.append(result)
    if result.passed:
        return
    report = "\n".join(f"  - {failure}" for failure in result.failures)
    message = f"{scenario.category} scenario {result.name!r} failed ({scenario.title}):\n{report}"
    if eval_live:
        # Real models vary: a miss is recorded in the report and judged against the category's pass-rate threshold.
        pytest.xfail(message)
    pytest.fail(message, pytrace=False)
