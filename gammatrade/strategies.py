"""Example strategies. They show how to use the library, and are not meant to be profitable."""

from __future__ import annotations

from gammatrade.core.models import Bar
from gammatrade.indicators import (
    ATR,
    EMA,
    RSI,
    SMA,
    BollingerBands,
    Donchian,
    crossed_above,
)
from gammatrade.strategy import Strategy


class SmaCrossover(Strategy):
    """Holds an asset while its fast moving average is above the slow one."""

    name = "sma_crossover"
    fast = 20
    slow = 50
    allocation = 0.45  # part of the equity for each position

    def on_start(self) -> None:
        self.fast_average = self.indicator(SMA, self.fast)
        self.slow_average = self.indicator(SMA, self.slow)

    def on_bar(self, bar: Bar) -> None:
        fast, slow = self.fast_average[bar.symbol], self.slow_average[bar.symbol]
        if crossed_above(fast, slow) and not self.position(bar.symbol).is_open:
            self.buy(bar.symbol, self.size(bar.symbol, self.allocation))
        elif fast.value < slow.value:
            self.close(bar.symbol)


class DonchianBreakout(Strategy):
    """Buys when the price passes its recent high, with a stop that follows a few ATRs behind."""

    name = "donchian_breakout"
    period = 48
    atr_period = 14
    stop_atrs = 3.0
    risk = 0.01  # part of the equity lost if the stop is hit

    def on_start(self) -> None:
        self.channel = self.indicator(Donchian, self.period)
        self.atr = self.indicator(ATR, self.atr_period)

    def on_bar(self, bar: Bar) -> None:
        if self.position(bar.symbol).is_open or self.open_orders(bar.symbol):
            return
        if bar.close > self.channel[bar.symbol].upper:
            distance = self.stop_atrs * self.atr[bar.symbol].value
            quantity = self.size_by_risk(bar.symbol, bar.close - distance, self.risk)
            if quantity > 0:
                self.buy(bar.symbol, quantity, trailing_stop=distance / bar.close)


class BollingerReversion(Strategy):
    """Buys below the lower Bollinger band when RSI is low, and sells back at the average."""

    name = "bollinger_reversion"
    period = 24
    deviations = 2.0
    oversold = 30.0
    stop_loss = 0.04
    allocation = 0.45

    def on_start(self) -> None:
        self.bands = self.indicator(BollingerBands, self.period, self.deviations)
        self.rsi = self.indicator(RSI, 14)

    def on_bar(self, bar: Bar) -> None:
        bands = self.bands[bar.symbol]
        if self.position(bar.symbol).is_open:
            if bar.close >= bands.middle:
                self.close(bar.symbol)
        elif bar.close < bands.lower and self.rsi[bar.symbol].value < self.oversold:
            self.buy(
                bar.symbol,
                self.size(bar.symbol, self.allocation),
                stop_loss=bar.close * (1 - self.stop_loss),
            )


class TrendMomentum(Strategy):
    """Buys strong moves in an uptrend and takes profit at a multiple of the risk."""

    name = "trend_momentum"
    fast = 12
    slow = 48
    entry_rsi = 60.0
    stop_atrs = 2.0
    reward = 2.0  # target distance, in multiples of the stop distance
    risk = 0.01

    def on_start(self) -> None:
        self.fast_average = self.indicator(EMA, self.fast)
        self.slow_average = self.indicator(EMA, self.slow)
        self.rsi = self.indicator(RSI, 14)
        self.atr = self.indicator(ATR, 14)

    def on_bar(self, bar: Bar) -> None:
        if self.position(bar.symbol).is_open or self.open_orders(bar.symbol):
            return
        uptrend = self.fast_average[bar.symbol].value > self.slow_average[bar.symbol].value
        if uptrend and crossed_above(self.rsi[bar.symbol], self.entry_rsi):
            distance = self.stop_atrs * self.atr[bar.symbol].value
            stop = bar.close - distance
            quantity = self.size_by_risk(bar.symbol, stop, self.risk)
            if quantity > 0:
                target = bar.close + self.reward * distance
                self.buy(bar.symbol, quantity, stop_loss=stop, take_profit=target)
