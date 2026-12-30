"""Historical stock, index, currency and crypto prices from Yahoo Finance, without an account.

Needs ``pip install "gammatrade[yahoo]"``. Yahoo has intraday bars for the last 60 days only
(730 days for hourly ones), and daily bars for decades.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime

from gammatrade.core.models import Bar, timeframe_ms
from gammatrade.data.bars import aggregate
from gammatrade.venues.base import Venue, VenueError, split_pair

try:
    import yfinance
except ImportError as error:
    raise VenueError('Yahoo Finance needs another package: pip install "gammatrade[yahoo]"') from error


class YahooVenue(Venue):
    name = "yahoo"

    def adjusts(self, symbol: str) -> bool:
        return True

    def history_ms(self, timeframe: str) -> int | None:
        days = {"1m": 7, "1h": 729, "4h": 729, "1d": None}.get(timeframe, 59)
        return days * 86_400_000 if days else None

    def fetch_bars(self, symbol: str, timeframe: str, start_ms: int, end_ms: int) -> Sequence[Bar]:
        length = timeframe_ms(timeframe)
        interval = "1h" if timeframe == "4h" else timeframe
        step = timeframe_ms(interval)
        frame = yfinance.Ticker(_ticker(symbol)).history(
            start=datetime.fromtimestamp((start_ms - length) / 1000, UTC),
            end=datetime.fromtimestamp(end_ms / 1000, UTC),
            interval=interval,
            auto_adjust=True,  # for splits and dividends
        )
        bars = []
        for time, *row in frame[["Open", "High", "Low", "Close", "Volume"]].itertuples():
            if timeframe == "1d":
                # Yahoo's days start at midnight of the exchange. Here they all end at 00:00 UTC.
                time = datetime(time.year, time.month, time.day, tzinfo=UTC)
            bars.append(Bar(symbol, int(time.timestamp() * 1000) + step, *(float(v) for v in row)))
        bars = [b for b in bars if start_ms < b.timestamp_ms <= end_ms and b.close == b.close]
        return bars if step == length else aggregate(bars, timeframe)


def _ticker(symbol: str) -> str:
    """BTC/USD is BTC-USD on Yahoo, and EUR/USD is EURUSD=X."""
    pair = split_pair(symbol)
    if pair is None:
        return symbol
    currencies = {"USD", "EUR", "GBP", "JPY", "CHF", "AUD", "CAD", "NZD", "SEK", "NOK", "MXN", "INR", "CNY"}
    return "".join(pair) + "=X" if set(pair) <= currencies else "-".join(pair)
