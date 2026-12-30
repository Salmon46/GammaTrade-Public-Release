"""Bars from venues, files, data frames, or a random number generator."""

from __future__ import annotations

import csv
import math
import random
import time
from collections.abc import Iterable, Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from gammatrade.core.models import Bar, timeframe_ms
from gammatrade.data.cache import BarCache

if TYPE_CHECKING:
    from gammatrade.venues.base import Venue


def parse_date(value: str | date) -> datetime:
    """A date such as 2026-01-31, in UTC unless it says otherwise."""
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    elif not isinstance(value, datetime):
        value = datetime(value.year, value.month, value.day)
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def load_bars(
    symbols: str | Sequence[str],
    source: str = "coinbase",
    timeframe: str = "1h",
    start: str | date | None = None,
    end: str | date | None = None,
    cache: BarCache | bool = True,
) -> list[Bar]:
    """Historical bars from a venue, by default the last 180 days or as far back as it has them.

    Everything downloaded is kept in ``~/.gammatrade``, so the next run doesn't need the network.
    """
    from gammatrade.venues import create_venue

    symbols = list(dict.fromkeys([symbols] if isinstance(symbols, str) else symbols))
    if not symbols:
        raise ValueError("No symbols given")
    length = timeframe_ms(timeframe)
    last = int(time.time() * 1000) // length * length  # only bars that are complete
    end_ms = min(int(parse_date(end).timestamp() * 1000), last) if end else last
    venue = create_venue(source)
    kept = venue.history_ms(timeframe)
    if start:
        start_ms = int(parse_date(start).timestamp() * 1000)
    else:
        start_ms = end_ms - int(timedelta(days=180).total_seconds() * 1000)
        if kept is not None:
            start_ms = max(start_ms, min(last - kept, end_ms - length))
    if start_ms >= end_ms:
        raise ValueError("The start has to be before the end, and in the past")

    store = BarCache() if cache is True else cache or None
    bars: list[Bar] = []
    for symbol in symbols:
        feed = venue.feed(symbol)

        def download(a: int, b: int, symbol: str = symbol, feed: Venue = feed) -> Sequence[Bar]:
            return feed.fetch_bars(symbol, timeframe, a, b)

        if store:
            found = store.get(feed.name, symbol, timeframe, start_ms, end_ms, download, feed.adjusts(symbol))
        else:
            found = [b for b in download(start_ms, end_ms) if start_ms < b.timestamp_ms <= end_ms]
        if not found:
            limit = f". It only keeps the last {kept / 86_400_000:.0f} days of them" if kept else ""
            raise ValueError(f"{feed.name} has no {timeframe} bars for {symbol} in that period{limit}")
        bars += found
    bars.sort(key=lambda b: (b.timestamp_ms, b.symbol))
    return bars


