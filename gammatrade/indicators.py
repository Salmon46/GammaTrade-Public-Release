"""Technical indicators that take one bar at a time.

``value`` is the latest result. ``indicator[-1]`` is the same, ``indicator[-2]`` the one before.
They have no value until they have seen enough bars, which ``ready`` tells.
"""

from __future__ import annotations

import math
from collections import deque
from typing import ClassVar

from gammatrade.core.models import Bar


class Indicator:
    """Base class. Implement `compute`, and list the names if there is more than one result.

    Results are None until the indicator has enough bars.
    """

    outputs: ClassVar[tuple[str, ...]] = ("value",)
    history = 500  # results kept for indexing

    def __init__(self) -> None:
        self._results: deque[tuple[float, ...]] = deque(maxlen=self.history)

    def compute(self, bar: Bar) -> float | tuple[float, ...] | None:
        raise NotImplementedError

    def update(self, bar: Bar) -> None:
        result = self.compute(bar)
        if result is not None:
            self._results.append(result if isinstance(result, tuple) else (result,))

    @property
    def ready(self) -> bool:
        return bool(self._results)

    @property
    def value(self) -> float:
        return self[-1]

    def __getitem__(self, index: int) -> float:
        """The first output, counted back from the end: -1 is the latest."""
        return self._results[index][0]

    def __len__(self) -> int:
        return len(self._results)

    def __getattr__(self, name: str) -> float:
        # Extra outputs, such as MACD's ``signal``
        if name in type(self).outputs:
            if not self._results:
                raise ValueError(f"{type(self).__name__} needs more bars")
            return self._results[-1][self.outputs.index(name)]
        raise AttributeError(f"{type(self).__name__} has no attribute {name!r}")

    def latest(self) -> dict[str, float]:
        """All outputs by name, or an empty dict before the first result."""
        return dict(zip(self.outputs, self._results[-1], strict=True)) if self._results else {}


class PriceIndicator(Indicator):
    """An indicator of one price per bar: the close, unless ``source`` names another field."""

    def __init__(self, source: str = "close") -> None:
        super().__init__()
        self.source = source

    def compute(self, bar: Bar) -> float | tuple[float, ...] | None:
        return self.next(getattr(bar, self.source))

    def next(self, price: float) -> float | tuple[float, ...] | None:
        raise NotImplementedError


class _Window:
    """Fixed-length rolling window of recent values."""

    def __init__(self, period: int) -> None:
        if period < 1:
            raise ValueError("period must be at least 1")
        self.period = period
        self.values: deque[float] = deque(maxlen=period)

    def push(self, value: float) -> bool:
        self.values.append(value)
        return len(self.values) == self.period

    @property
    def mean(self) -> float:
        return math.fsum(self.values) / len(self.values)

    @property
    def deviation(self) -> float:
        mean = self.mean
        return math.sqrt(math.fsum((v - mean) ** 2 for v in self.values) / len(self.values))


class _Smoothed:
    """An exponential average that starts from the plain average of the first values."""

    def __init__(self, period: int, alpha: float | None = None) -> None:
        self._start = _Window(period)
        self._alpha = 2 / (period + 1) if alpha is None else alpha
        self.value: float | None = None

    def push(self, value: float) -> float | None:
        if self.value is not None:
            self.value += self._alpha * (value - self.value)
        elif self._start.push(value):
            self.value = self._start.mean
        return self.value


def _wilder(period: int) -> _Smoothed:
    return _Smoothed(period, 1 / period)


# Averages


class SMA(PriceIndicator):
    """Simple moving average."""

    def __init__(self, period: int = 20, source: str = "close") -> None:
        super().__init__(source)
        self._window = _Window(period)

    def next(self, price: float) -> float | None:
        return self._window.mean if self._window.push(price) else None


class EMA(PriceIndicator):
    """Exponential moving average."""

    def __init__(self, period: int = 20, source: str = "close") -> None:
        super().__init__(source)
        self._average = _Smoothed(period)

    def next(self, price: float) -> float | None:
        return self._average.push(price)


