# Writing strategies

A strategy is a subclass of `gammatrade.Strategy`. It reacts to events by overriding a few methods and acts through a small set of helpers for orders, positions, and indicators. The same class runs unchanged in a backtest, in AlphaVerify, in a paper session, and in a live session, because the helpers talk to whichever engine is running it.

```python
from gammatrade import Bar, Strategy
from gammatrade.indicators import ATR, Donchian


class Breakout(Strategy):
    """Buys a new 48-bar high with a stop three ATRs below the price."""

    period = 48
    stop_atrs = 3.0
    risk = 0.01

    def on_start(self) -> None:
        self.channel = self.indicator(Donchian, self.period)
        self.atr = self.indicator(ATR, 14)

    def on_bar(self, bar: Bar) -> None:
        channel, atr = self.channel[bar.symbol], self.atr[bar.symbol]
        if not self.position(bar.symbol).is_open and bar.close > channel.upper:
            stop = bar.close - self.stop_atrs * atr.value
            self.buy(
                bar.symbol, self.size_by_risk(bar.symbol, stop, self.risk), trailing_stop=0.1, stop_loss=stop
            )
        elif bar.close < channel.lower:
            self.close(bar.symbol)
```

## Parameters

Public class attributes that hold a `bool`, `int`, `float`, or `str` are parameters. Each run can change them without editing the file:

```python
Breakout(period=20)  # in Python
```

```bash
gammatrade backtest breakout.py --param period=20  # on the command line
```

```toml
[params]                                           # in gammatrade.toml
period = 20
```

Values given as text are converted to the type of the default, so `--param stop_atrs=2` becomes the float `2.0`. An unknown name is an error that lists the parameters the class does have, which catches typos before a long run starts. Attributes whose names start with an underscore, and `name` and `history`, are not parameters. `history = 200` sets how many past bars `self.bars[symbol]` keeps.

## Events

