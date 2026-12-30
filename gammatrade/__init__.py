"""Modularized algorithmic trading library for designing, verifying, and deploying systematic strategies in Python and C++."""

from importlib.metadata import version

from gammatrade.adapters import (
    CSVExternalAdapter,
    ExecutionAdapter,
    ExternalAdapter,
    MarketAdapter,
    OpenMeteoAdapter,
    load_events_csv,
)
from gammatrade.backtest import BacktestResult, backtest, optimize, walk_forward
from gammatrade.core.engine import benchmark, benchmark_ipc
from gammatrade.core.models import (
    Bar,
    BookLevel,
    CostConfig,
    DataEvent,
    InstrumentSpec,
    Order,
    OrderBook,
    OrderStatus,
    OrderType,
    Portfolio,
    Position,
    Report,
    RiskConfig,
    Side,
    Tick,
    TimeInForce,
)
from gammatrade.core.parts import AccountView, Execution, ExecutionModel, RiskRule
from gammatrade.data import load_bars
from gammatrade.parity import BenchmarkResult, ParityResult, TradeDiff, bench_strategy, check_parity
from gammatrade.strategy import Strategy, load_strategy

__version__ = version("gammatrade")

__all__ = [
    "AccountView",
    "BacktestResult",
    "Bar",
    "BenchmarkResult",
    "BookLevel",
    "CSVExternalAdapter",
    "CostConfig",
    "DataEvent",
    "Execution",
    "ExecutionAdapter",
    "ExecutionModel",
    "ExternalAdapter",
    "InstrumentSpec",
    "MarketAdapter",
    "OpenMeteoAdapter",
    "Order",
    "OrderBook",
    "OrderStatus",
    "OrderType",
    "ParityResult",
    "Portfolio",
    "Position",
    "Report",
    "RiskConfig",
    "RiskRule",
    "Side",
    "Strategy",
    "Tick",
    "TimeInForce",
    "TradeDiff",
    "backtest",
    "bench_strategy",
    "benchmark",
    "benchmark_ipc",
    "check_parity",
    "load_bars",
    "load_events_csv",
    "load_strategy",
    "optimize",
    "walk_forward",
]
