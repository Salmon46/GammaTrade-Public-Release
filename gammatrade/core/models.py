"""The data types that strategies, the engine and venues share."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import IntEnum
from typing import Any

from gammatrade.plugins import Part

# The numbers match cpp/include/gammatrade/types.hpp


class Side(IntEnum):
    """The direction of an order. `sign` is +1 for a buy and -1 for a sell."""

    BUY = 1
    SELL = 2

    @property
    def sign(self) -> int:
        return 1 if self is Side.BUY else -1


class OrderType(IntEnum):
    """How an order is priced: at the market, at a limit, or once a stop price is reached."""

    MARKET = 0
    LIMIT = 1
    STOP = 2
    STOP_LIMIT = 3


class TimeInForce(IntEnum):
    """How long an order stays active."""

    DAY = 0
    GTC = 1  # good until cancelled
    IOC = 2  # fill what is possible at once, cancel the rest
    FOK = 3  # fill completely at once, or cancel


class OrderStatus(IntEnum):
    """The state of an order in a `Report`. `is_final` is true for filled, cancelled, refused, and expired orders."""

    PENDING = 0
    SUBMITTED = 1
    PARTIAL_FILL = 2
    FILLED = 3
    CANCELLED = 4
    REJECTED = 5
    EXPIRED = 6

    @property
    def is_final(self) -> bool:
        return self >= OrderStatus.FILLED


class RejectReason(IntEnum):
    """Why an order was refused, or `NONE` if it was not."""

    NONE = 0
    HALTED = 1
    INVALID_ORDER = 2
    NO_PRICE = 3
    MAX_ORDER_SIZE = 4
    MAX_ORDER_VALUE = 5
    MAX_POSITION_VALUE = 6
    MAX_POSITIONS = 7
    RATE_LIMIT = 8
    SHORT_NOT_ALLOWED = 9
    INSUFFICIENT_FUNDS = 10
    NOTHING_TO_REDUCE = 11
    VENUE = 12  # refused by the exchange or broker
    RULE = 13  # refused by a RiskRule
    POST_ONLY = 14  # maker-only limit order would cross immediately
    MIN_NOTIONAL = 15  # order notional below instrument minimum
    PRICE_COLLAR = 16  # limit price outside deviation collar
    STALE_DATA = 17  # market quote older than max_staleness_ms
    SELF_TRADE = 18  # would cross opposing order on same account/symbol


@dataclass(frozen=True, slots=True)
class InstrumentSpec:
    """Per-symbol tick size, lot step, minimum notional, and maker/taker fees."""

    symbol: str = ""
    tick_size: float = 0.0
    lot_size: float = 0.0
    min_notional: float = 0.0
    maker_fee_bps: float = -1.0  # < 0 falls back to CostConfig.commission_bps
    taker_fee_bps: float = -1.0  # < 0 falls back to CostConfig.commission_bps

    def __post_init__(self) -> None:
        for name in ("tick_size", "lot_size", "min_notional", "maker_fee_bps", "taker_fee_bps"):
            if not math.isfinite(getattr(self, name)):
                raise ValueError(f"{name} must be finite")
        if min(self.tick_size, self.lot_size, self.min_notional) < 0:
            raise ValueError("tick_size, lot_size, and min_notional can't be negative")


TIMEFRAMES = {
    "1m": timedelta(minutes=1),
    "5m": timedelta(minutes=5),
    "15m": timedelta(minutes=15),
    "30m": timedelta(minutes=30),
    "1h": timedelta(hours=1),
    "4h": timedelta(hours=4),
    "1d": timedelta(days=1),
}


def timeframe_ms(timeframe: str) -> int:
    if timeframe not in TIMEFRAMES:
        raise ValueError(f"Unknown timeframe {timeframe!r}. Use one of {', '.join(TIMEFRAMES)}")
    return int(TIMEFRAMES[timeframe].total_seconds() * 1000)


def to_datetime(timestamp_ms: int) -> datetime:
    return datetime.fromtimestamp(timestamp_ms / 1000, UTC)


@dataclass(frozen=True, slots=True)
class Tick:
    """A trade, or a change in the best prices."""

    symbol: str
    price: float
    timestamp_ms: int
    bid: float = 0.0  # 0 if unknown
    ask: float = 0.0
    volume: float = 0.0


@dataclass(frozen=True, slots=True)
class Bar:
    """Prices over one period. ``timestamp_ms`` is when the bar closed, not when it opened."""

    symbol: str
    timestamp_ms: int
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0

    @property
    def time(self) -> datetime:
        return to_datetime(self.timestamp_ms)

    @property
    def typical(self) -> float:
        return (self.high + self.low + self.close) / 3


@dataclass(frozen=True, slots=True)
class DataEvent:
    """External or alternative data observation delivered to Strategy.on_data."""

    source: str
    timestamp_ms: int
    values: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class BookLevel:
    """Single price level inside an aggregated Level-2 order book."""

    price: float
    quantity: float


@dataclass(frozen=True, slots=True)
class OrderBook:
    """Level-2 aggregated order book snapshot (bids sorted descending, asks ascending)."""

    symbol: str
    timestamp_ms: int
    bids: tuple[BookLevel, ...] = ()
    asks: tuple[BookLevel, ...] = ()
    sequence: int = 0

    @property
    def best_bid(self) -> float:
        return self.bids[0].price if self.bids else 0.0

    @property
    def best_ask(self) -> float:
        return self.asks[0].price if self.asks else 0.0

    @property
    def mid_price(self) -> float:
        if self.bids and self.asks:
            return 0.5 * (self.bids[0].price + self.asks[0].price)
        return self.best_bid or self.best_ask

    @property
    def spread(self) -> float:
        return (self.best_ask - self.best_bid) if (self.bids and self.asks) else 0.0

    @property
    def spread_bps(self) -> float:
        mid = self.mid_price
        return (10_000.0 * self.spread / mid) if mid > 0 else 0.0

    def imbalance(self, depth: int = 5) -> float:
        """Top-N bid/ask depth imbalance in [-1.0, +1.0]."""
        bid_vol = sum(lvl.quantity for lvl in self.bids[:depth])
        ask_vol = sum(lvl.quantity for lvl in self.asks[:depth])
        total = bid_vol + ask_vol
        return (bid_vol - ask_vol) / total if total > 0 else 0.0

    def walk(self, side: Side, quantity: float) -> tuple[float, float]:
        """Walk opposite-side levels for ``quantity``; returns ``(filled_quantity, vwap)``."""
        levels = self.asks if side is Side.BUY else self.bids
        remaining = quantity
        filled = notional = 0.0
        for lvl in levels:
            if remaining <= 1e-12:
                break
            take = min(remaining, lvl.quantity)
            if take <= 0:
                continue
            filled += take
            notional += take * lvl.price
            remaining -= take
        return filled, (notional / filled if filled > 0 else 0.0)


@dataclass(frozen=True, slots=True)
class Exits:
    """Prices at which a position closes by itself. 0 means not set."""

    stop_loss: float = 0.0
    take_profit: float = 0.0
    trailing_stop: float = 0.0  # 0.02 follows the best price 2% behind

    def __post_init__(self) -> None:
        for name in ("stop_loss", "take_profit", "trailing_stop"):
            if not math.isfinite(getattr(self, name)):
                raise ValueError(f"{name} must be finite")
        if not 0 <= self.trailing_stop < 1:
            raise ValueError("trailing_stop is a fraction: write 0.03 for 3%")
        if min(self.stop_loss, self.take_profit) < 0:
            raise ValueError("stop_loss and take_profit are prices, so they can't be negative")


@dataclass(frozen=True, slots=True)
class Order:
    client_order_id: str
    symbol: str
    side: Side
    quantity: float
    type: OrderType = OrderType.MARKET
    time_in_force: TimeInForce = TimeInForce.GTC
    limit_price: float = 0.0
    stop_price: float = 0.0
    reduce_only: bool = False
    post_only: bool = False
    exits: Exits = Exits()
    created_ms: int = 0
    # Filled in by the engine
    status: OrderStatus = OrderStatus.PENDING
    filled_quantity: float = 0.0
    average_price: float = 0.0
    commission: float = 0.0
    triggered: bool = False
    is_exit: bool = False

    @property
    def remaining(self) -> float:
        return self.quantity - self.filled_quantity


@dataclass(frozen=True, slots=True)
class Report:
    """A change to an order: accepted, filled, cancelled or refused."""

    client_order_id: str
    symbol: str
    side: Side
    status: OrderStatus
    quantity: float
    filled_quantity: float  # total so far
    average_price: float  # over all fills so far
    last_quantity: float  # this fill only
    last_price: float
    commission: float  # this fill only
    realized_pnl: float  # this fill only, before commission
    timestamp_ms: int
    reject_reason: RejectReason = RejectReason.NONE
    is_exit: bool = False  # from a stop loss, take profit or trailing stop
    message: str = ""


@dataclass(frozen=True, slots=True)
class Position:
    symbol: str
    quantity: float = 0.0  # negative when short
    average_price: float = 0.0
    realized_pnl: float = 0.0
    last_price: float = 0.0
    exits: Exits = Exits()
    best_price: float = 0.0  # since entry, for the trailing stop

    @property
    def is_open(self) -> bool:
        return self.quantity != 0

    @property
    def value(self) -> float:
        return self.quantity * self.last_price

    @property
    def unrealized_pnl(self) -> float:
        return (self.last_price - self.average_price) * self.quantity

    @property
    def stop_price(self) -> float:
        """Where the stop loss or trailing stop is now, whichever comes first. 0 without one."""
        fixed, trailing = self.exits.stop_loss, 0.0
        if self.exits.trailing_stop and self.best_price:
            trailing = self.best_price * (1 - self.exits.trailing_stop * (1 if self.quantity > 0 else -1))
        if not fixed or not trailing:
            return fixed or trailing
        return max(fixed, trailing) if self.quantity > 0 else min(fixed, trailing)


@dataclass(frozen=True, slots=True)
class Portfolio:
    initial_cash: float
    cash: float
    equity: float
    peak_equity: float
    realized_pnl: float
    unrealized_pnl: float
    commission: float
    drawdown: float  # fraction of the peak
    max_drawdown: float
    orders: int
    fills: int
    rejects: int
    halted: bool
    halted_today: bool = False  # by the daily loss limit, which ends with the day
    day: int = -1  # days since 1970, in UTC
    day_start_equity: float = 0.0
    halt_reason: str = ""


def _part(value: Any) -> Any:
    """Names become a `Part`, while classes and objects stay what they are."""
    return Part.read(value) if isinstance(value, str | dict | Part) else value


@dataclass(frozen=True, slots=True)
class RiskConfig:
    """Limits checked before every order. 0 turns a limit off.

    Orders that close a position always pass. ``rules`` holds a `RiskRule` for everything else, as
    a class, an object, or a name such as ``"rules.py:MyRule"``.
    """

    max_order_size: float = 0.0  # in units of the asset
    max_order_value: float = 0.0  # in the account's currency, like the next one
    max_position_value: float = 0.0
    max_drawdown: float = 0.0  # 0.2 stops trading for good once 20% below the peak
    max_daily_loss: float = 0.0  # 0.05 stops trading until 00:00 UTC once down 5% on the day
    max_leverage: float = 1.0
    max_positions: int = 0
    max_orders_per_second: int = 0
    allow_short: bool = False
    max_price_deviation_pct: float = 0.0  # fat-finger collar (0.05 = 5% from reference price)
    max_staleness_ms: int = 0  # refuse opening orders when the last price is older than this (0 = off)
    rules: tuple[Any, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "rules", tuple(_part(rule) for rule in self.rules))
        for name in (
            "max_order_size",
            "max_order_value",
            "max_position_value",
            "max_drawdown",
            "max_daily_loss",
            "max_leverage",
            "max_positions",
            "max_orders_per_second",
            "max_price_deviation_pct",
            "max_staleness_ms",
        ):
            val = getattr(self, name)
            if not math.isfinite(val):
                raise ValueError(f"{name} must be finite")
            if val < 0:
                raise ValueError(f"{name} can't be negative")
        for name in ("max_drawdown", "max_daily_loss"):
            if not 0 <= getattr(self, name) < 1:
                raise ValueError(f"{name} is a fraction: write 0.2 for 20%")
        if self.max_leverage <= 0:
            raise ValueError("max_leverage must be positive")


@dataclass(frozen=True, slots=True)
class CostConfig:
    """Starting cash, and what trading costs in a backtest or paper run.

    An `ExecutionModel` can replace the fees, the slippage and the way orders fill.
    """

    cash: float = 100_000.0
    commission_bps: float = 5.0  # hundredths of a percent of the traded value
    slippage_bps: float = 2.0  # for market and stop orders
    max_volume_share: float = 0.0  # largest part of a bar's volume an order can take, 0 = no limit
    borrow_rate: float = 0.0  # yearly, 0.05 = 5%, for short positions and money borrowed for leverage
    latency_ms: int = 0  # until a new order reaches the market. A bar has to open after that
    factor: float = 1.0  # multiplies commission and slippage, to see how much a strategy can take
    model: Any = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "model", None if self.model is None else _part(self.model))
        for name in (
            "cash",
            "commission_bps",
            "slippage_bps",
            "max_volume_share",
            "borrow_rate",
            "latency_ms",
            "factor",
        ):
            val = getattr(self, name)
            if not math.isfinite(val):
                raise ValueError(f"{name} must be finite")
            if val < 0:
                raise ValueError(f"{name} can't be negative")
        if self.cash <= 0:
            raise ValueError("cash must be positive")