def aggregate(bars: Iterable[Bar], timeframe: str) -> list[Bar]:
    """Combine short bars of one symbol into longer ones, leaving out an unfinished last one."""
    length = timeframe_ms(timeframe)
    out: list[Bar] = []
    group: list[Bar] = []
    for bar in bars:
        close_ms = -(-bar.timestamp_ms // length) * length
        if group and close_ms != -(-group[0].timestamp_ms // length) * length:
            out.append(merge(group, length))
            group = []
        group.append(bar)
    if group and group[-1].timestamp_ms % length == 0:
        out.append(merge(group, length))
    return out


def merge(group: Sequence[Bar], length: int) -> Bar:
    """One bar from the bars of a period."""
    return Bar(
        group[0].symbol,
        -(-group[0].timestamp_ms // length) * length,
        group[0].open,
        max(b.high for b in group),
        min(b.low for b in group),
        group[-1].close,
        math.fsum(b.volume for b in group),
    )


COLUMNS = ("timestamp_ms", "symbol", "open", "high", "low", "close", "volume")


def write_csv(bars: Iterable[Bar], path: str | Path) -> int:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with path.open("w", encoding="utf-8", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(COLUMNS)
        for count, bar in enumerate(bars, 1):  # noqa: B007
            writer.writerow(getattr(bar, column) for column in COLUMNS)
    return count


def read_csv(path: str | Path, symbol: str | None = None) -> list[Bar]:
    """Read bars from a CSV with a header.

    It needs a time and a ``close`` column. ``open``, ``high``, ``low`` and ``volume`` are optional.
    The time can be ``timestamp_ms``, ``timestamp``, ``time``, ``date`` or ``datetime``, as a
    number or a date, and is taken as the moment the bar closed. ``symbol`` is for files
    without a symbol column.
    """
    with Path(path).open(encoding="utf-8-sig", newline="") as file:
        rows = [{(k or "").strip().lower(): v for k, v in row.items()} for row in csv.DictReader(file)]
    if not rows:
        raise ValueError(f"{path} has no rows")
    return _from_rows(rows, symbol, str(path))


def bars_from_dataframe(frame: Any, symbol: str | None = None) -> list[Bar]:
    """Bars from a pandas or Polars data frame, with the same columns as `read_csv`.

    A pandas date index is used as the time.
    """
    if hasattr(frame, "reset_index"):
        if frame.index.name or not {c.lower() for c in map(str, frame.columns)} & set(_TIME_COLUMNS):
            frame = frame.reset_index(names="timestamp")
        records = frame.to_dict("records")
    else:
        records = frame.to_dicts()
    return _from_rows([{str(k).lower(): v for k, v in r.items()} for r in records], symbol, "The data frame")


_TIME_COLUMNS = ("timestamp_ms", "timestamp", "datetime", "date", "time")


def _from_rows(rows: list[dict[str, Any]], symbol: str | None, where: str) -> list[Bar]:
    columns = rows[0].keys()
    time_column = next((c for c in _TIME_COLUMNS if c in columns), None)
    price_column = next((c for c in ("close", "price") if c in columns), None)
    if time_column is None or price_column is None:
        raise ValueError(f"{where} needs a time and a close column. It has: {', '.join(columns)}")
    if symbol is None and "symbol" not in columns:
        raise ValueError(f"{where} has no symbol column, so pass the symbol")

    bars = []
    seen: set[tuple[str, int]] = set()
    for number, row in enumerate(rows, 1):
        try:
            close = float(row[price_column])
            name, stamp = str(row.get("symbol") or symbol), _to_ms(row[time_column])
            opened, high, low = (float(row.get(c) or close) for c in ("open", "high", "low"))
            if not math.isfinite(opened + high + low + close):
                raise ValueError("a price is missing. Drop or fill such rows first")
            if min(opened, high, low, close) <= 0:
                raise ValueError("prices must be positive")
            tol = 1e-9 * max(1.0, opened, high, low, close)
            if low > min(opened, close) + tol or max(opened, close) > high + tol:
                raise ValueError("invalid OHLC range (low must be <= open/close <= high)")
            if (name, stamp) in seen:
                raise ValueError(f"duplicate row for {name} at timestamp {stamp}")
            seen.add((name, stamp))
            volume = float(row.get("volume") or 0.0)
            if not math.isfinite(volume):
                raise ValueError("volume must be finite")
            bars.append(Bar(name, stamp, opened, high, low, close, volume if volume > 0 else 0.0))
        except (TypeError, ValueError) as error:
            raise ValueError(f"{where}, row {number}: {error}") from error
    bars.sort(key=lambda b: (b.timestamp_ms, b.symbol))
    return bars


def _to_ms(value: Any) -> int:
    if isinstance(value, date):  # pandas timestamps are dates too
        return int(parse_date(value).timestamp() * 1000)
    try:
        number = float(value)
    except ValueError:
        return int(parse_date(value).timestamp() * 1000)
    return int(number * 1000) if number < 1e10 else int(number)  # seconds or milliseconds


def synthetic_bars(
    symbols: str | Sequence[str] = ("AAA", "BBB"),
    count: int = 2000,
    timeframe: str = "1h",
    seed: int = 1,
    volatility: float = 0.005,
) -> list[Bar]:
    """Made-up prices, for tests and demos. Results on them say nothing about a strategy."""
    symbol_list = [symbols] if isinstance(symbols, str) else list(symbols)
    rng = random.Random(seed)
    length = timeframe_ms(timeframe)
    start = int(datetime(2025, 1, 1, tzinfo=UTC).timestamp() * 1000)
    prices = dict.fromkeys(symbol_list, 100.0)
    bars = []
    for step in range(1, count + 1):
        for symbol in symbol_list:
            path = [prices[symbol]]
            for _ in range(4):
                path.append(path[-1] * math.exp(rng.gauss(0.0, volatility / 2)))
            prices[symbol] = path[-1]
            volume = rng.uniform(500, 5000)
            bars.append(Bar(symbol, start + step * length, path[0], max(path), min(path), path[-1], volume))
    return bars
