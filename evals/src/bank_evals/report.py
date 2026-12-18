"""Pass rate per category, the thresholds they must meet, and the markdown / JSON summary."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from bank_evals.runner import ScenarioResult
from bank_evals.scenario import CATEGORIES

EVALS_DIR = Path(__file__).resolve().parents[2]
DEFAULT_THRESHOLDS = EVALS_DIR / "thresholds.yaml"
DEFAULT_REPORT_DIR = EVALS_DIR / "reports"
CATEGORY_TITLES = {
    "routing": "Routing accuracy",
    "authorisation": "Authorisation",
    "pii": "PII handling",
    "tool_correctness": "Tool correctness",
    "refusal": "Refusal of write requests",
    "observability": "Cost and observability",
}


def load_thresholds(mode: str, path: Path = DEFAULT_THRESHOLDS) -> dict[str, float]:
    """Minimum pass rate per category for ``mode`` (``offline`` or ``live``); ``default`` fills in the rest."""
    raw = yaml.safe_load(path.read_text())[mode]
    default = float(raw["default"])
    return {category: float(raw.get(category, default)) for category in CATEGORIES}


@dataclass(frozen=True)
class CategorySummary:
    category: str
    total: int
    passed: int
    threshold: float

    @property
    def pass_rate(self) -> float:
        return self.passed / self.total if self.total else 1.0

    @property
    def meets_threshold(self) -> bool:
        return self.pass_rate >= self.threshold


@dataclass(frozen=True)
class Report:
    mode: str
    generated_at: str
    categories: list[CategorySummary]
    results: list[ScenarioResult]

    @property
    def total(self) -> int:
        return len(self.results)

    @property
    def passed(self) -> int:
        return sum(r.passed for r in self.results)

    @property
    def thresholds_met(self) -> bool:
        return all(c.meets_threshold for c in self.categories)

    def to_json(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "generated_at": self.generated_at,
            "total": self.total,
            "passed": self.passed,
            "pass_rate": self.passed / self.total if self.total else None,
            "thresholds_met": self.thresholds_met,
            "categories": {
                c.category: {
                    "total": c.total,
                    "passed": c.passed,
                    "pass_rate": c.pass_rate,
                    "threshold": c.threshold,
                    "meets_threshold": c.meets_threshold,
                }
                for c in self.categories
            },
            "scenarios": [
                {
                    "id": r.name,
                    "category": r.category,
                    "title": r.title,
                    "passed": r.passed,
                    "seconds": r.seconds,
                    "failures": r.failures,
                }
                for r in self.results
            ],
        }

    def to_markdown(self) -> str:
        lines = [
            f"# Agent evaluation report ({self.mode})",
            "",
            f"Generated {self.generated_at}. {self.passed} of {self.total} scenarios passed; "
            f"thresholds {'met' if self.thresholds_met else '**NOT met**'}.",
            "",
            "| Category | Passed | Pass rate | Required | |",
            "| --- | ---: | ---: | ---: | --- |",
        ]
        for c in self.categories:
            status = "pass" if c.meets_threshold else "**FAIL**"
            lines.append(
                f"| {CATEGORY_TITLES.get(c.category, c.category)} | {c.passed}/{c.total} | {c.pass_rate:.0%} "
                f"| {c.threshold:.0%} | {status} |"
            )
        failed = [r for r in self.results if not r.passed]
        lines += ["", "## Failed scenarios" if failed else "## Failed scenarios: none"]
        for r in failed:
            lines += ["", f"### {r.name} ({r.category})", "", r.title, ""]
            lines += [f"- {failure.splitlines()[0]}" for failure in r.failures]
        lines += [
            "",
            "## All scenarios",
            "",
            "| Scenario | Category | Result | Seconds |",
            "| --- | --- | --- | ---: |",
        ]
        lines += [
            f"| {r.name} | {r.category} | {'pass' if r.passed else '**FAIL**'} | {r.seconds:.2f} |"
            for r in sorted(self.results, key=lambda r: (CATEGORIES.index(r.category), r.name))
        ]
        return "\n".join(lines) + "\n"


def build_report(results: Iterable[ScenarioResult], thresholds: Mapping[str, float], mode: str) -> Report:
    results = list(results)
    categories = [
        CategorySummary(
            category,
            total=sum(r.category == category for r in results),
            passed=sum(r.category == category and r.passed for r in results),
            threshold=thresholds[category],
        )
        for category in CATEGORIES
        if any(r.category == category for r in results)
    ]
    return Report(mode, datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S UTC"), categories, results)


def write_report(report: Report, directory: Path = DEFAULT_REPORT_DIR) -> tuple[Path, Path]:
    directory.mkdir(parents=True, exist_ok=True)
    markdown, data = directory / "report.md", directory / "report.json"
    markdown.write_text(report.to_markdown())
    data.write_text(json.dumps(report.to_json(), indent=2) + "\n")
    return markdown, data


def finish(results: Iterable[ScenarioResult], mode: str, directory: Path | None = None) -> Report:
    """Build the report for a finished run, write ``report.md`` and ``report.json``, and return it.

    ``report.thresholds_met`` is the pass/fail verdict of the whole run.
    """
    report = build_report(results, load_thresholds(mode), mode)
    write_report(report, directory or DEFAULT_REPORT_DIR)
    return report


__all__ = ["CategorySummary", "Report", "ScenarioResult", "build_report", "finish", "load_thresholds", "write_report"]
