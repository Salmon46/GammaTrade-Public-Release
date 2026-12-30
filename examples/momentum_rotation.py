"""Holds the strongest few of many symbols, and changes them once a month.

    gammatrade backtest examples/momentum_rotation.py --source yahoo --timeframe 1d \
        --start 2020-01-01 --symbols SPY,QQQ,IWM,EFA,EEM,TLT,GLD
"""

from gammatrade import Bar, Strategy
from gammatrade.indicators import ROC


class MomentumRotation(Strategy):
    lookback = 120
    hold = 2

    def on_start(self) -> None:
        self.momentum = self.indicator(ROC, self.lookback)
        self.month = 0
        self.today: dict[str, float] = {}
        self.time = 0

    def on_bar(self, bar: Bar) -> None:
        if bar.timestamp_ms != self.time:
            # The first symbol of a new day, so `today` is complete for the day before
            if self.today and bar.time.month != self.month:
                self.month = bar.time.month
                self.rebalance()
            self.time = bar.timestamp_ms
            self.today = {}
        self.today[bar.symbol] = self.momentum[bar.symbol].value

    def rebalance(self) -> None:
        ranked = sorted(self.today, key=self.today.__getitem__, reverse=True)
        wanted = [s for s in ranked[: self.hold] if self.today[s] > 0]
        for symbol in self.today:
            if symbol not in wanted:
                self.close(symbol)
        for symbol in wanted:
            target = self.size(symbol, 0.9 / self.hold)
            change = target - self.position(symbol).quantity
            if change < -0.1 * target:  # small differences aren't worth the commission
                self.sell(symbol, -change)
            elif change > 0.1 * target:
                self.buy(symbol, change)
