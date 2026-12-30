"""Compares a session with a backtest of the same time."""

from __future__ import annotations

import csv
import dataclasses
import json
import sqlite3
import time
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from gammatrade.backtest.runner import BacktestResult, backtest
from gammatrade.core.models import (
    CostConfig,
    DataEvent,
    InstrumentSpec,
    RiskConfig,
    Side,
    timeframe_ms,
    to_datetime,
)
from gammatrade.data.bars import load_bars
from gammatrade.data.cache import data_folder
from gammatrade.live.state import session_equity, session_fills
from gammatrade.strategy import load_strategy


@dataclass
class Setup:
    """What a session runs, so that a backtest can repeat it."""

    strategy: str
    params: dict[str, Any]
    symbols: list[str]
    source: str
    timeframe: str
    costs: CostConfig
    risk: RiskConfig
    warm_up: int = 500
    instruments: list[InstrumentSpec] = field(default_factory=list)
    external: list[Any] = field(default_factory=list)

    def to_json(self) -> str:
        return json.dumps(dataclasses.asdict(self))

    @classmethod
    def from_json(cls, text: str) -> Setup:
        raw = json.loads(text)
        instruments = [InstrumentSpec(**item) for item in raw.get("instruments", ())]
        return cls(
            **{
                **raw,
                "costs": CostConfig(**raw["costs"]),
                "risk": RiskConfig(**raw["risk"]),
                "instruments": instruments,
            }
        )


@dataclass(frozen=True)
class Fill:
    symbol: str
    side: Side
    bar_ms: int  # when the bar closed in which it happened
    quantity: float
    price: float
    reason: str = ""  # "stop loss" and so on


@dataclass
class Comparison:
    start_ms: int
    end_ms: int
    matched: list[tuple[Fill, Fill]]  # the session's, and the one of the backtest
    only_session: list[Fill]
    only_backtest: list[Fill]
    missed_bars: list[int]  # closing times of bars that the session wasn't running for
    session_equity: float
    backtest_equity: float
    result: BacktestResult = field(repr=False)

    @property
    def agreement(self) -> float | None:
        """Part of all trades that both made. None without trades."""
        total = len(self.matched) + len(self.only_session) + len(self.only_backtest)
        return len(self.matched) / total if total else None

    @property
    def price_difference_bps(self) -> float | None:
        """How much worse the session's prices were on average, in hundredths of a percent."""
        value = sum(b.price * a.quantity for a, b in self.matched)
        if not value:
            return None
        worse = sum((a.price - b.price) * a.side.sign * a.quantity for a, b in self.matched)
        return 10_000 * worse / value

    def save_trades(self, path: str | Path) -> None:
        rows: list[tuple[str, Any, Any]] = [("both", a, b) for a, b in self.matched]
        rows += [("session", a, None) for a in self.only_session]
        rows += [("backtest", None, b) for b in self.only_backtest]
        rows.sort(key=lambda row: (row[1] or row[2]).bar_ms)
        with Path(path).open("w", encoding="utf-8", newline="") as file:
            writer = csv.writer(file)
            writer.writerow(
                ("made_by", "bar", "symbol", "side", "session_quantity", "session_price", "backtest_quantity",
                 "backtest_price", "reason")
            )  # fmt: skip
            for made_by, a, b in rows:
                one = a or b
                writer.writerow(
                    (made_by, to_datetime(one.bar_ms), one.symbol, one.side.name.lower(), a and a.quantity,
                     a and a.price, b and b.quantity, b and b.price, one.reason)
                )  # fmt: skip


