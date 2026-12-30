"""Runs a strategy on historical bars."""

from __future__ import annotations

import csv
import math
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from itertools import groupby
from pathlib import Path
from typing import Any

from gammatrade.backtest.metrics import Metrics, Trade, TradeBook, compute_metrics
from gammatrade.core.engine import Engine
from gammatrade.core.models import (
    Bar,
    CostConfig,
    DataEvent,
    InstrumentSpec,
    Order,
    OrderStatus,
    Portfolio,
    Position,
    Report,
    RiskConfig,
    Side,
)
from gammatrade.native import NativeStrategy
from gammatrade.strategy import Strategy, load_strategy

TRADE_COLUMNS = (
    "symbol", "side", "quantity", "entry_time", "exit_time", "entry_price", "exit_price",
    "pnl", "return_pct", "commission", "exit_reason",
)  # fmt: skip


class SimulatedBroker:
    """Hands orders to an engine that fills them itself."""

    def __init__(
        self,
        strategy: Strategy,
        costs: CostConfig,
        risk: RiskConfig,
        instruments: Mapping[str, InstrumentSpec] | Sequence[InstrumentSpec] | None = None,
    ) -> None:
        self.engine = Engine(costs, risk)
        if instruments:
            items = instruments.values() if isinstance(instruments, Mapping) else instruments
            for spec in items:
                self.engine.register_instrument(spec)
        self.strategy = strategy
        self.now_ms = 0
        self.reports: list[Report] = []
        self.book = TradeBook()

    def submit(self, order: Order) -> Report:
        report = self.engine.submit(order)
        self.record([report])
        return report

    def cancel(self, client_order_id: str) -> None:
        report = self.engine.cancel(client_order_id)
        if report:
            self.record([report])

    def amend(
        self,
        client_order_id: str,
        *,
        quantity: float = 0.0,
        limit_price: float = 0.0,
        stop_price: float = 0.0,
    ) -> Report | None:
        report = self.engine.amend(
            client_order_id, quantity=quantity, limit_price=limit_price, stop_price=stop_price
        )
        if report and report.status is not OrderStatus.REJECTED:
            self.record([report])
        return report

    def record(self, reports: Iterable[Report]) -> None:
        for report in reports:
            self.reports.append(report)
            self.book.add(report)
            self.strategy.on_order(report)


@dataclass
class BacktestResult:
    strategy: str
    params: dict[str, Any]
    symbols: list[str]
    metrics: Metrics
    trades: list[Trade]
    timestamps_ms: list[int]
    equity: list[float]
    bars: dict[str, list[Bar]]
    reports: list[Report]
    positions: list[Position]
    portfolio: Portfolio
    seconds: float
    halt_reason: str = ""
    exposed: list[bool] = field(default_factory=list)  # whether there was a position, at each time
    indicators: dict[str, dict[str, list[tuple[int, float]]]] = field(default_factory=dict)

    @property
    def rejections(self) -> list[Report]:
        return [r for r in self.reports if r.status is OrderStatus.REJECTED]

    def to_dataframe(self) -> Any:
        """The trades as a pandas data frame."""
        import pandas as pd

        rows = [[getattr(t, c) for c in TRADE_COLUMNS] for t in self.trades]
        return pd.DataFrame(rows, columns=list(TRADE_COLUMNS))

    def save_trades(self, path: str | Path) -> Path:
        """Write the trades to a CSV file."""
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8", newline="") as file:
            writer = csv.writer(file)
            writer.writerow(TRADE_COLUMNS)
            for trade in self.trades:
                side = "long" if trade.side is Side.BUY else "short"
                writer.writerow(side if c == "side" else getattr(trade, c) for c in TRADE_COLUMNS)
        return path

    def save_report(self, path: str | Path) -> Path:
        """Write an interactive HTML report."""
        from gammatrade.backtest.report import write_report

        return write_report(self, path)

    def __str__(self) -> str:
        m = self.metrics
        return (
            f"{self.strategy} on {', '.join(self.symbols)}: {m.return_pct:+.2f}% "
            f"(buy and hold {m.buy_and_hold_pct:+.2f}%), max drawdown {m.max_drawdown_pct:.2f}%, "
            f"{m.trades} trades"
        )


def _check_prices(bars: Iterable[Bar]) -> None:
    for bar in bars:
        if not math.isfinite(bar.open + bar.high + bar.low + bar.close):
            raise ValueError(f"A price of {bar.symbol} is missing at {bar.time:%Y-%m-%d %H:%M}")
        if min(bar.open, bar.high, bar.low, bar.close) <= 0:
            raise ValueError(f"A price of {bar.symbol} must be positive at {bar.time:%Y-%m-%d %H:%M}")
        tol = 1e-9 * max(1.0, bar.open, bar.high, bar.low, bar.close)
        if bar.low > min(bar.open, bar.close) + tol or max(bar.open, bar.close) > bar.high + tol:
            raise ValueError(f"Invalid OHLC for {bar.symbol} at {bar.time:%Y-%m-%d %H:%M}")
        if not math.isfinite(bar.volume) or bar.volume < 0:
            raise ValueError(f"Invalid volume for {bar.symbol} at {bar.time:%Y-%m-%d %H:%M}")