class WMA(PriceIndicator):
    """Average that weighs the newest price the most, falling off in equal steps."""

    def __init__(self, period: int = 20, source: str = "close") -> None:
        super().__init__(source)
        self._window = _Window(period)
        self._total = period * (period + 1) / 2

    def next(self, price: float) -> float | None:
        if not self._window.push(price):
            return None
        return math.fsum(i * v for i, v in enumerate(self._window.values, 1)) / self._total


class VWAP(Indicator):
    """Average price weighted by volume, over a number of bars."""

    def __init__(self, period: int = 20) -> None:
        super().__init__()
        self._traded, self._volume = _Window(period), _Window(period)

    def compute(self, bar: Bar) -> float | None:
        self._traded.push(bar.typical * bar.volume)
        if not self._volume.push(bar.volume):
            return None
        volume = math.fsum(self._volume.values)
        return math.fsum(self._traded.values) / volume if volume > 0 else bar.typical


# Momentum


class RSI(PriceIndicator):
    """Relative strength index, 0 to 100."""

    def __init__(self, period: int = 14, source: str = "close") -> None:
        super().__init__(source)
        self._gain, self._loss = _wilder(period), _wilder(period)
        self._previous: float | None = None

    def next(self, price: float) -> float | None:
        previous, self._previous = self._previous, price
        if previous is None:
            return None
        gain = self._gain.push(max(price - previous, 0.0))
        loss = self._loss.push(max(previous - price, 0.0))
        if gain is None or loss is None:
            return None
        return 100 * gain / (gain + loss) if gain + loss > 0 else 50.0


class MACD(PriceIndicator):
    """Difference between a fast and a slow EMA, its own average ``signal``, and the ``histogram``."""

    outputs = ("macd", "signal", "histogram")

    def __init__(self, fast: int = 12, slow: int = 26, signal: int = 9, source: str = "close") -> None:
        super().__init__(source)
        if fast >= slow:
            raise ValueError("fast must be shorter than slow")
        self._fast, self._slow, self._signal = _Smoothed(fast), _Smoothed(slow), _Smoothed(signal)

    def next(self, price: float) -> tuple[float, float, float] | None:
        fast, slow = self._fast.push(price), self._slow.push(price)
        if fast is None or slow is None:
            return None
        signal = self._signal.push(fast - slow)
        return None if signal is None else (fast - slow, signal, fast - slow - signal)


class ROC(PriceIndicator):
    """Change over a number of bars, in percent."""

    def __init__(self, period: int = 10, source: str = "close") -> None:
        super().__init__(source)
        self._window = _Window(period + 1)

    def next(self, price: float) -> float | None:
        if not self._window.push(price):
            return None
        return 100 * (price / self._window.values[0] - 1)


class Stochastic(Indicator):
    """Where the close lies in the recent range, 0 to 100: ``k``, and its average ``d``."""

    outputs = ("k", "d")

    def __init__(self, period: int = 14, smooth_k: int = 3, smooth_d: int = 3) -> None:
        super().__init__()
        self._high, self._low = _Window(period), _Window(period)
        self._k, self._d = _Window(smooth_k), _Window(smooth_d)

    def compute(self, bar: Bar) -> tuple[float, float] | None:
        self._high.push(bar.high)
        if not self._low.push(bar.low):
            return None
        low, high = min(self._low.values), max(self._high.values)
        if not self._k.push(100 * (bar.close - low) / (high - low) if high > low else 50.0):
            return None
        return (self._k.mean, self._d.mean) if self._d.push(self._k.mean) else None


class WilliamsR(Indicator):
    """Where the close lies in the recent range, -100 to 0."""

    def __init__(self, period: int = 14) -> None:
        super().__init__()
        self._high, self._low = _Window(period), _Window(period)

    def compute(self, bar: Bar) -> float | None:
        self._high.push(bar.high)
        if not self._low.push(bar.low):
            return None
        low, high = min(self._low.values), max(self._high.values)
        return -100 * (high - bar.close) / (high - low) if high > low else -50.0


