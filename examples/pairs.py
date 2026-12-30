"""Trades the ratio of two related prices: buys the cheap one and shorts the expensive one.

gammatrade backtest examples/pairs.py --config examples/pairs.toml
"""

from statistics import fmean, stdev

from gammatrade import Bar, Strategy


class Pairs(Strategy):
    history = 500  # bars to keep, so the largest period
    period = 60
    entry = 2.0  # standard deviations away from the average
    exit = 0.5
    allocation = 0.45

    def on_bar(self, bar: Bar) -> None:
        a, b = sorted(self.bars) if len(self.bars) == 2 else ("", "")
        if bar.symbol != b:
            return  # once for both of them is enough
        # Calculated from past prices each time, so it also works right after a restart
        prices = {past.timestamp_ms: past.close for past in self.bars[b]}
        ratios = [
            past.close / prices[past.timestamp_ms] for past in self.bars[a] if past.timestamp_ms in prices
        ]
        ratios = ratios[-self.period - 1 :]
        if len(ratios) <= self.period or bar.timestamp_ms != self.bars[a][-1].timestamp_ms:
            return
        before, ratio = ratios[:-1], ratios[-1]
        score = (ratio - fmean(before)) / (stdev(before) or 1.0)
        if self.position(a).is_open or self.position(b).is_open:
            if abs(score) < self.exit:
                self.close(a)
                self.close(b)
        elif abs(score) > self.entry:
            cheap, expensive = (b, a) if score > 0 else (a, b)
            self.buy(cheap, self.size(cheap, self.allocation))
            self.sell(expensive, self.size(expensive, self.allocation))