def check_session(name: str, path: str | Path | None = None, setup: Setup | None = None) -> Comparison:
    """Backtest the time that a session ran, with its settings, and compare the trades."""
    started, saved = _session(name, path)
    setup = setup or (Setup.from_json(saved) if saved else None)
    if setup is None:
        raise ValueError(f"{name!r} was started by an earlier version, which didn't keep its settings")
    length = timeframe_ms(setup.timeframe)
    equity = session_equity(name, path)
    on_time = {t for t, _ in equity if t % length == 0}
    # The first bar that the session saw from start to end, and the last one it knows about
    first = (started // length + 1) * length
    last = max(on_time, default=0)
    if last < first:
        raise ValueError(f"{name!r} has not run for a whole {setup.timeframe} bar yet")
    end = min(last + length, int(time.time() * 1000) // length * length)  # orders fill one bar later
    begin = first - length * (setup.warm_up + 1)
    bars = load_bars(setup.symbols, setup.source, setup.timeframe, to_datetime(begin), to_datetime(end))
    before = [b for b in bars if b.timestamp_ms < first]
    during = [b for b in bars if b.timestamp_ms >= first]
    if not during:
        raise ValueError(f"{setup.source} has no prices yet for the time that {name!r} ran")
    strategy = load_strategy(setup.strategy, **setup.params)
    events: list[DataEvent] = []
    if setup.external or strategy.data_sources():
        from gammatrade.adapters.external import create_external_adapter

        adapters = [create_external_adapter(spec) for spec in setup.external]
        adapters.extend(strategy.data_sources())
        for adapter in adapters:
            events.extend(adapter.fetch_events(adapter.events_since(bars[0].timestamp_ms), end))
        events.sort(key=lambda e: e.timestamp_ms)
    result = backtest(
        strategy,
        during,
        costs=setup.costs,
        risk=setup.risk,
        events=events,
        warm_up=before,
        keep_indicators=False,
        instruments=setup.instruments or None,
    )
    times = sorted({b.timestamp_ms for b in during if b.timestamp_ms <= last})
    settled = max(b.timestamp_ms for b in during)
    known = [value for t, value in equity if t <= last]
    simulated = dict(zip(result.timestamps_ms, result.equity, strict=True))
    matched, only_session, only_backtest = match(
        [f for f in _session_fills(name, path, length) if f.bar_ms <= settled],
        _backtest_fills(result),
        length,
    )
    return Comparison(
        first - length,
        last,
        matched,
        only_session,
        only_backtest,
        [t for t in times if t not in on_time],
        known[-1],
        simulated[times[-1]] if times else setup.costs.cash,
        result,
    )


def match(
    session: Sequence[Fill], simulated: Sequence[Fill], length: int
) -> tuple[list[tuple[Fill, Fill]], list[Fill], list[Fill]]:
    """Pair fills of the same symbol and side that are at most one bar apart, the closest first."""
    left, right = list(session), list(simulated)
    pairs = []
    for allowed in (0, length):
        for fill in list(left):
            same = [
                other
                for other in right
                if (other.symbol, other.side) == (fill.symbol, fill.side)
                and abs(other.bar_ms - fill.bar_ms) <= allowed
            ]
            if same:
                other = min(same, key=lambda o: abs(o.bar_ms - fill.bar_ms))
                pairs.append((fill, other))
                left.remove(fill)
                right.remove(other)
    return sorted(pairs, key=lambda p: p[0].bar_ms), left, right


def _session(name: str, path: str | Path | None) -> tuple[int, str]:
    file = Path(path) if path else data_folder() / "sessions.db"
    if file.is_file():
        with closing(sqlite3.connect(file)) as db:
            columns = {row[1] for row in db.execute("PRAGMA table_info(sessions)")}
            setup = "setup" if "setup" in columns else "NULL"
            row = db.execute(f"SELECT started_ms, {setup} FROM sessions WHERE name=?", (name,)).fetchone()
            if row:
                return row[0], row[1] or ""
    raise ValueError(f"There is no session {name!r}")


def _session_fills(name: str, path: str | Path | None, length: int) -> list[Fill]:
    parts: dict[str, list[dict[str, Any]]] = {}
    for row in reversed(session_fills(name, 1_000_000, path)):
        parts.setdefault(row["order_id"], []).append(row)
    fills = []
    for rows in parts.values():
        quantity = sum(r["quantity"] for r in rows)
        fills.append(
            Fill(
                rows[0]["symbol"],
                Side[rows[0]["side"]],
                (rows[0]["timestamp_ms"] // length + 1) * length,
                quantity,
                sum(r["quantity"] * r["price"] for r in rows) / quantity,
                rows[0]["reason"],
            )
        )
    return fills


def _backtest_fills(result: BacktestResult) -> list[Fill]:
    fills: dict[str, Fill] = {}
    for r in result.reports:
        if r.last_quantity > 0:
            first = fills.get(r.client_order_id)
            fills[r.client_order_id] = Fill(
                r.symbol,
                r.side,
                first.bar_ms if first else r.timestamp_ms,
                r.filled_quantity,
                r.average_price,
                r.message if r.is_exit else "",
            )
    return list(fills.values())