class CCI(Indicator):
    """Commodity channel index: distance from the average, in units of the usual distance."""

    def __init__(self, period: int = 20) -> None:
        super().__init__()
        self._window = _Window(period)

    def compute(self, bar: Bar) -> float | None:
        if not self._window.push(bar.typical):
            return None
        mean = self._window.mean
        usual = math.fsum(abs(v - mean) for v in self._window.values) / self._window.period
        return (bar.typical - mean) / (0.015 * usual) if usual > 0 else 0.0


# Volatility and trend


class StdDev(PriceIndicator):
    """Standard deviation of the price."""

    def __init__(self, period: int = 20, source: str = "close") -> None:
        super().__init__(source)
        self._window = _Window(period)

    def next(self, price: float) -> float | None:
        return self._window.deviation if self._window.push(price) else None


class BollingerBands(PriceIndicator):
    """An average (``middle``) with bands a number of standard deviations away."""

    outputs = ("middle", "upper", "lower")

    def __init__(self, period: int = 20, deviations: float = 2.0, source: str = "close") -> None:
        super().__init__(source)
        self._window = _Window(period)
        self._deviations = deviations

    def next(self, price: float) -> tuple[float, float, float] | None:
        if not self._window.push(price):
            return None
        middle, width = self._window.mean, self._deviations * self._window.deviation
        return middle, middle + width, middle - width


class _TrueRange:
    def __init__(self) -> None:
        self._close: float | None = None

    def push(self, bar: Bar) -> float | None:
        close, self._close = self._close, bar.close
        if close is None:
            return None
        return max(bar.high, close) - min(bar.low, close)


class ATR(Indicator):
    """Average true range: how far the price usually moves in one bar."""

    def __init__(self, period: int = 14) -> None:
        super().__init__()
        self._range, self._average = _TrueRange(), _wilder(period)

    def compute(self, bar: Bar) -> float | None:
        true_range = self._range.push(bar)
        return None if true_range is None else self._average.push(true_range)


class ADX(Indicator):
    """Strength of a trend, 0 to 100. ``plus`` and ``minus`` compare up and down moves."""

    outputs = ("adx", "plus", "minus")

    def __init__(self, period: int = 14) -> None:
        super().__init__()
        self._previous: Bar | None = None
        self._true_range = _TrueRange()
        self._ranges, self._plus, self._minus = _wilder(period), _wilder(period), _wilder(period)
        self._average = _wilder(period)

    def compute(self, bar: Bar) -> tuple[float, float, float] | None:
        previous, self._previous = self._previous, bar
        true_range = self._true_range.push(bar)
        if previous is None or true_range is None:
            return None
        up, down = bar.high - previous.high, previous.low - bar.low
        size = self._ranges.push(true_range)
        plus = self._plus.push(up if up > down and up > 0 else 0.0)
        minus = self._minus.push(down if down > up and down > 0 else 0.0)
        if size is None or plus is None or minus is None:
            return None
        plus, minus = (100 * plus / size, 100 * minus / size) if size > 0 else (0.0, 0.0)
        adx = self._average.push(100 * abs(plus - minus) / (plus + minus) if plus + minus > 0 else 0.0)
        return None if adx is None else (adx, plus, minus)


class Donchian(Indicator):
    """Highest high and lowest low of the bars *before* this one, so a breakout can cross them."""

    outputs = ("middle", "upper", "lower")

    def __init__(self, period: int = 20) -> None:
        super().__init__()
        self._high, self._low = _Window(period), _Window(period)

    def compute(self, bar: Bar) -> tuple[float, float, float] | None:
        full = len(self._high.values) == self._high.period
        result = None
        if full:
            upper, lower = max(self._high.values), min(self._low.values)
            result = ((upper + lower) / 2, upper, lower)
        self._high.push(bar.high)
        self._low.push(bar.low)
        return result


