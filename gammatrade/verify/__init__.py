"""AlphaVerify checks for validating strategies, trade logs, and return series."""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from gammatrade.plugins import Part
from gammatrade.verify.checks import (
    CHECKS,
    SUITES,
    Check,
    DataSnooping,
    Finding,
    RegimeStress,
    SignalAblation,
    Status,
    find_check,
)
from gammatrade.verify.lab import Lab, Outcome, Run, with_params
from gammatrade.verify.objectives import OBJECTIVES, ObjectiveFn, resolve_objective
from gammatrade.verify.portfolio import ALLOCATORS, PortfolioLab, PortfolioReport, benjamini_hochberg
from gammatrade.verify.record import find_record, remember, to_dict, write_page
from gammatrade.verify.regimes import (
    flash_crash,
    liquidity_drought,
    regime_switching_bars,
    volatility_shock,
)
from gammatrade.verify.target import (
    CallableTarget,
    ReturnSeriesTarget,
    TradeLogTarget,
    VerificationTarget,
)

__all__ = [
    "ALLOCATORS",
    "CHECKS",
    "OBJECTIVES",
    "SUITES",
    "CallableTarget",
    "Check",
    "DataSnooping",
    "Finding",
    "Lab",
    "ObjectiveFn",
    "Outcome",
    "PortfolioLab",
    "PortfolioReport",
    "RegimeStress",
    "Report",
    "ReturnSeriesTarget",
    "Run",
    "SignalAblation",
    "Status",
    "Step",
    "TradeLogTarget",
    "VerificationTarget",
    "benjamini_hochberg",
    "find_record",
    "flash_crash",
    "liquidity_drought",
    "regime_switching_bars",
    "remember",
    "resolve_objective",
    "to_dict",
    "verify",
    "volatility_shock",
    "with_params",
]


@dataclass
class Step:
    """Result and metadata for a single executed verification check."""

    name: str
    question: str
    required: bool
    finding: Finding
    seconds: float
    suite: str = "custom"


@dataclass
class Report:
    """Aggregated AlphaVerify report across all executed checks."""

    lab: Lab = field(repr=False)
    steps: list[Step] = field(default_factory=list)

    def failed(self) -> list[Step]:
        """Required checks that returned FAIL, or any FAIL when no required check ran."""
        ran_required = [s for s in self.steps if s.required and s.finding.status is not Status.SKIP]
        if ran_required:
            return [s for s in ran_required if s.finding.status is Status.FAIL]
        return [s for s in self.steps if s.finding.status is Status.FAIL]

    def doubts(self) -> list[Step]:
        """Non-required FAILs or WARN findings warranting manual review."""
        failed = self.failed()
        return [s for s in self.steps if s.finding.status in (Status.WARN, Status.FAIL) and s not in failed]

    def skipped_required(self) -> list[Step]:
        """Required checks in this run that were skipped."""
        return [s for s in self.steps if s.required and s.finding.status is Status.SKIP]

    @property
    def status(self) -> Status:
        """Overall verdict: FAIL if any gating check failed, WARN on advisories or skipped gates, else PASS."""
        if self.failed():
            return Status.FAIL
        ran = [s for s in self.steps if s.finding.status is not Status.SKIP]
        if not ran or self.skipped_required():
            return Status.WARN
        return Status.WARN if self.doubts() else Status.PASS

    @property
    def verdict(self) -> str:
        """Human-readable verdict summarizing gate status."""
        failed, doubts = self.failed(), self.doubts()
        skipped_req = self.skipped_required()
        ran = [s for s in self.steps if s.finding.status is not Status.SKIP]
        if failed:
            ran_req = any(s.required for s in ran)
            kind = "required check(s)" if ran_req else "check(s)"
            return f"Verification FAILED: {kind} failed ({_names(failed)})."
        if not ran:
            return "Verification INCOMPLETE: all selected checks were skipped."
        if skipped_req:
            return (
                f"Verification INCOMPLETE: required check(s) skipped ({_names(skipped_req)}); "
                "provide the required inputs or run the full verification suite."
            )
        if doubts:
            return f"Verification PASSED with warnings: review {_names(doubts)} before deployment."
        if not ({s.name for s in self.steps} >= set(CHECKS)):
            return (
                f"Selected checks PASSED ({len(ran)}/{len(self.steps)} ran). "
                "Run full `gammatrade verify` before deployment."
            )
        return (
            "Verification PASSED: no statistical or structural defects detected. Proceed to paper validation."
        )

    def save(self, path: str | Path) -> Path:
        """Write a self-contained interactive HTML verification report."""
        return write_page(self, path)

    def __getitem__(self, name: str) -> Finding:
        return next(step.finding for step in self.steps if step.name == name)


def verify(
    lab: Lab,
    checks: Sequence[Any] = (),
    on_step: Callable[[str, Step | None], None] | None = None,
    *,
    suites: Sequence[str] = (),
) -> Report:
    """Execute AlphaVerify checks against ``lab``.

    In plain scripts, wrap top-level calls in ``if __name__ == "__main__":`` (or set
    ``workers=1`` on ``Lab``) when running with spawned worker processes.

    Args:
        lab: Configured `Lab` (strategy or external `VerificationTarget`).
        checks: Explicit list of check names, classes, or instances. Defaults to all checks
            (or checks selected by ``suites``).
        on_step: Optional progress callback invoked before (``step=None``) and after each check.
        suites: Optional suite names (``"validity"``, ``"landscape"``, ``"risk"``, ``"stress"``).
    """
    report = Report(lab)
    selected: list[Any]
    if checks:
        selected = list(checks)
    elif suites:
        selected = []
        for suite in suites:
            key = suite.lower().strip()
            if key not in SUITES:
                raise ValueError(f"Unknown suite {suite!r}. Choose from: {', '.join(SUITES)}")
            selected.extend(SUITES[key])
    else:
        selected = list(CHECKS.values())

    chosen = [_create(check) for check in selected]
    with lab:
        for check in chosen:
            if on_step:
                on_step(check.name, None)
            started = time.perf_counter()
            finding = check.run(lab)
            step = Step(
                check.name,
                check.question,
                check.required,
                finding,
                time.perf_counter() - started,
                suite=check.suite,
            )
            report.steps.append(step)
            if on_step:
                on_step(check.name, step)
    return report


def _names(steps: list[Step]) -> str:
    return ", ".join(step.name.replace("_", " ") for step in steps)


def _create(check: Any) -> Check:
    if isinstance(check, Check):
        return check
    if isinstance(check, type):
        return check()
    part = Part.read(check)
    return find_check(part.use)(**part.params)
