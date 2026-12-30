import datetime
import time

import pytest

from gammatrade import Bar, load_bars
from gammatrade.data import BarCache, aggregate, bars_from_dataframe, read_csv, synthetic_bars, write_csv
from gammatrade.venues.base import Venue

HOUR = 3_600_000


class CountingVenue(Venue):
    name = "counting"

    def __init__(self):
        self.requests = []

    def fetch_bars(self, symbol, timeframe, start_ms, end_ms):
        self.requests.append((start_ms, end_ms))
        first = start_ms // HOUR + 1
        return [Bar(symbol, h * HOUR, h, h, h, h, 1) for h in range(first, end_ms // HOUR + 1)]


@pytest.fixture
def venue(monkeypatch):
    found = CountingVenue()
    monkeypatch.setattr("gammatrade.venues.create_venue", lambda name, sandbox=True: found)
    return found


def test_nothing_is_downloaded_twice(venue):
    first = load_bars("X", "counting", "1h", "2026-01-05", "2026-01-10")
    assert len(first) == 5 * 24
    assert load_bars("X", "counting", "1h", "2026-01-05", "2026-01-10") == first
    assert len(venue.requests) == 1
    # Only the missing days on both sides
    longer = load_bars("X", "counting", "1h", "2026-01-04", "2026-01-11")
    assert len(longer) == 7 * 24
    assert sum(b - a for a, b in venue.requests) == 7 * 24 * HOUR


def test_unfinished_bars_are_left_out(venue):
    bars = load_bars("X", "counting", "1h")
    assert bars[-1].timestamp_ms <= time.time() * 1000


@pytest.mark.parametrize(
    ("start", "end"), [("2026-02-01", "2026-01-01"), ("2999-01-01", None), ("not a date", None)]
)
def test_bad_dates(venue, start, end):
    with pytest.raises(ValueError):
        load_bars("X", "counting", "1h", start, end)


def test_aggregate():
    bars = [Bar("X", h * HOUR, h, h + 1, h - 1, h + 0.5, 10) for h in range(1, 9)]
    assert aggregate(bars, "4h") == [
        Bar("X", 4 * HOUR, 1, 5, 0, 4.5, 40),
        Bar("X", 8 * HOUR, 5, 9, 4, 8.5, 40),
    ]


def test_csv_round_trip(tmp_path):
    bars = synthetic_bars(count=20)
    assert write_csv(bars, tmp_path / "bars.csv") == 40
    assert read_csv(tmp_path / "bars.csv") == bars


def test_csv_from_elsewhere(tmp_path):
    file = tmp_path / "x.csv"
    file.write_text("Date,Open,High,Low,Close,Volume\n2026-01-02,1,3,1,2,5\n2026-01-01,1,1,1,1,5\n")
    bars = read_csv(file, "AAPL")
    assert [b.close for b in bars] == [1, 2]
    with pytest.raises(ValueError, match="symbol"):
        read_csv(file)
    file.write_text("Date,Close\n2026-01-01,abc\n")
    with pytest.raises(ValueError, match="row 1"):
        read_csv(file, "AAPL")


def test_dataframe():
    pd = pytest.importorskip("pandas")
    frame = pd.DataFrame(
        {"Open": [1.0], "High": [2.0], "Low": [0.5], "Close": [1.5], "Volume": [9]},
        index=pd.DatetimeIndex(["2026-01-01"], name="Date"),
    )
    (bar,) = bars_from_dataframe(frame, "AAPL")
    assert (bar.symbol, bar.open, bar.close, bar.time.isoformat()) == (
        "AAPL",
        1,
        1.5,
        "2026-01-01T00:00:00+00:00",
    )


def test_cache_survives(tmp_path):
    venue = CountingVenue()
    for _ in range(2):
        cache = BarCache(tmp_path / "c.db")
        cache.get("s", "X", "1h", 0, 10 * HOUR, lambda a, b: venue.fetch_bars("X", "1h", a, b))
    assert len(venue.requests) == 1


class Adjusted(CountingVenue):
    """Prices before a split are divided, as data providers do."""

    factor = 1.0

    def adjusts(self, symbol):
        return True

    def fetch_bars(self, symbol, timeframe, start_ms, end_ms):
        bars = super().fetch_bars(symbol, timeframe, start_ms, end_ms)
        return [Bar(b.symbol, b.timestamp_ms, *[b.open * self.factor] * 4, 1) for b in bars]


def test_a_split_replaces_the_cached_bars(monkeypatch):
    venue = Adjusted()
    monkeypatch.setattr("gammatrade.venues.create_venue", lambda name, sandbox=True: venue)
    load_bars("X", "counting", "1h", "2026-01-05", "2026-01-10")
    venue.factor = 0.5
    bars = load_bars("X", "counting", "1h", "2026-01-05", "2026-01-12")
    assert len(bars) == 7 * 24
    assert all(b.close == 0.5 * b.timestamp_ms // HOUR for b in bars if b.timestamp_ms // HOUR % 2 == 0)
    # Nothing changed since, so only a few bars are compared
    venue.requests.clear()
    load_bars("X", "counting", "1h", "2026-01-05", "2026-01-13")
    assert sum(b - a for a, b in venue.requests) <= 30 * HOUR


def test_the_default_start_is_what_the_venue_has(venue, monkeypatch):
    monkeypatch.setattr(venue, "history_ms", lambda timeframe: 10 * 24 * HOUR)
    assert len(load_bars("X", "counting", "1h")) == 240
    monkeypatch.setattr(venue, "fetch_bars", lambda *args: [])
    with pytest.raises(ValueError, match="only keeps the last 10 days"):
        load_bars("Y", "counting", "1h", "2020-01-01")


def test_a_missing_price_names_the_row():
    frame = pytest.importorskip("pandas").DataFrame(
        {"date": [datetime.date(2026, 1, 1), datetime.date(2026, 1, 2)], "close": [1.0, float("nan")]}
    )
    with pytest.raises(ValueError, match="row 2: a price is missing"):
        bars_from_dataframe(frame, "X")
    assert bars_from_dataframe(frame[:1], "X")[0].time.isoformat() == "2026-01-01T00:00:00+00:00"