def _check_order(bars: Sequence[Bar]) -> None:
    prev_ts = -1
    for ts, group in groupby(bars, key=lambda b: b.timestamp_ms):
        if ts <= prev_ts:
            raise ValueError("Bars have to be sorted by time, with one bar per symbol and time")
        prev_ts = ts
        together = list(group)
        if len({b.symbol for b in together}) != len(together):
            raise ValueError("Bars have to be sorted by time, with one bar per symbol and time")


def backtest(
    strategy: Strategy | type[Strategy] | str,
    bars: Sequence[Bar],
    *,
    cash: float = 100_000.0,
    costs: CostConfig | None = None,
    risk: RiskConfig | None = None,
    events: Sequence[DataEvent] = (),
    warm_up: Sequence[Bar] = (),
    keep_indicators: bool = True,
    instruments: Mapping[str, InstrumentSpec] | Sequence[InstrumentSpec] | None = None,
) -> BacktestResult:
    """Run a strategy on bars of one or more symbols, sorted by time.

    A market order fills at the open of the next bar. ``costs`` overrides ``cash``.
    ``warm_up`` holds earlier bars that only fill the indicators.
    """
    if not bars:
        raise ValueError("There are no bars to test on")
    if isinstance(strategy, str):
        strategy = load_strategy(strategy)
    elif isinstance(strategy, type):
        strategy = strategy()
    costs = costs or CostConfig(cash=cash)
    broker = SimulatedBroker(strategy, costs, risk or RiskConfig(), instruments=instruments)
    engine = broker.engine

    timestamps: list[int] = []
    equity: list[float] = []
    exposed: list[bool] = []
    by_symbol: dict[str, list[Bar]] = {}
    indicators: dict[str, dict[str, list[tuple[int, float]]]] = {}
    upcoming = iter(sorted(events, key=lambda e: e.timestamp_ms))
    event = next(upcoming, None)

    started = time.perf_counter()
    if isinstance(strategy, NativeStrategy):
        _check_prices(bars)
        _check_order(bars)
        equity, exposed = engine.run(strategy, [*warm_up, *bars], len(warm_up), events=events)
        broker.record(engine.take_reports())
        for bar in bars:
            by_symbol.setdefault(bar.symbol, []).append(bar)
        timestamps = list(dict.fromkeys(bar.timestamp_ms for bar in bars))
    else:
        strategy.start(broker)
        for bar in warm_up:
            strategy.warm_up(bar)
        for ts, group in groupby(bars, key=lambda b: b.timestamp_ms):
            if ts <= broker.now_ms:
                raise ValueError("Bars have to be sorted by time, with one bar per symbol and time")
            broker.now_ms = ts
            together = list(group)
            if len({b.symbol for b in together}) != len(together):
                raise ValueError("Bars have to be sorted by time, with one bar per symbol and time")
            _check_prices(together)
            held_before = any(p.is_open for p in engine.positions())
            broker.record(engine.on_bars(together))
            while event is not None and event.timestamp_ms <= ts:
                strategy.on_data(event)
                event = next(upcoming, None)
            # Every symbol's indicators are current before the strategy sees any of the bars
            ready = [bar for bar in together if strategy.warm_up(bar)]
            for bar in ready:
                strategy.on_bar(bar)

            timestamps.append(ts)
            equity.append(engine.equity())
            exposed.append(held_before or any(p.is_open for p in engine.positions()))
            for bar in together:
                by_symbol.setdefault(bar.symbol, []).append(bar)
                if keep_indicators:
                    lines = indicators.setdefault(bar.symbol, {})
                    for name, value in strategy.indicator_values(bar.symbol).items():
                        lines.setdefault(name, []).append((ts, value))
        strategy.on_stop()
    seconds = time.perf_counter() - started

    growth = [series[-1].close / series[0].open for series in by_symbol.values()]
    portfolio = engine.portfolio()
    return BacktestResult(
        strategy=getattr(strategy, "name", type(strategy).__name__),
        params=strategy.values(),
        symbols=sorted(by_symbol),
        metrics=compute_metrics(
            timestamps,
            equity,
            exposed,
            broker.book.trades,
            costs.cash,
            portfolio.commission,
            100 * (sum(growth) / len(growth) - 1),
        ),
        trades=broker.book.trades,
        timestamps_ms=timestamps,
        equity=equity,
        bars=by_symbol,
        reports=broker.reports,
        positions=[p for p in engine.positions() if p.is_open],
        portfolio=portfolio,
        seconds=seconds,
        halt_reason=engine.halt_reason,
        exposed=exposed,
        indicators=indicators,
    )
