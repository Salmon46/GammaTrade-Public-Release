"""Writes tests/data/backtrader.json: the trades that backtrader makes on our synthetic prices.

tests/test_backtest.py checks that GammaTrade makes the same ones. Needs `pip install backtrader pandas`.
"""

import json
from pathlib import Path

import backtrader as bt
import pandas as pd

from gammatrade.data import synthetic_bars


class Crossover(bt.Strategy):
    def __init__(self):
        self.fast, self.slow = bt.ind.SMA(period=10), bt.ind.SMA(period=30)
        self.closed = []

    def next(self):
        up = self.fast[0] > self.slow[0]
        if not self.position:
            if up:
                self.buy(size=3)
            else:
                self.sell(size=2)
        elif up != (self.position.size > 0):
            self.close()

    def notify_trade(self, trade):
        if trade.isclosed:
            self.closed.append(trade.pnlcomm)


bars = synthetic_bars(["TEST"], 3000)
rows = [(b.open, b.high, b.low, b.close, b.volume) for b in bars]
prices = pd.DataFrame(
    rows,
    columns=["open", "high", "low", "close", "volume"],
    index=pd.to_datetime([b.timestamp_ms for b in bars], unit="ms"),
)
cerebro = bt.Cerebro()
cerebro.addstrategy(Crossover)
cerebro.adddata(bt.feeds.PandasData(dataname=prices))
cerebro.broker.setcash(100_000)
cerebro.broker.setcommission(0.001)
closed = cerebro.run()[0].closed
file = Path(__file__).parent.parent / "tests" / "data" / "backtrader.json"
file.write_text(json.dumps({"profits": closed, "final_equity": cerebro.broker.getvalue()}, indent=1) + "\n")
print(len(closed), "trades")
