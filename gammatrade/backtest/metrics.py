"""Trades and performance figures, worked out from fills and the equity curve."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any

import numpy as np

from gammatrade.core.models import Report, Side, to_datetime

DAY_MS = 86_400_000
YEAR_MS = 365.25 * DAY_MS


@dataclass(frozen=True, slots=True)
class Trade:
    """A position from its first fill until it was flat again."""

    symbol: str
    side: Side  # BUY for a long trade, SELL for a short one
    quantity: float  # total opened
    entry_ms: int
    exit_ms: int
    entry_price: float  # averages over all fills
    exit_price: float
    pnl: float  # after commission
    commission: float
    exit_reason: str  # "signal", "stop loss", "take profit", "trailing stop" or "margin call"

    @property
    def return_pct(self) -> float:
        return 100 * self.pnl / (self.quantity * self.entry_price)

    @property
    def entry_time(self) -> datetime:
        return to_datetime(self.entry_ms)

    @property
    def exit_time(self) -> datetime:
        return to_datetime(self.exit_ms)


class _OpenTrade:
    def __init__(self, side: Side, ts: int) -> None:
        self.side, self.entry_ms = side, ts
        self.opened = self.entry_value = self.closed = self.exit_value = self.commission = 0.0


class TradeBook:
    """Groups fills into trades."""

    def __init__(self) -> None:
        self.trades: list[Trade] = []
        self._open: dict[str, _OpenTrade] = {}

    def add(self, report: Report) -> None:
        left, price = report.last_quantity, report.last_price
        if left <= 0:
            return
        fee = report.commission / left
        trade = self._open.get(report.symbol)
        if trade and trade.side != report.side:
            quantity = min(left, trade.opened - trade.closed)
            trade.closed += quantity
            trade.exit_value += quantity * price
            trade.commission += quantity * fee
            left -= quantity
            if trade.opened - trade.closed <= 1e-9 * trade.opened:
                self._finish(trade, report)
        if left > 1e-9 * report.last_quantity:
            trade = self._open.setdefault(report.symbol, _OpenTrade(report.side, report.timestamp_ms))
            trade.opened += left
            trade.entry_value += left * price
            trade.commission += left * fee

    def _finish(self, trade: _OpenTrade, report: Report) -> None:
        del self._open[report.symbol]
        gross = (trade.exit_value - trade.entry_value) * trade.side.sign
        self.trades.append(
            Trade(
                symbol=report.symbol,
                side=trade.side,
                quantity=trade.opened,
                entry_ms=trade.entry_ms,
                exit_ms=report.timestamp_ms,
                entry_price=trade.entry_value / trade.opened,
                exit_price=trade.exit_value / trade.closed,
                pnl=gross - trade.commission,
                commission=trade.commission,
                exit_reason=report.message if report.is_exit else "signal",
            )
        )


@dataclass(frozen=True, slots=True)
class Metrics:
    """Percentages are in percent: 12.5 means 12.5%."""

    return_pct: float
    buy_and_hold_pct: float  # equal amounts of every symbol, without costs
    annual_return_pct: float | None  # None for runs shorter than 30 days, like the next four
    annual_volatility_pct: float | None
    sharpe: float | None  # from daily returns, without a risk-free rate
    sortino: float | None
    calmar: float | None  # annual return over max drawdown
    max_drawdown_pct: float
    longest_drawdown_days: float
    exposure_pct: float  # part of the time with an open position
    trades: int
    win_rate_pct: float | None  # None without trades, like the next five
    profit_factor: float | None  # won / lost, None without a losing trade
    average_trade_pct: float | None
    best_trade_pct: float | None
    worst_trade_pct: float | None
    average_trade_hours: float | None
    commission: float
    final_equity: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def compute_metrics(
    timestamps_ms: Sequence[int],
    equity: Sequence[float],
    exposed: Sequence[bool],
    trades: Sequence[Trade],
    initial_cash: float,
    commission: float,
    buy_and_hold_pct: float,
) -> Metrics:
    times = np.asarray(timestamps_ms, dtype=np.int64)
    curve = np.asarray(equity, dtype=float)
    peak = np.maximum.accumulate(np.maximum(curve, initial_cash))
    drawdown = 100 * (1 - curve / peak)
    max_drawdown = float(drawdown.max())

    # How long the equity stayed below an earlier peak
    longest = 0
    since = int(times[0])
    for ts, under in zip(times, drawdown > 1e-9, strict=True):
        if under:
            longest = max(longest, int(ts) - since)
        else:
            since = int(ts)

    years = float(times[-1] - times[0]) / YEAR_MS
    annual = volatility = sharpe = sortino = calmar = None
    if years >= 30 / 365.25 and curve[-1] > 0:
        annual = 100 * ((curve[-1] / initial_cash) ** (1 / years) - 1)
        calmar = annual / max_drawdown if max_drawdown > 1e-9 else None
        # The last value of each day. Markets that close have fewer days in a year.
        last_of_day = np.append(np.diff(times // DAY_MS) > 0, True)
        daily = np.concatenate(([initial_cash], curve[last_of_day]))
        returns = np.diff(daily) / daily[:-1]
        scale = math.sqrt(len(returns) / years)
        deviation = float(returns.std(ddof=1))
        downside = math.sqrt(float(np.mean(np.minimum(returns, 0.0) ** 2)))
        volatility = 100 * deviation * scale
        sharpe = float(returns.mean()) / deviation * scale if deviation > 1e-12 else None
        sortino = float(returns.mean()) / downside * scale if downside > 1e-12 else None

    won = sum(t.pnl for t in trades if t.pnl > 0)
    lost = -sum(t.pnl for t in trades if t.pnl < 0)
    returns_pct = [t.return_pct for t in trades]
    count = len(trades)
    return Metrics(
        return_pct=100 * (float(curve[-1]) / initial_cash - 1),
        buy_and_hold_pct=buy_and_hold_pct,
        annual_return_pct=annual,
        annual_volatility_pct=volatility,
        sharpe=sharpe,
        sortino=sortino,
        calmar=calmar,
        max_drawdown_pct=max_drawdown,
        longest_drawdown_days=longest / DAY_MS,
        exposure_pct=100 * float(np.mean(exposed)),
        trades=count,
        win_rate_pct=100 * sum(t.pnl > 0 for t in trades) / count if count else None,
        profit_factor=won / lost if lost > 0 else None,
        average_trade_pct=sum(returns_pct) / count if count else None,
        best_trade_pct=max(returns_pct, default=None),
        worst_trade_pct=min(returns_pct, default=None),
        average_trade_hours=sum(t.exit_ms - t.entry_ms for t in trades) / count / 3_600_000
        if count
        else None,
        commission=commission,
        final_equity=float(curve[-1]),
    )
