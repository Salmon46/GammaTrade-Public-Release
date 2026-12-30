"""Pluggable scoring objectives for AlphaVerify evaluations."""

from __future__ import annotations

import math
from collections.abc import Callable
from typing import TYPE_CHECKING

import numpy as np

if TYPE_CHECKING:
    from gammatrade.verify.lab import Outcome

ObjectiveFn = Callable[["Outcome", float], float]


def bar_sharpe(returns: np.ndarray) -> float:
    """Unannualized per-bar Sharpe ratio (mean / sample standard deviation)."""
    if len(returns) < 2:
        return 0.0
    deviation = float(np.std(returns, ddof=1))
    return float(np.mean(returns)) / deviation if deviation > 1e-12 else 0.0


def score_sharpe(outcome: Outcome, bars_per_year: float) -> float:
    return bar_sharpe(outcome.returns) * math.sqrt(max(1.0, bars_per_year))


def score_sortino(outcome: Outcome, bars_per_year: float) -> float:
    returns = outcome.returns
    if len(returns) < 2:
        return 0.0
    downside = math.sqrt(float(np.mean(np.minimum(returns, 0.0) ** 2)))
    if downside <= 1e-12:
        mean = float(np.mean(returns))
        return mean / 1e-12 * math.sqrt(max(1.0, bars_per_year)) if mean > 0 else 0.0
    return float(np.mean(returns)) / downside * math.sqrt(max(1.0, bars_per_year))


def score_calmar(outcome: Outcome, bars_per_year: float) -> float:
    returns = outcome.returns
    if len(returns) < 2:
        return 0.0
    years = max(len(returns) / max(1.0, bars_per_year), 1e-6)
    growth = outcome.growth
    cagr = (growth ** (1.0 / years) - 1.0) if growth > 0 else -1.0
    dd = outcome.drawdown
    return cagr / dd if dd > 1e-9 else (cagr * 100.0 if cagr > 0 else 0.0)


def score_profit_factor(outcome: Outcome, _bars_per_year: float) -> float:
    if not outcome.trade_pnls:
        return 0.0
    won = sum(p for p in outcome.trade_pnls if p > 0)
    lost = -sum(p for p in outcome.trade_pnls if p < 0)
    if lost <= 1e-12:
        return 10.0 if won > 0 else 0.0
    return won / lost


def score_total_return(outcome: Outcome, _bars_per_year: float) -> float:
    return outcome.growth - 1.0


def score_expectancy(outcome: Outcome, _bars_per_year: float) -> float:
    if not outcome.trade_pnls or outcome.initial_cash <= 0:
        return 0.0
    return float(np.mean(outcome.trade_pnls)) / outcome.initial_cash


OBJECTIVES: dict[str, ObjectiveFn] = {
    "sharpe": score_sharpe,
    "sortino": score_sortino,
    "calmar": score_calmar,
    "profit_factor": score_profit_factor,
    "total_return": score_total_return,
    "expectancy": score_expectancy,
}


def resolve_objective(objective: str | ObjectiveFn) -> tuple[str, ObjectiveFn]:
    """Return ``(name, callable)`` for a named built-in objective or custom callable."""
    if callable(objective):
        return getattr(objective, "__name__", "custom"), objective
    key = objective.lower().strip()
    if key not in OBJECTIVES:
        choices = ", ".join(sorted(OBJECTIVES))
        raise ValueError(f"Unknown verification objective {objective!r}. Choose one of: {choices}")
    return key, OBJECTIVES[key]
