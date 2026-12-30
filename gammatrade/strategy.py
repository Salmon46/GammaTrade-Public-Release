"""The base class for strategies, and how to load one by name or file."""

from __future__ import annotations

import logging
import uuid
from collections import deque
from typing import Any, ClassVar, Protocol

from gammatrade.core._native import GT_STRATEGY
from gammatrade.core.engine import Engine
from gammatrade.core.models import (
    Bar,
    DataEvent,
    Exits,
    Order,
    OrderBook,
    OrderType,
    Portfolio,
    Position,
    Report,
    Side,
    Tick,
    TimeInForce,
    timeframe_ms,
)
from gammatrade.core.parts import native_kind
from gammatrade.data.bars import merge
from gammatrade.data.sources import DataSource
from gammatrade.indicators import Indicator
from gammatrade.plugins import Configurable, available, classes_in, find, named

logger = logging.getLogger("gammatrade")

GUARD = "guard"  # how the ids of stop losses start that a live session keeps at the venue


class Broker(Protocol):
    """Where a strategy's orders go. Backtests and live sessions each have one."""

    @property
    def engine(self) -> Engine: ...
    @property
    def now_ms(self) -> int: ...

    def submit(self, order: Order) -> Report: ...
    def cancel(self, client_order_id: str) -> None: ...
    def amend(
        self,
        client_order_id: str,
        *,
        quantity: float = 0.0,
        limit_price: float = 0.0,
        stop_price: float = 0.0,
    ) -> Report | None: ...


class PerSymbol:
    """One copy of an indicator for each symbol: ``self.fast[bar.symbol].value``."""

    def __init__(
        self, kind: type[Indicator], args: tuple[Any, ...], kwargs: dict[str, Any], timeframe: str | None
    ) -> None:
        self._make = lambda: kind(*args, **kwargs)
        self._indicators: dict[str, Indicator] = {}
        self.timeframe = timeframe
        self._length = timeframe_ms(timeframe) if timeframe else 0
        self._parts: dict[str, list[Bar]] = {}  # of the longer bar that isn't complete yet
        words = [kind.__name__.lower(), *(str(a) for a in (*args, *kwargs.values()))]
        self.label = "_".join([*words, timeframe] if timeframe else words)
        self._make()  # so that wrong arguments fail here, not at the first bar

    def __getitem__(self, symbol: str) -> Indicator:
        if symbol not in self._indicators:
            self._indicators[symbol] = self._make()
        return self._indicators[symbol]

    def update(self, bar: Bar) -> bool:
        """Returns whether the indicator has enough bars."""
        indicator = self[bar.symbol]
        if not self._length:
            indicator.update(bar)
            return indicator.ready
        parts = self._parts.setdefault(bar.symbol, [])
        if parts and (parts[0].timestamp_ms - 1) // self._length != (bar.timestamp_ms - 1) // self._length:
            # The last bars of the period are missing
            indicator.update(merge(parts, self._length))
            parts.clear()
        parts.append(bar)
        if bar.timestamp_ms % self._length == 0:
            indicator.update(merge(parts, self._length))
            parts.clear()
        return indicator.ready


