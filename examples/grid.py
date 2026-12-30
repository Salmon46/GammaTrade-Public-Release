"""Rests limit orders below the price, and sells each fill a step higher.

gammatrade backtest examples/grid.py --symbols ETH/USD --timeframe 5m
"""

from gammatrade import Bar, OrderStatus, Report, Side, Strategy


class Grid(Strategy):
    levels = 5
    step = 0.01  # distance between orders
    allocation = 0.9

    def on_bar(self, bar: Bar) -> None:
        symbol = bar.symbol
        buys = [o for o in self.open_orders(symbol) if o.side is Side.BUY]
        moved_away = buys and bar.close > max(o.limit_price for o in buys) * (1 + 2 * self.step)
        if self.position(symbol).is_open or (buys and not moved_away):
            return
        for order in buys:
            self.cancel(order)
        quantity = self.size(symbol, self.allocation / self.levels)
        for level in range(1, self.levels + 1):
            self.buy(symbol, quantity, limit=bar.close * (1 - level * self.step))

    def on_order(self, report: Report) -> None:
        if report.side is Side.BUY and report.status is OrderStatus.FILLED:
            # What is held, because some exchanges keep a part of the coins as their fee
            quantity = min(report.filled_quantity, self.position(report.symbol).quantity)
            self.sell(report.symbol, quantity, limit=report.average_price * (1 + self.step))