| Method | Called |
| --- | --- |
| `on_start()` | Once before the first bar. Create indicators here |
| `on_bar(bar)` | When a bar closes, once all indicators of its symbol have enough bars |
| `on_tick(tick)` | On every trade in paper and live sessions. Backtests on bars do not call it |
| `on_book(book)` | When a Level-2 order book arrives, in live sessions started with `--stream-books` |
| `on_data(event)` | When an external data source has a new `DataEvent` |
| `on_order(report)` | When an order is accepted, filled, cancelled, expired, or refused |
| `on_stop()` | Once at the end |
| `save_state()` / `load_state(state)` | When a session is stopped and continued; see [Saved state](#saved-state) |

All bars that close at the same time are processed together: the engine fills waiting orders first, then the indicators of every symbol are updated, and only then is `on_bar` called for each symbol. A strategy that trades several symbols can therefore compare them inside `on_bar` without seeing one symbol's bar before another's. [Orders and fills](orders-and-fills.md#fills-in-a-backtest) lists the steps in full.

## Orders

`buy` and `sell` choose the order type from the arguments they get:

| Arguments | Order type |
| --- | --- |
| neither `limit` nor `stop` | `MARKET` |
| `limit=` | `LIMIT`: at that price or better |
| `stop=` | `STOP`: a market order once the price reaches the stop |
| `limit=` and `stop=` | `STOP_LIMIT`: a limit order once the price reaches the stop |

```python
self.buy("BTC/USD", 0.5)  # at the market
self.buy("BTC/USD", 0.5, limit=60_000)  # at 60,000 or less
self.sell("BTC/USD", 0.5, stop=58_000)  # once it falls to 58,000
self.buy("BTC/USD", 0.5, stop=63_000, limit=63_200)  # a breakout, but no higher than 63,200
self.buy("AAPL", 10, limit=190, time_in_force=TimeInForce.DAY)
self.buy("ETH/USD", 2, limit=3_000, post_only=True)  # only if it would wait in the book
```

Every helper returns the first `Report` at once, so a refusal can be checked on the spot:

```python
report = self.buy(bar.symbol, quantity)
if report.status is OrderStatus.REJECTED:
    print(report.reject_reason.name, report.message)
```

| Helper | Does |
| --- | --- |
| `buy(symbol, quantity, ...)`, `sell(symbol, quantity, ...)` | Send an order. Without `allow_short`, `sell` sells at most what is held |
| `close(symbol)` | Closes the whole position with a reduce-only market order. Returns `None` if there is nothing to close or a close is already under way |
| `cancel(order)` | Cancels an order, given as an `Order`, a `Report`, or its id |
| `amend(order, quantity=, limit=, stop=)` | Changes a waiting order in place. A value of 0 leaves that field as it is |
| `set_exits(symbol, stop_loss=, take_profit=, trailing_stop=)` | Replaces the exits of an open position. Returns `False` if there is none |
| `open_orders(symbol=None)` | Orders that are still waiting |

### Exits

`buy` and `sell` accept exits for the position they open. The engine watches them on every bar or tick, so the strategy does not have to:

```python
self.buy(
    bar.symbol,
    quantity,
    stop_loss=bar.close * 0.95,  # closes if the price falls 5%
    take_profit=bar.close * 1.10,  # closes if it rises 10%
    trailing_stop=0.03,  # closes 3% below the best price since entry
)
```

`stop_loss` and `take_profit` are prices, and `trailing_stop` is a fraction. An exit on the wrong side of the price is refused, since it would close the position the moment it opened. How exits fill inside a bar, and which one wins when both are reached, is described in [Orders and fills](orders-and-fills.md#inside-the-bar).

In a live session, the stop loss is also placed at the venue as a real stop order wherever the venue supports one, so it protects the position even if the session's process dies. See [Paper and live trading](live.md#stop-losses-at-the-venue).

## Account and sizing

| Member | Returns |
| --- | --- |
| `position(symbol)` | A `Position`. Its `quantity` is 0 if there is none and negative when short |
| `portfolio` | A `Portfolio` snapshot: cash, equity, drawdown, commission, halt state |
| `equity` | Cash plus the value of every position |
| `size(symbol, fraction)` | The quantity worth `fraction` of the equity at the last price. `1.0` leaves 0.2% for costs |
| `size_by_risk(symbol, stop_loss, risk=0.01)` | The quantity that loses `risk` of the equity if the price reaches `stop_loss`, but never more than the free equity can pay for |
| `bars[symbol]` | The last `history` bars of the symbol, oldest first |

`size_by_risk` is how the built-in `donchian_breakout` and `trend_momentum` strategies size their trades. Because the loss at the stop is fixed, a wider stop leads to a smaller position, which keeps the risk of each trade the same across symbols with very different volatility.

## Indicators

`indicator(kind, *args, **kwargs)` creates an indicator for every symbol the strategy trades. It returns a wrapper that is indexed by symbol:

```python
def on_start(self) -> None:
    self.rsi = self.indicator(RSI, 14)
    self.bands = self.indicator(BollingerBands, 20, deviations=2.5)


def on_bar(self, bar: Bar) -> None:
    rsi = self.rsi[bar.symbol]
    rsi.value  # the latest result
    rsi[-2]  # the one before
    bands = self.bands[bar.symbol]
    bands.upper, bands.middle, bands.lower
```

Indicators are updated before each `on_bar`, and `on_bar` is not called for a symbol until all of its indicators have a value. A strategy can therefore read `.value` without checking whether there is one yet. The first bars of a backtest only fill the indicators, unless `backtest(..., warm_up=earlier_bars)` provides earlier bars for that; paper and live sessions load 500 past bars before they start.

`crossed_above(a, b)` and `crossed_below(a, b)` tell whether `a` crossed `b` on the latest bar, where `b` is another indicator or a number:

```python
if crossed_above(self.fast[bar.symbol], self.slow[bar.symbol]):
    ...
if crossed_below(self.rsi[bar.symbol], 30):
    ...
```

`indicator_values(symbol)` returns the latest value of every indicator by name, such as `{"ema_12": 61203.4, "rsi_14": 58.1}`. Paper and live sessions log it with every bar.

[Indicators](indicators.md) lists all 19 and shows how to write your own.

### On longer timeframes

`timeframe=` calculates an indicator from longer bars than the strategy receives. The wrapper builds those bars from the shorter ones and updates the indicator only when a longer bar is complete:

```python
def on_start(self) -> None:
    self.trend = self.indicator(EMA, 50, timeframe="1d")  # on daily bars
    self.entry = self.indicator(RSI, 14)  # on the strategy's own bars


def on_bar(self, bar: Bar) -> None:
    if bar.close > self.trend[bar.symbol].value and self.entry[bar.symbol].value < 30:
        self.buy(bar.symbol, self.size(bar.symbol, 0.5))
```

A longer bar counts only once it has closed, so the daily EMA on a 1-hour strategy uses yesterday's close until today's daily bar is complete. This is what prevents a multi-timeframe strategy from seeing the rest of the day early.

## External data

A strategy can react to data other than prices, such as weather, economic releases, or sentiment. `data_sources()` returns the sources to use, and `on_data` receives their events:

```python
from gammatrade import DataEvent, OpenMeteoAdapter, Strategy


class ColdSpell(Strategy):
    threshold = -5.0

    def data_sources(self):
        return [OpenMeteoAdapter(latitude=40.71, longitude=-74.01)]

    def on_data(self, event: DataEvent) -> None:
        self.cold = event.values["temperature_celsius"] < self.threshold
```

In a paper or live session the sources are polled while the session runs. In a backtest the command line replays the history of every source that implements `fetch_events`, in time order, so an event reaches `on_data` only once its timestamp has passed. `OpenMeteoAdapter` reads current weather only and has no history, so this strategy, like the complete version in `examples/weather.py`, can be paper traded but not backtested; a CSV of past observations through `csv_events` fills that gap. [Market and external data](data.md#external-data) shows how to write a source and how to backtest with events from a CSV file.

## Order books

Live sessions started with `gammatrade live --stream-books` receive Level-2 books in `on_book`:

```python
def on_book(self, book: OrderBook) -> None:
    if book.imbalance(depth=5) > 0.6 and book.spread_bps < 5:
        self.buy(book.symbol, 0.1, limit=book.best_bid, post_only=True)
```

See [Orders and fills](orders-and-fills.md#order-books) for how the engine uses the books it receives.

## Saved state

A paper or live session saves the engine's state, the positions, and the fills after every change, so it can be stopped and continued. Indicators and `self.bars` need no saving, because they are filled again from past prices when the session restarts. Anything else the strategy keeps, such as a counter or the time of its last trade, should be returned by `save_state` as something JSON can hold:

```python
def save_state(self):
    return {"last_entry_ms": self.last_entry_ms}


def load_state(self, state):
    self.last_entry_ms = state["last_entry_ms"]
```

`load_state` is called after `on_start`.

## Splitting large orders

`gammatrade.execution` provides schedules that split one large order into smaller ones over several bars, which reduces the price impact of the order: `TWAP` (equal parts), `VWAP` (parts that follow a volume profile), and `POV` (each part a fixed share of the bar's volume). An `AlgoExecutor` runs them inside a strategy:

```python
from gammatrade import Side, Strategy
from gammatrade.execution import TWAP, AlgoExecutor


class Accumulate(Strategy):
    def on_start(self) -> None:
        self.algos = AlgoExecutor(self)

    def on_bar(self, bar) -> None:
        if not self.algos.active and not self.position(bar.symbol).is_open:
            self.algos.submit(TWAP(bar.symbol, Side.BUY, 10.0, slices=5))
        self.algos.on_bar(bar)

    def on_order(self, report) -> None:
        self.algos.on_order(report)

    def save_state(self):
        return self.algos.save_state()

    def load_state(self, state) -> None:
        self.algos.load_state(state)
```

| Schedule | Parameters | Each part |
| --- | --- | --- |
| `TWAP` | `slices=10`, `interval_ms=0` | The quantity that is neither filled nor still waiting, divided by the parts left |
| `VWAP` | `profile=(...)`, `interval_ms=0` | The same quantity times this step's share of the profile weight still ahead |
| `POV` | `participation_rate=0.1`, `max_slice=0`, `min_slice=0` | At most `participation_rate` of the bar's volume, and at most `max_slice` if set |

All three also accept `limit_offset_bps`, which sends limit orders that many basis points better than the close instead of market orders, and `post_only`. Since the schedule counts what was sent and what was filled, continuing a session never sends a part twice.

## Built-in strategies

Four example strategies ship with the package. They exist to show the API and to have something to run; they are not meant to be profitable.

| Name | Idea | Parameters |
| --- | --- | --- |
| `sma_crossover` | Holds an asset while its fast moving average is above the slow one | `fast=20`, `slow=50`, `allocation=0.45` |
| `bollinger_reversion` | Buys below the lower Bollinger band when the RSI is low, and sells at the average | `period=24`, `deviations=2.0`, `oversold=30.0`, `stop_loss=0.04`, `allocation=0.45` |
| `donchian_breakout` | Buys a new high, with a stop a few ATRs behind | `period=48`, `atr_period=14`, `stop_atrs=3.0`, `risk=0.01` |
| `trend_momentum` | Buys strong moves in an uptrend and takes profit at a multiple of the risk | `fast=12`, `slow=48`, `entry_rsi=60.0`, `stop_atrs=2.0`, `reward=2.0`, `risk=0.01` |

`gammatrade strategies` lists them, together with any strategy that installed packages register.

## Loading a strategy

Every command and `gammatrade.load_strategy` accept the same ways of naming a strategy:

| Form | Example |
| --- | --- |
| Built-in or registered name | `sma_crossover` |
| Python file | `momentum.py` |
| A class in a file with several | `strategies.py:Breakout` |
| A class in an importable module | `mypackage.strategies:Breakout` |
| Compiled C++ library | `trend.so:trend`, or `trend.so` if it holds one strategy |

```python
from gammatrade import load_strategy

strategy = load_strategy("momentum.py", fast=8)
```

## Examples

The `examples/` folder holds complete strategies:

| File | Shows |
| --- | --- |
| `quickstart.py` | A backtest, a report, and a parameter search from Python |
| `momentum_rotation.py` | Ranking seven ETFs on daily Yahoo Finance bars and holding the strongest few, changed once a month |
| `pairs.py`, `pairs.toml` | A long-short pair trade on KO and PEP, with short selling enabled |
| `grid.py` | A grid of resting limit orders |
| `weather.py` | Trading natural gas on New York temperatures from Open-Meteo |
| `cpp/` | C++ versions, a C++ risk rule and execution model, and a C++ market adapter; see [C++ strategies](cpp.md) |