class Strategy(Configurable):
    """Subclass this and implement `on_bar`.

    Public class attributes are parameters, which can be changed for each run:

    ```python
    class Breakout(Strategy):
        period = 20

    Breakout(period=50)
    ```
    """

    _is_base: ClassVar[bool] = True
    _not_parameters = ("name", "history")
    history = 200  # bars kept in self.bars for each symbol

    def __init__(self, **params: Any) -> None:
        super().__init__(**params)
        self.bars: dict[str, deque[Bar]] = {}
        self._indicators: list[PerSymbol] = []
        self._broker: Broker | None = None

    # What to implement

    def on_start(self) -> None:
        """Runs once before the first bar. Create indicators here."""

    def on_bar(self, bar: Bar) -> None:
        """Runs when a bar closes, once all indicators have enough bars."""

    def on_tick(self, tick: Tick) -> None:
        """Runs on every trade while paper or live trading. Backtests on bars don't call it."""

    def on_order(self, report: Report) -> None:
        """Runs when an order is accepted, filled, cancelled or refused."""

    def on_data(self, event: DataEvent) -> None:
        """Runs when a data source other than prices has something new."""

    def on_book(self, book: OrderBook) -> None:
        """Runs when a Level-2 order book snapshot arrives."""

    def data_sources(self) -> list[DataSource]:
        """External data sources for `on_data`.

        The CLI replays them automatically when `fetch_events()` is implemented; pass `events=`
        directly when calling `backtest()` from Python.
        """
        return []

    def on_stop(self) -> None:
        """Runs once at the end."""

    def save_state(self) -> Any:
        """Anything JSON can hold that a session should remember when it is stopped and continued.

        Indicators and `self.bars` don't need it. They are filled from past prices.
        """
        return None

    def load_state(self, state: Any) -> None:
        """Gets back what `save_state` returned, after `on_start`."""

    # Orders

    def buy(
        self,
        symbol: str,
        quantity: float,
        *,
        limit: float | None = None,
        stop: float | None = None,
        stop_loss: float | None = None,
        take_profit: float | None = None,
        trailing_stop: float | None = None,
        time_in_force: TimeInForce = TimeInForce.GTC,
        post_only: bool = False,
    ) -> Report:
        """Buy at the market, or at ``limit`` or better, or once the price rises to ``stop``.

        ``stop_loss`` and ``take_profit`` are prices at which the new position closes by itself.
        ``trailing_stop=0.02`` closes it 2% below the best price it has reached.
        """
        exits = Exits(stop_loss or 0.0, take_profit or 0.0, trailing_stop or 0.0)
        return self._send(symbol, Side.BUY, quantity, limit, stop, time_in_force, exits, post_only=post_only)

    def sell(
        self,
        symbol: str,
        quantity: float,
        *,
        limit: float | None = None,
        stop: float | None = None,
        stop_loss: float | None = None,
        take_profit: float | None = None,
        trailing_stop: float | None = None,
        time_in_force: TimeInForce = TimeInForce.GTC,
        post_only: bool = False,
    ) -> Report:
        """Sell at the market, or at ``limit`` or better, or once the price falls to ``stop``.

        Without ``allow_short``, this sells at most what is held.
        """
        exits = Exits(stop_loss or 0.0, take_profit or 0.0, trailing_stop or 0.0)
        return self._send(symbol, Side.SELL, quantity, limit, stop, time_in_force, exits, post_only=post_only)

    def close(self, symbol: str) -> Report | None:
        """Close a position at the market. Returns None if there is nothing to close, or if that is under way."""
        held = self.position(symbol).quantity
        closing = any(o.reduce_only and o.type is OrderType.MARKET for o in self.open_orders(symbol))
        if held == 0 or closing:
            return None
        side = Side.SELL if held > 0 else Side.BUY
        return self._send(symbol, side, abs(held), None, None, TimeInForce.GTC, Exits(), reduce_only=True)

    def cancel(self, order: Order | Report | str) -> None:
        """Cancel an order. In live trading, `on_order` reports once the venue agrees."""
        self.broker.cancel(order if isinstance(order, str) else order.client_order_id)

    def amend(
        self,
        order: Order | Report | str,
        *,
        quantity: float = 0.0,
        limit: float = 0.0,
        stop: float = 0.0,
    ) -> Report | None:
        """Modify a resting order's quantity and/or limit/stop price in-place."""
        cid = order if isinstance(order, str) else order.client_order_id
        return self.broker.amend(cid, quantity=quantity, limit_price=limit, stop_price=stop)

    def set_exits(
        self,
        symbol: str,
        *,
        stop_loss: float | None = None,
        take_profit: float | None = None,
        trailing_stop: float | None = None,
    ) -> bool:
        """Replace the exits of an open position. Returns False if there is no position."""
        exits = Exits(stop_loss or 0.0, take_profit or 0.0, trailing_stop or 0.0)
        return self.broker.engine.set_exits(symbol, exits)

    def open_orders(self, symbol: str | None = None) -> list[Order]:
        """Orders that wait, without the stop losses that a live session keeps at the venue."""
        found = self.broker.engine.open_orders()
        return [o for o in found if symbol in (None, o.symbol) and not o.client_order_id.startswith(GUARD)]

    # Account

    def position(self, symbol: str) -> Position:
        """The position in a symbol. Its quantity is 0 if there is none, and negative when short."""
        return self.broker.engine.position(symbol)

    @property
    def portfolio(self) -> Portfolio:
        return self.broker.engine.portfolio()

    @property
    def equity(self) -> float:
        return self.broker.engine.equity()

    def size(self, symbol: str, fraction: float) -> float:
        """Quantity worth a fraction of the equity. 1.0 leaves a little room for costs."""
        price = self.broker.engine.last_price(symbol)
        if price <= 0:
            return 0.0
        return self.equity * min(fraction, 0.998 * max(1.0, fraction)) / price

    def size_by_risk(self, symbol: str, stop_loss: float, risk: float = 0.01) -> float:
        """Quantity that loses a fraction ``risk`` of the equity if the price reaches ``stop_loss``.

        Never more than the equity that is not in other positions can pay for.
        """
        price = self.broker.engine.last_price(symbol)
        if price <= 0 or price == stop_loss:
            return 0.0
        invested = sum(abs(p.value) for p in self.broker.engine.positions())
        waiting = sum(
            o.remaining * (o.limit_price or o.stop_price or self.broker.engine.last_price(o.symbol))
            for o in self.open_orders()
            if not (o.reduce_only or o.is_exit)
        )
        free = max(0.0, 0.998 * self.equity - invested - waiting)
        return min(self.equity * risk / abs(price - stop_loss), free / price)

    # Indicators

    def indicator(
        self, kind: type[Indicator], *args: Any, timeframe: str | None = None, **kwargs: Any
    ) -> PerSymbol:
        """Add an indicator. It is updated before each `on_bar`, separately for each symbol.

        ``timeframe="4h"`` calculates it from longer bars than the ones the strategy gets. It
        changes when a longer bar is complete.
        """
        indicator = PerSymbol(kind, args, kwargs, timeframe)
        self._indicators.append(indicator)
        return indicator

    def indicator_values(self, symbol: str) -> dict[str, float]:
        """The latest result of every indicator, by name."""
        values = {}
        for per_symbol in self._indicators:
            for output, value in per_symbol[symbol].latest().items():
                values[per_symbol.label if output == "value" else f"{per_symbol.label}.{output}"] = value
        return values

    # Used by the backtester and live sessions

    @property
    def broker(self) -> Broker:
        if self._broker is None:
            raise RuntimeError("Orders and positions only exist during a run, not in __init__")
        return self._broker

    def start(self, broker: Broker) -> None:
        self._broker = broker
        self.bars.clear()
        self._indicators.clear()
        self.on_start()

    def warm_up(self, bar: Bar) -> bool:
        """Update indicators with a bar. Returns whether all of them have enough."""
        self.bars.setdefault(bar.symbol, deque(maxlen=self.history)).append(bar)
        ready = True
        for per_symbol in self._indicators:
            ready = per_symbol.update(bar) and ready
        return ready

    def longer_timeframes(self) -> set[str]:
        return {i.timeframe for i in self._indicators if i.timeframe}

    def warm_up_longer(self, timeframe: str, bar: Bar) -> None:
        """Update the indicators that use this timeframe with one of its bars."""
        for per_symbol in self._indicators:
            if per_symbol.timeframe == timeframe:
                per_symbol.update(bar)

    def _send(
        self,
        symbol: str,
        side: Side,
        quantity: float,
        limit: float | None,
        stop: float | None,
        time_in_force: TimeInForce,
        exits: Exits,
        reduce_only: bool = False,
        post_only: bool = False,
    ) -> Report:
        kind = {
            (False, False): OrderType.MARKET,
            (True, False): OrderType.LIMIT,
            (False, True): OrderType.STOP,
            (True, True): OrderType.STOP_LIMIT,
        }[limit is not None, stop is not None]
        order = Order(
            client_order_id=uuid.uuid4().hex,
            symbol=symbol,
            side=side,
            quantity=float(quantity),
            type=kind,
            time_in_force=time_in_force,
            limit_price=limit or 0.0,
            stop_price=stop or 0.0,
            reduce_only=reduce_only,
            post_only=post_only,
            exits=exits,
            created_ms=self.broker.now_ms,
        )
        return self.broker.submit(order)


def available_strategies() -> dict[str, type[Strategy]]:
    """The example strategies, and any that installed packages offer."""
    from gammatrade import strategies

    return available("strategy", named(classes_in(strategies, Strategy)))


def load_strategy(spec: str, **params: Any) -> Strategy:
    """Create a strategy from a name, ``path/to/file.py``, ``file.py:Class``, ``module:Class``, or a
    compiled library."""
    return find_strategy(spec)(**params)


def find_strategy(spec: str) -> type[Strategy]:
    from gammatrade.native import NativeStrategy

    return find("strategy", Strategy, spec, available_strategies(), native_kind(NativeStrategy, GT_STRATEGY))
