# Indicators

`gammatrade.indicators` has 19 technical indicators. All of them are incremental: they take one bar at a time and update in constant time, so that a backtest and a live session compute exactly the same values from the same bars, and no indicator can see a bar before the strategy does. Nine of them, SMA, EMA, StdDev, RSI, ATR, ROC, BollingerBands, MACD, and Donchian, also exist in the C++ SDK with the same formulas; see [C++ strategies](cpp.md#indicators).

In a strategy, indicators are created in `on_start` with `self.indicator`, which keeps one copy for each symbol and updates it before each `on_bar`:

```python
from gammatrade import Strategy
from gammatrade.indicators import EMA, MACD, crossed_above


class Example(Strategy):
    def on_start(self):
        self.fast = self.indicator(EMA, 12)
        self.slow = self.indicator(EMA, 48)
        self.macd = self.indicator(MACD, 12, 26, 9)
        self.daily = self.indicator(EMA, 20, timeframe="1d")

    def on_bar(self, bar):
        fast, slow = self.fast[bar.symbol], self.slow[bar.symbol]
        if crossed_above(fast, slow) and self.macd[bar.symbol].histogram > 0:
            ...
```

`on_bar` is first called once every indicator has a value, as the [strategies page](strategies.md#indicators) explains, together with warm-up and indicators on longer timeframes.

## Reading values

| Member | Meaning |
| --- | --- |
| `value` | The latest result; for indicators with several outputs, the first one |
| `[-1]`, `[-2]`, ... | The first output, counted back from the latest; the last 500 results are kept |
| `ready` | Whether there is a result yet |
| `len(indicator)` | How many results there are |
| `.macd`, `.upper`, ... | The latest value of a named output |
| `latest()` | All outputs of the latest result, by name, or `{}` before the first |

Reading `value` or an output before the indicator is ready raises an error rather than returning a number that would mean nothing.

## Crossovers

| Function | True when |
| --- | --- |
| `crossed_above(a, b)` | `a` was at or below `b` on the bar before and is above it now |
| `crossed_below(a, b)` | `a` was at or above `b` on the bar before and is below it now |

`b` is another indicator or a number, as in `crossed_above(rsi, 50)`. Both return `False` until there are two results to compare.

## Averages

| Indicator | Default | First value after | Result |
| --- | --- | --- | --- |
| `SMA(period, source)` | 20 | `period` bars | Simple moving average |
| `EMA(period, source)` | 20 | `period` bars | Exponential moving average with α = 2 / (period + 1), starting from the simple average of the first `period` prices |
| `WMA(period, source)` | 20 | `period` bars | Weights 1, 2, ..., `period`, the newest price weighing most |
| `VWAP(period)` | 20 | `period` bars | Typical price weighted by volume, over the last `period` bars; a rolling average, not one that resets each day |

## Momentum

| Indicator | Default | First value after | Result |
| --- | --- | --- | --- |
| `RSI(period, source)` | 14 | `period + 1` bars | Relative strength index from 0 to 100, with Wilder's smoothing; 50 when the price has not moved |
| `MACD(fast, slow, signal, source)` | 12, 26, 9 | `slow + signal - 1` bars | Outputs `macd` (fast EMA minus slow EMA), `signal` (EMA of `macd`), and `histogram` (their difference). `fast` must be shorter than `slow` |
| `ROC(period, source)` | 10 | `period + 1` bars | Change over `period` bars, in percent |
| `Stochastic(period, smooth_k, smooth_d)` | 14, 3, 3 | `period + smooth_k + smooth_d - 2` bars | Outputs `k`, the smoothed position of the close in the range of the last `period` bars from 0 to 100, and `d`, its average |
| `WilliamsR(period)` | 14 | `period` bars | Position of the close in the range of the last `period` bars, from -100 to 0 |
| `CCI(period)` | 20 | `period` bars | Distance of the typical price from its average, over 0.015 times the mean absolute deviation |

## Volatility and trend

| Indicator | Default | First value after | Result |
| --- | --- | --- | --- |
| `StdDev(period, source)` | 20 | `period` bars | Population standard deviation of the price |
| `BollingerBands(period, deviations, source)` | 20, 2.0 | `period` bars | Outputs `middle` (simple average), `upper`, and `lower`, `deviations` standard deviations away |
| `ATR(period)` | 14 | `period + 1` bars | Average true range, with Wilder's smoothing |
| `ADX(period)` | 14 | `2 × period` bars | Outputs `adx`, the trend strength from 0 to 100, and `plus` and `minus`, the directional indicators |
| `Donchian(period)` | 20 | `period + 1` bars | Outputs `middle`, `upper` (the highest high), and `lower` (the lowest low) of the `period` bars *before* the current one |
| `Keltner(period, multiplier, atr_period)` | 20, 2.0, 10 | the longer of `period` and `atr_period + 1` bars | Outputs `middle` (EMA), `upper`, and `lower`, `multiplier` ATRs away |
| `Supertrend(period, multiplier)` | 10, 3.0 | `period + 1` bars | Outputs `line`, a stop line `multiplier` ATRs from the bar's midpoint that only moves toward the price, and `direction`, 1 in an uptrend and -1 in a downtrend |

Donchian excludes the current bar on purpose. A channel that included it could never be broken, since a bar's high can never be above the highest high of a window that contains it, and therefore `bar.close > donchian.upper` would never be true.

## Volume

| Indicator | Default | First value after | Result |
| --- | --- | --- | --- |
| `OBV()` | | 1 bar | On-balance volume: the volume added on up bars and subtracted on down bars, starting from the first bar's volume |
| `MFI(period)` | 14 | `period + 1` bars | Money flow index from 0 to 100: an RSI of the typical price weighted by volume |

The typical price is `(high + low + close) / 3`. `source` selects which field of the bar a price indicator reads, `"close"` by default; `EMA(20, source="high")` averages the highs.

## Writing an indicator

An indicator subclasses `Indicator` and implements `compute(bar)`, which returns the new result, or `None` while there are not yet enough bars. One that reads a single price per bar can subclass `PriceIndicator` and implement `next(price)` instead, which gives it the `source` argument. An indicator with several results lists their names in `outputs` and returns a tuple in the same order:

```python
from collections import deque

from gammatrade.indicators import Indicator


class Range(Indicator):
    """Highest high minus lowest low, and their midpoint, over a number of bars."""

    outputs = ("width", "middle")

    def __init__(self, period: int = 20) -> None:
        super().__init__()
        self._bars = deque(maxlen=period)

    def compute(self, bar):
        self._bars.append(bar)
        if len(self._bars) < self._bars.maxlen:
            return None
        high = max(b.high for b in self._bars)
        low = min(b.low for b in self._bars)
        return high - low, (high + low) / 2
```

```python
self.range = self.indicator(Range, 30)
...
if self.range[bar.symbol].width > 0.05 * bar.close:
    ...
```

The built-in indicators sum with `math.fsum`, and the C++ versions with compensated summation, so that long runs do not accumulate rounding errors and both give the same results.
