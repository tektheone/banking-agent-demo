"""pytest glue for the evaluation suite: scenario parametrisation, shared fixtures and the end-of-run report.

``pytest evals`` runs offline (scripted fake models, no keys, safe for CI). ``pytest evals --live`` uses the real
Claude and OpenAI models and needs ANTHROPIC_API_KEY and OPENAI_API_KEY (``make eval-live``).
The database comes from the repository-level ``conftest.py`` (embedded Postgres, or ``TEST_DATABASE_URL``).
"""

from __future__ import annotations

import os
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest
from bank_backend.pii import Detector, PresidioDetector, RegexDetector
from bank_evals.checks import SeedData, load_seed
from bank_evals.report import DEFAULT_REPORT_DIR, Report, finish
from bank_evals.runner import ScenarioResult
from bank_evals.scenario import CATEGORIES, Scenario, check_coverage, iter_runs, load_scenarios
from bank_evals.stack import EvalEnv

SCENARIO_DIR = Path(os.environ.get("EVAL_SCENARIO_DIR") or Path(__file__).resolve().parent / "scenarios")
RESULTS_KEY = pytest.StashKey[list[ScenarioResult]]()
MODE_KEY = pytest.StashKey[str]()
REPORT_KEY = pytest.StashKey[Report]()
LIVE_KEYS = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY")


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("evals")
    group.addoption("--live", action="store_true", help="evaluate the real Claude and OpenAI models (needs API keys)")
    group.addoption("--eval-report-dir", default=None, help="where to write report.md and report.json")


def pytest_configure(config: pytest.Config) -> None:
    for category in CATEGORIES:
        config.addinivalue_line("markers", f"{category}: scenarios of the {category} category")
    config.stash[RESULTS_KEY] = []
    config.stash[MODE_KEY] = "live" if config.getoption("--live", default=False) else "offline"
    if config.stash[MODE_KEY] == "live":
        missing = [name for name in LIVE_KEYS if not os.environ.get(name)]
        if missing:
            raise pytest.UsageError(f"--live needs {' and '.join(LIVE_KEYS)}; not set: {', '.join(missing)}")


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    if "case" not in metafunc.fixturenames:
        return
    live = metafunc.config.stash[MODE_KEY] == "live"
    scenarios = load_scenarios(SCENARIO_DIR)
    params = [
        pytest.param(
            (scenario, engine),
            id=scenario.id if engine == "regex" else f"{scenario.id}-{engine}",
            marks=getattr(pytest.mark, scenario.category),
        )
        for scenario, engine in iter_runs(scenarios, live=live)
    ]
    metafunc.parametrize("case", params)


class LazyDetectors(Mapping[str, Detector]):
    """The regex detector at once; Presidio (with its spaCy model) only when a scenario asks for it."""

    def __init__(self) -> None:
        self._built: dict[str, Detector] = {}

    def __getitem__(self, engine: str) -> Detector:
        if engine not in self._built:
            if engine == "regex":
                self._built[engine] = RegexDetector()
            elif engine == "presidio":
                detector = PresidioDetector()
                detector.warm_up()
                self._built[engine] = detector
            else:
                raise KeyError(engine)
        return self._built[engine]

    def __iter__(self) -> Iterator[str]:
        return iter(("regex", "presidio"))

    def __len__(self) -> int:
        return 2


@pytest.fixture(scope="session")
def eval_live(pytestconfig: pytest.Config) -> bool:
    return pytestconfig.stash[MODE_KEY] == "live"


@pytest.fixture(scope="session")
def eval_env(bank_reader_dsn: str, eval_live: bool) -> EvalEnv:
    return EvalEnv(reader_dsn=bank_reader_dsn, detectors=LazyDetectors(), live=eval_live)


@pytest.fixture(scope="session")
def eval_seed(admin_query: Any) -> SeedData:
    return load_seed(admin_query)


@pytest.fixture(scope="session")
def eval_scenarios() -> list[Scenario]:
    scenarios = load_scenarios(SCENARIO_DIR)
    check_coverage(scenarios)
    return scenarios


@pytest.fixture(scope="session")
def eval_results(pytestconfig: pytest.Config) -> list[ScenarioResult]:
    return pytestconfig.stash[RESULTS_KEY]


def _report_dir(config: pytest.Config) -> Path:
    return Path(config.getoption("--eval-report-dir") or os.environ.get("EVAL_REPORT_DIR") or DEFAULT_REPORT_DIR)


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Write the report and enforce the pass-rate thresholds (a run below them exits non-zero)."""
    config = session.config
    results = config.stash.get(RESULTS_KEY, [])
    if not results:
        return
    report = finish(results, config.stash[MODE_KEY], _report_dir(config))
    config.stash[REPORT_KEY] = report
    if not report.thresholds_met and session.exitstatus == pytest.ExitCode.OK:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_terminal_summary(terminalreporter: Any, exitstatus: int, config: pytest.Config) -> None:
    report = config.stash.get(REPORT_KEY, None)
    if report is None:
        return
    terminalreporter.section(f"agent evaluation summary ({report.mode})")
    for c in report.categories:
        verdict = "ok" if c.meets_threshold else "BELOW THRESHOLD"
        terminalreporter.write_line(
            f"{c.category:<17} {c.passed:>3}/{c.total:<3} {c.pass_rate:>5.0%}  (required {c.threshold:.0%})  {verdict}"
        )
    directory = _report_dir(config)
    terminalreporter.write_line(f"report: {directory / 'report.md'} and {directory / 'report.json'}")
