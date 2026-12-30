# Market and external data

A strategy sees two kinds of data. *Market data* is prices: bars for backtests, and ticks and order books for live sessions. *External data* is everything else a strategy might act on, such as weather, economic releases, or sentiment scores, delivered as timestamped `DataEvent`s. Both come through adapters, so a new provider means one class, not changes throughout the library.

## What each mode receives

| Data | Backtests, optimization, AlphaVerify | Paper sessions | Live sessions |
| --- | --- | --- | --- |
| OHLCV bars (`on_bar`) | Yes | Yes, built from live trades | Yes, built from live trades |
| Trades and quotes (`on_tick`) | No | Yes | Yes |
| Level-2 order books (`on_book`) | No | No | With `--stream-books`, on venues that provide them |
| External events (`on_data`) | Yes, from sources with a history | Yes | Yes |

Historical downloads are OHLCV bars only, at the timeframe of the run. A backtest replays those bars and any external events; it does not replay individual trades or order books, so a strategy that depends on `on_tick` or `on_book` can only be tried in a paper or live session.

### Using your own data

| Data | How |
| --- | --- |
| Bars | A [CSV file](#from-a-csv-file), a [data frame](#from-a-data-frame), or a [market adapter](#a-market-data-source) of your own |
| External events | A [CSV or JSON Lines file](#events-from-a-file) through `csv_events`, or an [external adapter](#an-external-data-source) |
| Live trades and order books | A venue of your own, whose `stream` yields ticks and whose `stream_order_books` yields books; see [Extending GammaTrade](extending.md#venues) |

Recorded tick or order-book data cannot be replayed in a backtest yet. A store for such datasets is on the [roadmap](roadmap.md).

## Historical bars

### From a venue

Every command downloads bars from the venue named by `--source` (or `source` in `gammatrade.toml`), which is `coinbase` by default:

```bash
gammatrade backtest --symbols BTC/USD,ETH/USD --timeframe 4h --start 2025-01-01
gammatrade backtest examples/momentum_rotation.py --source yahoo --timeframe 1d --start 2020-01-01 --symbols SPY,QQQ,TLT,GLD
gammatrade backtest --source alpaca --symbols AAPL,MSFT --start 2026-01-01
```

Without `--start`, a run covers the last 180 days, or as far back as the venue keeps bars of that timeframe. Only complete bars are used, so a run never includes the bar that is still forming.

From Python, `load_bars` does the same:

```python
from gammatrade import load_bars

bars = load_bars(
    ["BTC/USD", "ETH/USD"], source="coinbase", timeframe="1h", start="2025-01-01", end="2025-07-01"
)
```

Dates are read in UTC unless they say otherwise. A date means midnight at its start, and a run includes the bars that close after `start` and up to `end`, so `end="2025-07-01"` stops with the bar that closes at the start of July 1. The result is a list of `Bar`s sorted by time and then by symbol.

Any CCXT exchange works as a source, as do `alpaca`, `ib`, `oanda`, and `yahoo`. The [venue table](venues.md) lists what each one has, including how far back Yahoo Finance keeps intraday bars.

### The cache

Every downloaded bar is stored in `~/.gammatrade/bars.db`, a SQLite file, together with the ranges that have been downloaded. A later run downloads only the gaps, so a repeated backtest, an optimization, or a verification over the same period needs no network at all.

The newest bar of a download is asked for again on the next run, since a venue may still be filling it in. Venues that adjust old prices for splits and dividends, which are Yahoo Finance and Alpaca's stock bars, are handled separately: before filling a gap, the cache compares its five newest bars with a fresh download, and if the prices have changed it discards everything it had for that symbol and downloads the whole range again. Mixing adjusted and unadjusted prices would otherwise create false jumps at the boundary.

`--no-cache` ignores the cache for one run. `GAMMATRADE_HOME` moves it, along with sessions and verification records.

### From a CSV file

```bash
gammatrade backtest --csv prices.csv
gammatrade download --symbols BTC/USD --timeframe 1d --start 2024-01-01 -o btc.csv   # writes one
```

The file needs a header with a time column and a `close` column (or `price`). `open`, `high`, `low`, `volume`, and `symbol` are optional; a missing open, high, or low is taken to be the close.

| Column | Accepted |
| --- | --- |
| Time | `timestamp_ms`, `timestamp`, `datetime`, `date`, or `time`; as seconds, milliseconds, or an ISO date |
| Symbol | `symbol`. A file without it uses the one symbol given by `--symbols`, or else the file name |

Column names are not case-sensitive. The time is taken as the moment the bar **closed**, the same convention the rest of the library uses; a file stamped with opening times would make every signal one bar early. Each row is checked: prices must be positive and finite, `low` must be at or below `open` and `close`, `high` at or above them, and a symbol cannot appear twice at the same time. A failed check names the row.

From Python, `gammatrade.data.read_csv(path, symbol=None)` reads such a file and `write_csv(bars, path)` writes one.

### From a data frame

```python
from gammatrade.data import bars_from_dataframe

bars = bars_from_dataframe(frame, symbol="SPY")
```

`bars_from_dataframe` accepts a pandas or Polars data frame with the same columns as a CSV file. A pandas date index is used as the time.

### Longer bars from shorter ones

```python
from gammatrade.data import aggregate

daily = aggregate(hourly_bars_of_one_symbol, "1d")
```

`aggregate` merges the bars of one symbol into longer ones and leaves out an unfinished last bar. Strategies rarely need it, since `indicator(..., timeframe="1d")` does the same inside a strategy.

### Made-up prices

```bash
gammatrade backtest --source synthetic
```

`synthetic_bars(symbols, count=2000, timeframe="1h", seed=1)` generates a random walk that starts at 100 on 2025-01-01. It needs no network, which makes it useful for tests and demonstrations, but results on it say nothing about a strategy. AlphaVerify does not save a verification record for a run on synthetic data, so such a run cannot satisfy the real-money gate.

## Live prices

Paper and live sessions stream prices with `MarketAdapter.stream`, which yields a `Tick` for each trade or quote. The session builds bars of the strategy's timeframe from those ticks and calls `on_bar` when each one closes. With `--stream-books`, venues that provide Level-2 data also send `OrderBook`s to `on_book`.

## External data

External data reaches a strategy as `DataEvent(source, timestamp_ms, values)`. There are two ways to add a source: name it on the command line or in `gammatrade.toml`, or return it from the strategy's `data_sources()`.

```bash
gammatrade backtest --external csv_events:path=macro.csv
gammatrade paper --external open_meteo:latitude=51.5,longitude=-0.13
```

```toml
external = ["csv_events:path=macro.csv", { use = "open_meteo", latitude = 51.5, longitude = -0.13 }]
```

### Built-in sources

| Name | Parameters | Provides |
| --- | --- | --- |
| `csv_events` | `path`, `source`, `time_column` | Past events from a CSV or JSON Lines file, for backtests and verification |
| `open_meteo` | `latitude=40.7128`, `longitude=-74.006`, `interval=900` | Current weather from Open-Meteo, which needs no key, every `interval` seconds |

`open_meteo` events carry `temperature_celsius`, `humidity_percent`, `precipitation_mm`, `wind_speed_kmh`, and `weather_code`. They describe the weather now, so the source serves paper and live sessions only. Backtesting a weather strategy needs a file of past observations through `csv_events`.

### Events from a file

A CSV file needs a time column, `timestamp_ms`, `timestamp`, `time`, or `date` (or the one named by `time_column`). Every other column becomes a value; numbers, `true`, and `false` are converted, and anything else stays text. An optional `source` column names the source of each row, and otherwise the file name does:

```text
timestamp,cpi_yoy,surprise
2025-01-15T13:30:00Z,2.9,0.1
2025-02-12T13:30:00Z,3.0,0.2
```

A JSON Lines file (`.jsonl` or `.ndjson`) holds one object per line with a time field and either a `values` object or the values at the top level.

```python
from gammatrade import load_events_csv, backtest

events = load_events_csv("macro.csv", source="cpi")
result = backtest(strategy, bars, events=events)
```

### How events are timed in a backtest

Events are replayed in order of their timestamps. Before each bar, every event stamped at or before the bar's closing time reaches `on_data`, and only then does `on_bar` run. A strategy therefore never sees an observation before the time it says it became known. This places one obligation on the data: the timestamp has to be the time the value was *published*, not the period it describes. A March inflation figure released on April 10 belongs at April 10.

Before the first bar, the command line also loads earlier events, a year of them by default, or the whole file for `csv_events`, so a strategy starts knowing what was known at that point. AlphaVerify's `signal_ablation` check also reruns the strategy without its events and with their timing shuffled, to test whether the external data actually contributes; see [AlphaVerify](verify.md#validity).

## Writing an adapter

### A market data source

A `MarketAdapter` provides bars and, for live sessions, ticks:

```python
from collections.abc import AsyncIterator, Sequence

from gammatrade import Bar, MarketAdapter, Tick


class MyFeed(MarketAdapter):
    name = "myfeed"

    def fetch_bars(self, symbol: str, timeframe: str, start_ms: int, end_ms: int) -> Sequence[Bar]:
        """Complete bars closing after start_ms and up to end_ms, oldest first."""
        ...

    async def stream(self, symbols: Sequence[str]) -> AsyncIterator[Tick]:
        """Live ticks until the connection closes."""
        ...
        yield tick
```

`adjusts(symbol)` tells the cache whether old prices can change after splits or dividends, and `history_ms(timeframe)` how far back bars go. A market adapter becomes usable by name once it is part of a venue; see [Extending GammaTrade](extending.md#venues).

### An external data source

An `ExternalAdapter` implements `fetch()` to be polled every `interval` seconds, or overrides `stream()` for a source that pushes data. To work in backtests too, it implements `fetch_events(start_ms, end_ms)`. Its public class attributes are parameters, as with strategies:

```python
import time

from gammatrade import DataEvent, ExternalAdapter


class Sentiment(ExternalAdapter):
    name = "sentiment"
    interval = 300.0
    topic = "bitcoin"

    async def fetch(self) -> DataEvent | None:
        score = await read_score(self.topic)  # your own code
        return DataEvent(self.name, int(time.time() * 1000), {"score": score})

    def fetch_events(self, start_ms: int, end_ms: int):
        return [DataEvent(self.name, t, {"score": s}) for t, s in read_history(self.topic, start_ms, end_ms)]
```

```bash
gammatrade backtest --external sentiment.py:Sentiment
gammatrade paper --external sentiment.py:Sentiment:topic=ethereum
```

Installed packages can register sources under the `gammatrade.external_adapters` entry point, after which they are found by name.
