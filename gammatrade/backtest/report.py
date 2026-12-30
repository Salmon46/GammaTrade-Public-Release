"""Writes a backtest as one HTML file that works without a network connection."""

from __future__ import annotations

import html
import json
from importlib.resources import files
from itertools import groupby
from pathlib import Path
from statistics import median
from string import Template
from typing import TYPE_CHECKING, Any

from gammatrade.core.models import Bar, Side

if TYPE_CHECKING:
    from gammatrade.backtest.runner import BacktestResult

MAX_POINTS = 20_000


def write_report(result: BacktestResult, path: str | Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    assets = files("gammatrade.backtest") / "assets"
    page = Template((assets / "report.html").read_text(encoding="utf-8")).substitute(
        title=html.escape(f"{result.strategy} on {', '.join(result.symbols)}"),
        library=(assets / "lightweight-charts.js").read_text(encoding="utf-8"),
        data=json.dumps(_data(result), separators=(",", ":")).replace("</", "<\\/"),
    )
    path.write_text(page, encoding="utf-8")
    return path


def _data(result: BacktestResult) -> dict[str, Any]:
    start = result.equity[0] if not result.trades else result.portfolio.initial_cash
    step = max(1, len(result.equity) // MAX_POINTS)
    points = list(zip(result.timestamps_ms, result.equity, strict=True))
    points = points[::step] if (len(points) - 1) % step == 0 else [*points[::step], points[-1]]
    hold = _buy_and_hold(result, start)
    peak, drawdown = result.portfolio.initial_cash, []
    for ts, equity in points:
        peak = max(peak, equity)
        drawdown.append([ts // 1000, round(100 * (equity / peak - 1), 3)])
    return {
        "metrics": result.metrics.to_dict(),
        "params": result.params,
        "haltReason": result.halt_reason,
        "period": [result.timestamps_ms[0] // 1000, result.timestamps_ms[-1] // 1000],
        "equity": [[ts // 1000, round(equity, 2)] for ts, equity in points],
        "hold": [[ts // 1000, round(hold[ts], 2)] for ts, _ in points],
        "drawdown": drawdown,
        "months": _months(result),
        "symbols": {symbol: _symbol(result, symbol) for symbol in result.symbols},
        "trades": [
            [
                t.symbol,
                "Long" if t.side is Side.BUY else "Short",
                t.entry_ms // 1000,
                t.exit_ms // 1000,
                t.quantity,
                t.entry_price,
                t.exit_price,
                round(t.pnl, 2),
                round(t.return_pct, 2),
                t.exit_reason,
            ]
            for t in result.trades
        ],
    }


def _buy_and_hold(result: BacktestResult, cash: float) -> dict[int, float]:
    """The same money split equally over all symbols at the first bar."""
    share = cash / len(result.bars)
    values = dict.fromkeys(result.bars, share)
    prices = {s: {b.timestamp_ms: b.close for b in bars} for s, bars in result.bars.items()}
    out = {}
    for ts in result.timestamps_ms:
        for symbol, closes in prices.items():
            if ts in closes:
                values[symbol] = share * closes[ts] / result.bars[symbol][0].open
        out[ts] = sum(values.values())
    return out


def _months(result: BacktestResult) -> list[list[Any]]:
    """Return per month, in percent."""
    out, before = [], result.portfolio.initial_cash
    pairs = zip(result.timestamps_ms, result.equity, strict=True)

    def month(pair: tuple[int, float]) -> tuple[int, int]:
        date = Bar("", pair[0] - 1, 0, 0, 0, 0).time  # a bar closing at midnight belongs to the old day
        return date.year, date.month

    for (year, number), group in groupby(pairs, key=month):
        *_, (_, equity) = group
        out.append([year, number, round(100 * (equity / before - 1), 2)])
        before = equity
    return out


def _symbol(result: BacktestResult, symbol: str) -> dict[str, Any]:
    bars = result.bars[symbol]
    size = -(-len(bars) // MAX_POINTS)
    candles = []
    for i in range(0, len(bars), size):
        group = bars[i : i + size]
        candles.append(
            [
                group[-1].timestamp_ms // 1000,
                group[0].open,
                max(b.high for b in group),
                min(b.low for b in group),
                group[-1].close,
            ]
        )
    # Lines with values near the price go on the price chart, the others below it
    typical = median(b.close for b in bars)
    on_price, below = {}, {}
    shown = {c[0] for c in candles}
    for name, line in result.indicators.get(symbol, {}).items():
        points = [[ts // 1000, float(f"{value:.8g}")] for ts, value in line if ts // 1000 in shown]
        if points and 0.5 * typical < median(p[1] for p in points) < 2 * typical:
            on_price[name] = points
        elif points:
            below[name] = points
    markers = [
        [r.timestamp_ms // 1000, int(r.side), r.last_quantity, r.last_price, r.message if r.is_exit else ""]
        for r in result.reports
        if r.symbol == symbol and r.last_quantity > 0
    ]
    return {"candles": candles, "onPrice": on_price, "below": below, "fills": markers}