class Keltner(Indicator):
    """An EMA (``middle``) with bands a number of ATRs away."""

    outputs = ("middle", "upper", "lower")

    def __init__(self, period: int = 20, multiplier: float = 2.0, atr_period: int = 10) -> None:
        super().__init__()
        self._middle, self._atr = EMA(period), ATR(atr_period)
        self._multiplier = multiplier

    def compute(self, bar: Bar) -> tuple[float, float, float] | None:
        self._middle.update(bar)
        self._atr.update(bar)
        if not (self._middle.ready and self._atr.ready):
            return None
        middle, width = self._middle.value, self._multiplier * self._atr.value
        return middle, middle + width, middle - width


class Supertrend(Indicator):
    """A stop line that follows the trend. ``direction`` is 1 in an uptrend and -1 in a downtrend."""

    outputs = ("line", "direction")

    def __init__(self, period: int = 10, multiplier: float = 3.0) -> None:
        super().__init__()
        self._atr = ATR(period)
        self._multiplier = multiplier
        self._upper = self._lower = self._close = 0.0
        self._direction = 0

    def compute(self, bar: Bar) -> tuple[float, float] | None:
        self._atr.update(bar)
        if not self._atr.ready:
            return None
        middle, width = (bar.high + bar.low) / 2, self._multiplier * self._atr.value
        upper, lower = middle + width, middle - width
        if self._direction:
            # The lines only move closer to the price, until it crosses them
            if self._close <= self._upper:
                upper = min(upper, self._upper)
            if self._close >= self._lower:
                lower = max(lower, self._lower)
            if self._direction > 0 and bar.close < lower:
                self._direction = -1
            elif self._direction < 0 and bar.close > upper:
                self._direction = 1
        else:
            self._direction = 1 if bar.close >= middle else -1
        self._upper, self._lower, self._close = upper, lower, bar.close
        return (lower if self._direction > 0 else upper), float(self._direction)


# Volume


class OBV(Indicator):
    """On-balance volume: volume added on up bars and subtracted on down bars."""

    def __init__(self) -> None:
        super().__init__()
        self._close: float | None = None
        self._total = 0.0

    def compute(self, bar: Bar) -> float:
        if self._close is None:
            self._total = bar.volume
        elif bar.close > self._close:
            self._total += bar.volume
        elif bar.close < self._close:
            self._total -= bar.volume
        self._close = bar.close
        return self._total


class MFI(Indicator):
    """Money flow index: an RSI that weighs moves by volume, 0 to 100."""

    def __init__(self, period: int = 14) -> None:
        super().__init__()
        self._up, self._down = _Window(period), _Window(period)
        self._typical: float | None = None

    def compute(self, bar: Bar) -> float | None:
        typical, previous, self._typical = bar.typical, self._typical, bar.typical
        if previous is None:
            return None
        flow = typical * bar.volume
        self._up.push(flow if typical > previous else 0.0)
        if not self._down.push(flow if typical < previous else 0.0):
            return None
        up, down = math.fsum(self._up.values), math.fsum(self._down.values)
        return 100 * up / (up + down) if up + down > 0 else 50.0


def crossed_above(a: Indicator, b: Indicator | float) -> bool:
    """Whether ``a`` was at or below ``b`` one bar ago and is above it now."""
    return _crossed(a, b, 1)


def crossed_below(a: Indicator, b: Indicator | float) -> bool:
    """Whether ``a`` was at or above ``b`` one bar ago and is below it now."""
    return _crossed(a, b, -1)


def _crossed(a: Indicator, b: Indicator | float, sign: int) -> bool:
    if len(a) < 2 or (isinstance(b, Indicator) and len(b) < 2):
        return False
    before, now = (b[-2], b[-1]) if isinstance(b, Indicator) else (b, b)
    return sign * (a[-2] - before) <= 0 < sign * (a[-1] - now)


ALL = {
    cls.__name__: cls
    for cls in (
        SMA, EMA, WMA, VWAP, RSI, MACD, ROC, Stochastic, WilliamsR, CCI, StdDev, BollingerBands,
        ATR, ADX, Donchian, Keltner, Supertrend, OBV, MFI,
    )
}  # fmt: skip
