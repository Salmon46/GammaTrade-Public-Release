"""Parts of the engine that can be replaced: risk rules and execution models."""

from __future__ import annotations

import copy
import ctypes
import math
from ctypes import byref
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

from gammatrade.core import _native
from gammatrade.core._native import lib
from gammatrade.core.models import (
    Bar,
    DataEvent,
    Exits,
    Order,
    OrderBook,
    OrderStatus,
    OrderType,
    Side,
    TimeInForce,
)
from gammatrade.plugins import Configurable, Part, find, named

if TYPE_CHECKING:
    from collections.abc import Callable


@dataclass(frozen=True, slots=True)
class AccountView:
    """What the account holds when an order is checked."""

    position: float  # in the order's symbol, negative when short
    exposure: float  # value of all positions and opening orders
    equity: float
    open_positions: int


@dataclass(frozen=True, slots=True)
class Execution:
    """A trade that is about to happen in a backtest or paper run."""

    symbol: str
    side: Side
    is_maker: bool  # whether the order was waiting in the book
    quantity: float
    price: float
    timestamp_ms: int
    bar: Bar | None  # the bar it happens in, or None at live prices


class RiskRule(Configurable):
    """Refuses orders that the limits of `RiskConfig` can't describe.

    It is asked about every order that opens or adds to a position, in backtests, paper and live
    trading. Orders that only close one always pass, so a rule can't trap you in a position.
    """

    _is_base: ClassVar[bool] = True

    def check(self, order: Order, price: float, account: AccountView) -> str | None:
        """Why the order is refused, or None to allow it."""
        raise NotImplementedError

    def on_approved(self, order: Order, price: float, account: AccountView) -> None:
        """Called only after every limit and rule approves the order. Keep stateful updates here."""


class ExecutionModel(Configurable):
    """Decides what trading costs, and how much of an order fills, in backtests and paper trading.

    Methods you leave out keep what `CostConfig` says.
    """

    _is_base: ClassVar[bool] = True

    def commission(self, trade: Execution) -> float:
        """The fee, in the account's currency."""
        raise NotImplementedError

    def fill_price(self, trade: Execution) -> float:
        """The price of a market or stop order, after spread and slippage."""
        raise NotImplementedError

    def fill_quantity(self, trade: Execution) -> float:
        """How much of ``trade.quantity`` fills now. The rest waits for the next price."""
        raise NotImplementedError


class MakerTaker(ExecutionModel):
    """Different fees for orders that wait in the book and orders that take from it."""

    name = "maker_taker"
    maker_bps = 10.0
    taker_bps = 20.0

    def commission(self, trade: Execution) -> float:
        bps = self.maker_bps if trade.is_maker else self.taker_bps
        return trade.quantity * trade.price * bps / 10_000


class PerShare(ExecutionModel):
    """A fee for each share, with a minimum for each order and a cap, as US stock brokers have it."""

    name = "per_share"
    fee = 0.005
    minimum = 1.0
    cap_bps = 100.0

    def commission(self, trade: Execution) -> float:
        value = trade.quantity * trade.price
        return min(max(self.minimum, trade.quantity * self.fee), value * self.cap_bps / 10_000)


class VolumeImpact(ExecutionModel):
    """Large orders move the price, by the square root of their part of the bar's volume."""

    name = "volume_impact"
    impact_bps = 50.0  # for an order as large as the whole volume of the bar
    spread_bps = 2.0
    max_volume_share = 0.1

    def fill_price(self, trade: Execution) -> float:
        share = trade.quantity / trade.bar.volume if trade.bar and trade.bar.volume > 0 else 0.0
        bps = self.spread_bps / 2 + self.impact_bps * math.sqrt(min(1.0, share))
        return trade.price * (1 + (1 if trade.side is Side.BUY else -1) * bps / 10_000)

    def fill_quantity(self, trade: Execution) -> float:
        if trade.bar is None:
            return trade.quantity
        return min(trade.quantity, trade.bar.volume * self.max_volume_share)


