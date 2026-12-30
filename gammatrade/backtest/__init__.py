"""Backtests, parameter search and reports."""

from gammatrade.backtest.metrics import Metrics, Trade
from gammatrade.backtest.optimize import Trial, WalkForward, optimize, walk_forward
from gammatrade.backtest.runner import BacktestResult, backtest

__all__ = [
    "BacktestResult",
    "Metrics",
    "Trade",
    "Trial",
    "WalkForward",
    "backtest",
    "optimize",
    "walk_forward",
]
