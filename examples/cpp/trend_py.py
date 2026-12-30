"""Python reference implementation paired 1-to-1 with examples/cpp/trend.cpp.

Compile the C++ port and verify exact trade-for-trade and equity parity:

    gammatrade build examples/cpp/trend.cpp
    gammatrade parity examples/cpp/trend_py.py examples/cpp/trend.dll --source synthetic
"""

from __future__ import annotations

from gammatrade import Bar, Strategy
from gammatrade.indicators import EMA


class Trend(Strategy):
    """EMA trend-following strategy matching examples/cpp/trend.cpp."""

    fast = 12
    slow = 48
    allocation = 0.45

    def on_start(self) -> None:
        if self.fast >= self.slow:
            raise ValueError("fast must be smaller than slow")
        self.fast_ema = self.indicator(EMA, self.fast)
        self.slow_ema = self.indicator(EMA, self.slow)

    def on_bar(self, bar: Bar) -> None:
        fast = self.fast_ema[bar.symbol]
        slow = self.slow_ema[bar.symbol]
        rising = fast.value > slow.value
        holding = self.position(bar.symbol).quantity > 0.0
        if rising and not holding:
            self.buy(bar.symbol, self.size(bar.symbol, self.allocation), stop_loss=bar.close * 0.9)
        elif not rising:
            self.close(bar.symbol)