class TradingHours(RiskRule):
    """Opens positions only between two hours of the day, in UTC. 22 to 6 goes past midnight."""

    name = "trading_hours"
    start = 0
    end = 24
    weekends = True

    def check(self, order: Order, price: float, account: AccountView) -> str | None:
        hour = order.created_ms / 3_600_000 % 24
        inside = (
            self.start <= hour < self.end if self.start <= self.end else hour >= self.start or hour < self.end
        )
        if not inside:
            return f"positions are only opened from {self.start} to {self.end} UTC"
        if not self.weekends and (order.created_ms // 86_400_000 + 3) % 7 >= 5:
            return "no new positions at the weekend"
        return None


class PositionShare(RiskRule):
    """Keeps each position below a part of the equity."""

    name = "position_share"
    most = 0.25

    def check(self, order: Order, price: float, account: AccountView) -> str | None:
        way = 1 if order.side is Side.BUY else -1
        value = abs(account.position + way * order.quantity) * price
        if value > self.most * account.equity * (1 + 1e-9):
            return f"the position would be {value / account.equity:.0%} of the equity, over {self.most:.0%}"
        return None


class Cooldown(RiskRule):
    """Waits after each entry before opening or adding to the same symbol again."""

    name = "cooldown"
    minutes = 60.0

    def __init__(self, **params: Any) -> None:
        super().__init__(**params)
        self._last: dict[str, int] = {}
        self._last_id: dict[str, str] = {}

    def check(self, order: Order, price: float, account: AccountView) -> str | None:
        if order.client_order_id and self._last_id.get(order.symbol) == order.client_order_id:
            return None
        last = self._last.get(order.symbol)
        if last is not None and order.created_ms - last < self.minutes * 60_000:
            return f"{order.symbol} was traded less than {self.minutes:g} minutes ago"
        return None

    def on_approved(self, order: Order, price: float, account: AccountView) -> None:
        if order.client_order_id and self._last_id.get(order.symbol) == order.client_order_id:
            return
        self._last[order.symbol] = order.created_ms
        if order.client_order_id:
            self._last_id[order.symbol] = order.client_order_id


RISK_RULES: dict[str, type[RiskRule]] = named([TradingHours, PositionShare, Cooldown])
EXECUTION_MODELS: dict[str, type[ExecutionModel]] = named([MakerTaker, PerShare, VolumeImpact])


def find_risk_rule(spec: str) -> type[RiskRule]:
    return find("risk rule", RiskRule, spec, RISK_RULES, _native_kind(NativeRiskRule, _native.GT_RISK_RULE))


def find_execution_model(spec: str) -> type[ExecutionModel]:
    kind = _native_kind(NativeExecutionModel, _native.GT_EXECUTION_MODEL)
    return find("execution model", ExecutionModel, spec, EXECUTION_MODELS, kind)


def fresh(part: Any, find_class: Callable[[str], type]) -> Any:
    """A new one for each engine, because parts can remember things."""
    if isinstance(part, Part):
        return find_class(part.use)(**part.params)
    return part() if isinstance(part, type) else copy.deepcopy(part)


# Compiled parts


class Native(Configurable):
    """A part from a C++ library. Each plugin gets a subclass with its parameters."""

    _is_base: ClassVar[bool] = True
    _info: ClassVar[Any]
    _struct: ClassVar[type[ctypes.Structure]]
    library: ClassVar[Path]

    def create(self) -> ctypes.Structure:
        """A new C struct. Whoever gets it has to call its ``destroy`` in the end."""
        values = self.values()
        params = (_native.Param * len(values))(
            *(_native.Param(n.encode(), float(v)) for n, v in values.items())
        )
        out, error = self._struct(), ctypes.create_string_buffer(160)
        if not self._info.create(params, len(values), byref(out), error, len(error)):
            raise ValueError(
                error.value.decode(errors="replace") or f"{type(self).__name__} can't be created"
            )
        return out


class NativeRiskRule(Native, RiskRule):
    _is_base = True
    _struct = _native.RiskRule


class NativeExecutionModel(Native, ExecutionModel):
    _is_base = True
    _struct = _native.ExecutionModel


def library_plugins(path: Path) -> list[Any]:
    """The plugins in a compiled library."""
    error = ctypes.create_string_buffer(400)
    library = lib.gt_library_open(str(path.resolve()).encode(), error, len(error))
    if not library:
        raise ValueError(error.value.decode(errors="replace"))
    return [lib.gt_library_plugin(library, i).contents for i in range(lib.gt_library_size(library))]


def _native_kind(base: type, kind: int) -> Callable[[Path, str], type]:
    def load(path: Path, name: str) -> type:
        found = {p.name.decode(): p for p in library_plugins(path) if p.kind == kind}
        if name not in found and (name or len(found) != 1):
            raise ValueError(
                f"{path} has no {name or 'single one'} of this kind (it has: {', '.join(found)})"
            )
        name = name or next(iter(found))
        info = found[name]
        defaults = {info.defaults[i].name.decode(): info.defaults[i].value for i in range(info.default_count)}
        return type(
            name, (base,), {"library": path, "_info": info, "_is_base": False, "name": name, **defaults}
        )

    return load


native_kind = _native_kind


# Python parts, as the C structs that the engine takes


class Bridge:
    """Connects parts to one engine, and keeps errors in them until Python can raise them."""

    def __init__(self, engine: Any) -> None:
        self._engine = engine
        self._keep: list[Any] = []  # C holds pointers to these
        self._error: BaseException | None = None

    def add_risk_rule(self, rule: RiskRule) -> None:
        if isinstance(rule, NativeRiskRule):
            struct = rule.create()
        else:

            def check(_: Any, order: Any, price: float, account: Any, reason: Any, capacity: int) -> int:
                try:
                    a = account.contents
                    view = AccountView(a.position, a.gross_exposure, a.equity, a.open_positions)
                    refusal = rule.check(order_from_c(order.contents), price, view)
                except BaseException as error:
                    self._error = self._error or error
                    refusal = "the risk rule failed"
                if not refusal:
                    return 1
                text = refusal.encode()[: capacity - 1] + b"\0"
                ctypes.memmove(reason, text, len(text))
                return 0

            if type(rule).on_approved is RiskRule.on_approved:
                on_approved_cb = _native.ApprovedFunction()
            else:

                def approved(_: Any, order: Any, price: float, account: Any) -> None:
                    try:
                        a = account.contents
                        view = AccountView(a.position, a.gross_exposure, a.equity, a.open_positions)
                        rule.on_approved(order_from_c(order.contents), price, view)
                    except BaseException as error:
                        self._error = self._error or error

                on_approved_cb = _native.ApprovedFunction(approved)

            struct = _native.RiskRule(
                None, _native.CheckFunction(check), on_approved_cb, _native.DestroyFunction()
            )
            self._keep.append((rule, struct))
        lib.gt_engine_add_risk_rule(self._engine, byref(struct))

    def set_execution_model(self, model: ExecutionModel) -> None:
        if isinstance(model, NativeExecutionModel):
            struct = model.create()
        else:
            struct = _native.ExecutionModel(
                None,
                *(self._trade_function(model, n) for n in ("commission", "fill_price", "fill_quantity")),
                _native.DestroyFunction(),
            )
            self._keep.append((model, struct))
        lib.gt_engine_set_execution_model(self._engine, byref(struct))

    def _trade_function(self, model: ExecutionModel, name: str) -> Any:
        if getattr(type(model), name) is getattr(ExecutionModel, name):
            return _native.TradeFunction()  # null, so the engine uses CostConfig
        method = getattr(model, name)

        def call(_: Any, trade: Any) -> float:
            try:
                value = float(method(execution_from_c(trade.contents)))
                if not math.isfinite(value) or (value < 0 and name != "commission"):
                    raise ValueError(f"{type(model).__name__}.{name} returned {value}")
                return value
            except BaseException as error:
                self._error = self._error or error
                return 0.0

        return _native.TradeFunction(call)

    def raise_errors(self) -> None:
        if self._error is not None:
            error, self._error = self._error, None
            raise error


def bar_from_c(b: Any) -> Bar:
    return Bar(b.symbol.decode(errors="replace"), b.timestamp_ms, b.open, b.high, b.low, b.close, b.volume)


def execution_from_c(t: Any) -> Execution:
    bar = bar_from_c(t.bar.contents) if t.bar else None
    symbol = t.symbol.decode(errors="replace")
    return Execution(symbol, Side(t.side), bool(t.is_maker), t.quantity, t.price, t.timestamp_ms, bar)


def order_from_c(o: Any) -> Order:
    return Order(
        client_order_id=o.client_order_id.decode(errors="replace"),
        symbol=o.symbol.decode(errors="replace"),
        side=Side(o.side),
        quantity=o.quantity,
        type=OrderType(o.type),
        time_in_force=TimeInForce(o.time_in_force),
        limit_price=o.limit_price,
        stop_price=o.stop_price,
        reduce_only=bool(o.reduce_only),
        post_only=bool(o.post_only),
        exits=Exits(o.exit_stop_loss, o.exit_take_profit, o.exit_trailing_pct),
        created_ms=o.created_ms,
        status=OrderStatus(o.status),
        filled_quantity=o.filled_quantity,
        average_price=o.average_price,
        commission=o.commission,
        triggered=bool(o.triggered),
        is_exit=bool(o.is_exit),
    )


def bars_to_c(bars: Any) -> Any:
    """An array of C bars."""
    array = (_native.Bar * len(bars))()
    names: dict[str, bytes] = {}
    for target, bar in zip(array, bars, strict=True):
        name = names.get(bar.symbol)
        if name is None:
            name = names[bar.symbol] = bar.symbol.encode()
            if not 0 < len(name) < _native.SYMBOL_SIZE:
                raise ValueError(f"Symbols need 1 to {_native.SYMBOL_SIZE - 1} characters: {bar.symbol!r}")
        target.symbol = name
        target.open, target.high, target.low, target.close = bar.open, bar.high, bar.low, bar.close
        target.volume, target.timestamp_ms = bar.volume, bar.timestamp_ms
    return array


def event_to_c(event: DataEvent) -> tuple[_native.DataEvent, list[Any]]:
    """Marshal a single `DataEvent` into a C ``GtDataEvent`` plus keep-alive buffers."""
    keep: list[Any] = []
    source_b = event.source.encode()
    keep.append(source_b)
    items = list(event.values.items())
    fields = (_native.DataField * len(items))()
    for target, (key, val) in zip(fields, items, strict=True):
        key_b = str(key).encode()
        keep.append(key_b)
        target.key = key_b
        if isinstance(val, bool):
            target.value = 1.0 if val else 0.0
            target.text = None
        elif isinstance(val, int | float):
            target.value = float(val)
            target.text = None
        elif val is not None:
            text_b = str(val).encode()
            keep.append(text_b)
            target.value = 0.0
            target.text = text_b
        else:
            target.value = 0.0
            target.text = None
    keep.append(fields)
    c_event = _native.DataEvent(source_b, event.timestamp_ms, fields if items else None, len(items))
    return c_event, keep


def events_to_c(events: Any) -> tuple[Any, list[Any]]:
    """Marshal a sequence of `DataEvent` records sorted by timestamp for ``gt_backtest``."""
    ordered = sorted(events, key=lambda e: e.timestamp_ms)
    if not ordered:
        return None, []
    array = (_native.DataEvent * len(ordered))()
    keep: list[Any] = []
    for i, ev in enumerate(ordered):
        c_ev, refs = event_to_c(ev)
        array[i] = c_ev
        keep.extend(refs)
    keep.append(array)
    return array, keep


def book_to_c(book: OrderBook) -> _native.OrderBook:
    """Marshal a Python `OrderBook` snapshot into a C ``GtOrderBook``."""
    out = _native.OrderBook()
    out.symbol = book.symbol.encode()[: _native.SYMBOL_SIZE - 1]
    out.timestamp_ms = book.timestamp_ms
    out.sequence = book.sequence
    bids = sorted(book.bids, key=lambda lvl: lvl.price, reverse=True)[: _native.BOOK_DEPTH]
    asks = sorted(book.asks, key=lambda lvl: lvl.price)[: _native.BOOK_DEPTH]
    out.bid_count = len(bids)
    out.ask_count = len(asks)
    for i, lvl in enumerate(bids):
        out.bids[i] = _native.BookLevel(lvl.price, lvl.quantity)
    for i, lvl in enumerate(asks):
        out.asks[i] = _native.BookLevel(lvl.price, lvl.quantity)
    return out
