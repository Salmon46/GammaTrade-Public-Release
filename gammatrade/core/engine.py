"""The C++ engine, seen from Python."""

from __future__ import annotations

from collections.abc import Sequence
from ctypes import byref, c_double, c_int32, c_uint8, create_string_buffer
from typing import TYPE_CHECKING

from gammatrade.core import _native
from gammatrade.core._native import lib
from gammatrade.core.models import (
    Bar,
    CostConfig,
    DataEvent,
    Exits,
    InstrumentSpec,
    Order,
    OrderBook,
    OrderStatus,
    Portfolio,
    Position,
    RejectReason,
    Report,
    RiskConfig,
    Side,
    Tick,
)
from gammatrade.core.parts import (
    Bridge,
    bars_to_c,
    book_to_c,
    events_to_c,
    find_execution_model,
    find_risk_rule,
    fresh,
    order_from_c,
)

if TYPE_CHECKING:
    from gammatrade.native import NativeStrategy


class Engine:
    """Checks orders against the risk limits, tracks them, and keeps positions, cash and P&L.

    It fills orders itself from the prices it is given. With ``live=True`` a venue fills them,
    and `venue_update` tells the engine what happened. After `on_tick`, orders fill at once, or with
    ``fill_on_next_tick=True`` at the next price.
    """

    def __init__(
        self,
        costs: CostConfig | None = None,
        risk: RiskConfig | None = None,
        live: bool = False,
        fill_on_next_tick: bool = False,
    ) -> None:
        costs, risk = costs or CostConfig(), risk or RiskConfig()
        self.live = live
        self._handle = lib.gt_engine_create(
            byref(
                _native.EngineConfig(
                    costs.cash,
                    costs.slippage_bps,
                    costs.commission_bps,
                    costs.max_volume_share,
                    costs.borrow_rate,
                    costs.factor,
                    costs.latency_ms,
                    live,
                    fill_on_next_tick,
                )
            ),
            byref(
                _native.RiskConfig(
                    risk.max_order_size,
                    risk.max_order_value,
                    risk.max_position_value,
                    risk.max_drawdown,
                    risk.max_daily_loss,
                    risk.max_leverage,
                    risk.max_positions,
                    risk.max_orders_per_second,
                    risk.allow_short,
                    risk.max_price_deviation_pct,
                    risk.max_staleness_ms,
                )
            ),
        )
        self._symbols: dict[str, bytes] = {}
        self._parts = Bridge(self._handle)
        for rule in risk.rules:
            self._parts.add_risk_rule(fresh(rule, find_risk_rule))
        if costs.model is not None:
            self._parts.set_execution_model(fresh(costs.model, find_execution_model))

    def __del__(self) -> None:
        handle, self._handle = getattr(self, "_handle", None), None
        if handle:
            lib.gt_engine_destroy(handle)

    def register_instrument(self, spec: InstrumentSpec) -> None:
        """Register tick/lot precision, minimum notional, and maker/taker fees for a symbol."""
        c_spec = _native.InstrumentSpec(
            self._symbol(spec.symbol),
            spec.tick_size,
            spec.lot_size,
            spec.min_notional,
            spec.maker_fee_bps,
            spec.taker_fee_bps,
        )
        lib.gt_engine_register_instrument(self._handle, byref(c_spec))

    # Prices

    def on_bars(self, bars: Sequence[Bar]) -> list[Report]:
        """Process bars that closed at the same time."""
        return self._reports(lib.gt_engine_on_bars(self._handle, bars_to_c(bars), len(bars)))

    def on_tick(self, tick: Tick) -> list[Report]:
        waiting = lib.gt_engine_on_tick(
            self._handle, self._symbol(tick.symbol), tick.price, tick.bid, tick.ask, tick.timestamp_ms
        )
        return self._reports(waiting)

    def on_book(self, book: OrderBook) -> list[Report]:
        """Update the Level-2 order book for ``book.symbol`` and evaluate triggered orders/exits."""
        c_book = book_to_c(book)
        return self._reports(lib.gt_engine_on_book(self._handle, byref(c_book)))

    def on_book_delta(
        self,
        symbol: str,
        side: Side,
        price: float,
        quantity: float,
        sequence: int,
        timestamp_ms: int,
    ) -> tuple[list[Report], bool]:
        """Apply an incremental L2 delta; returns ``(reports, sequence_gap_detected)``."""
        gap = c_int32(0)
        waiting = lib.gt_engine_on_book_delta(
            self._handle,
            self._symbol(symbol),
            int(side),
            price,
            quantity,
            sequence,
            timestamp_ms,
            byref(gap),
        )
        return self._reports(waiting), bool(gap.value)

    def run(
        self,
        strategy: NativeStrategy,
        bars: Sequence[Bar],
        old: int,
        events: Sequence[DataEvent] = (),
    ) -> tuple[list[float], list[bool]]:
        """Backtest a compiled C++ strategy natively inside the C++ engine.

        The first ``old`` bars warm up indicators without invoking ``on_bar``. Optional
        O-Adapter ``events`` are delivered chronologically to ``Strategy::on_data``.
        Returns equity and exposure series for each distinct bar timestamp.
        """
        count = len(bars)
        equity, exposed = (c_double * count)(), (c_uint8 * count)()
        error = create_string_buffer(400)
        c_events, keep_alive = events_to_c(events)
        struct = strategy.create()
        try:
            steps = lib.gt_backtest(
                self._handle,
                byref(struct),
                bars_to_c(bars),
                count,
                old,
                c_events,
                len(events),
                equity,
                exposed,
                error,
                len(error),
            )
        finally:
            struct.destroy(struct.self)
            del keep_alive
        self._parts.raise_errors()
        if steps < 0:
            raise ValueError(error.value.decode(errors="replace"))
        return list(equity[:steps]), [bool(e) for e in exposed[:steps]]

    def take_reports(self) -> list[Report]:
        """The reports of `run`."""
        return self._reports(lib.gt_engine_waiting(self._handle))

    # Orders

    def submit(self, order: Order) -> Report:
        out = _native.Report()
        lib.gt_engine_submit(self._handle, byref(self._order_to_c(order)), byref(out))
        self._parts.raise_errors()
        return report_from_c(out)

    def cancel(self, client_order_id: str) -> Report | None:
        out = _native.Report()
        changed = lib.gt_engine_cancel(self._handle, client_order_id.encode(), byref(out))
        return report_from_c(out) if changed else None

    def amend(
        self,
        client_order_id: str,
        *,
        quantity: float = 0.0,
        limit_price: float = 0.0,
        stop_price: float = 0.0,
        now_ms: int = 0,
    ) -> Report | None:
        """Change an open order. A smaller quantity at the same price keeps its place in the queue.

        ``now_ms`` is for the rate and staleness limits, by default the time of the last price.
        """
        out = _native.Report()
        changed = lib.gt_engine_amend(
            self._handle, client_order_id.encode(), quantity, limit_price, stop_price, now_ms, byref(out)
        )
        self._parts.raise_errors()
        if changed or out.reject_reason != 0:
            return report_from_c(out)
        return None

    def check_amend(
        self,
        client_order_id: str,
        *,
        quantity: float = 0.0,
        limit_price: float = 0.0,
        stop_price: float = 0.0,
        now_ms: int = 0,
        record: bool = False,
    ) -> tuple[bool, Report]:
        """Whether `amend` would accept a change, and if not, why.

        ``record`` counts it towards the rate limit, for a change that is sent to a venue.
        """
        out = _native.Report()
        ok = lib.gt_engine_check_amend(
            self._handle,
            client_order_id.encode(),
            quantity,
            limit_price,
            stop_price,
            now_ms,
            record,
            byref(out),
        )
        self._parts.raise_errors()
        return bool(ok), report_from_c(out)

    def set_exits(self, symbol: str, exits: Exits) -> bool:
        return bool(
            lib.gt_engine_set_exits(
                self._handle, self._symbol(symbol), exits.stop_loss, exits.take_profit, exits.trailing_stop
            )
        )

    def venue_update(
        self,
        client_order_id: str,
        status: OrderStatus,
        filled_quantity: float,
        average_price: float,
        commission: float,
        timestamp_ms: int,
        message: str = "",
    ) -> Report | None:
        """Record what the venue says about an order. All amounts are totals for the order.

        Returns None if this isn't news.
        """
        out = _native.Report()
        changed = lib.gt_engine_venue_update(
            self._handle, client_order_id.encode(), int(status), filled_quantity, average_price,
            commission, timestamp_ms, message.encode(), byref(out),
        )  # fmt: skip
        return report_from_c(out) if changed else None

    def remove_from_position(self, symbol: str, quantity: float) -> None:
        """Take out coins that the venue kept as a fee."""
        lib.gt_engine_remove_from_position(self._handle, self._symbol(symbol), quantity)

    # Account

    def equity(self) -> float:
        return lib.gt_engine_equity(self._handle)

    def last_price(self, symbol: str) -> float:
        return lib.gt_engine_last_price(self._handle, self._symbol(symbol))

    def snapshot_struct(self) -> _native.Snapshot:
        out = _native.Snapshot()
        lib.gt_engine_snapshot(self._handle, byref(out))
        return out

    def portfolio(self) -> Portfolio:
        out = self.snapshot_struct()
        return Portfolio(
            out.initial_cash, out.cash, out.equity, out.peak_equity, out.realized_pnl,
            out.unrealized_pnl, out.commission, out.drawdown, out.max_drawdown, out.orders,
            out.fills, out.rejects, bool(out.halted), bool(out.halted_today), out.day, out.day_start_equity,
            self.halt_reason if out.halted else "",
        )  # fmt: skip

    def position_struct(self, symbol: str) -> _native.Position:
        out = _native.Position()
        lib.gt_engine_position(self._handle, self._symbol(symbol), byref(out))
        return out

    def position(self, symbol: str) -> Position:
        return _position(self.position_struct(symbol))

    def positions(self) -> list[Position]:
        """Positions that are open, or were open earlier."""
        count = lib.gt_engine_positions(self._handle, None, 0)
        array = (_native.Position * count)()
        lib.gt_engine_positions(self._handle, array, count)
        return [_position(p) for p in array]

    def open_orders(self) -> list[Order]:
        count = lib.gt_engine_open_orders(self._handle, None, 0)
        if not count:
            return []
        array = (_native.Order * count)()
        lib.gt_engine_open_orders(self._handle, array, count)
        return [order_from_c(o) for o in array]

    def halt(self, reason: str) -> None:
        """Refuse every order that doesn't close a position."""
        lib.gt_engine_halt(self._handle, reason.encode())

    def resume(self) -> None:
        lib.gt_engine_resume(self._handle)

    @property
    def halt_reason(self) -> str:
        """Why trading is halted, or an empty string."""
        out = create_string_buffer(160)
        lib.gt_engine_halt_reason(self._handle, out, len(out))
        return out.value.decode(errors="replace")

    # Restarts

    def restore(self, portfolio: Portfolio, positions: Sequence[Position], orders: Sequence[Order]) -> None:
        """Continue from what `portfolio`, `positions` and `open_orders` returned."""
        lib.gt_engine_restore_account(
            self._handle, portfolio.cash, portfolio.realized_pnl, portfolio.commission, portfolio.peak_equity
        )
        before = _native.Snapshot(
            halted=portfolio.halted, halted_today=portfolio.halted_today, day=portfolio.day,
            day_start_equity=portfolio.day_start_equity,
        )  # fmt: skip
        lib.gt_engine_restore_limits(self._handle, byref(before), portfolio.halt_reason.encode())
        for p in positions:
            lib.gt_engine_restore_position(
                self._handle,
                byref(
                    _native.Position(
                        self._symbol(p.symbol), p.quantity, p.average_price, p.realized_pnl, p.last_price,
                        p.exits.stop_loss, p.exits.take_profit, p.exits.trailing_stop, p.best_price,
                    )
                ),
            )  # fmt: skip
        for order in orders:
            lib.gt_engine_restore_order(self._handle, byref(self._order_to_c(order)))

    def _symbol(self, symbol: str) -> bytes:
        encoded = self._symbols.get(symbol)
        if encoded is None:
            encoded = symbol.encode()
            if not 0 < len(encoded) < _native.SYMBOL_SIZE:
                raise ValueError(f"Symbols need 1 to {_native.SYMBOL_SIZE - 1} characters: {symbol!r}")
            self._symbols[symbol] = encoded
        return encoded

    def _order_to_c(self, order: Order) -> _native.Order:
        order_id = order.client_order_id.encode()
        if not 0 < len(order_id) < _native.ORDER_ID_SIZE:
            raise ValueError(f"Order ids need 1 to {_native.ORDER_ID_SIZE - 1} characters: {order_id!r}")
        return _native.Order(
            0, order_id, self._symbol(order.symbol), order.side, order.type, order.time_in_force,
            order.status, order.reduce_only, order.post_only, order.triggered, order.is_exit,
            order.quantity, order.filled_quantity, order.limit_price, order.stop_price,
            order.average_price, order.commission, order.created_ms, order.exits.stop_loss,
            order.exits.take_profit, order.exits.trailing_stop,
        )  # fmt: skip

    def _reports(self, waiting: int) -> list[Report]:
        self._parts.raise_errors()
        if not waiting:
            return []
        array = (_native.Report * waiting)()
        count = lib.gt_engine_take_reports(self._handle, array, waiting)
        return [report_from_c(array[i]) for i in range(count)]


def benchmark(orders: int = 1_000_000) -> float:
    """Nanoseconds the C++ engine takes per market order, including risk checks and accounting."""
    return lib.gt_benchmark(orders) / orders


def benchmark_ipc(messages: int = 50_000) -> dict[str, dict[str, float]]:
    """Measure p50/p95/p99/p99.9 nanosecond latencies for in-process vs. lock-free SPSC IPC."""
    inproc, spsc = _native.LatencyStats(), _native.LatencyStats()
    lib.gt_benchmark_ipc(messages, byref(inproc), byref(spsc))

    def _pack(s: _native.LatencyStats) -> dict[str, float]:
        return {
            "min_ns": s.min_ns,
            "p50_ns": s.p50_ns,
            "p95_ns": s.p95_ns,
            "p99_ns": s.p99_ns,
            "p999_ns": s.p999_ns,
            "max_ns": s.max_ns,
            "mean_ns": s.mean_ns,
            "samples": float(s.samples),
        }

    return {"in_process": _pack(inproc), "lock_free_spsc": _pack(spsc)}


def report_from_c(r: _native.Report) -> Report:
    return Report(
        client_order_id=r.client_order_id.decode(errors="replace"),
        symbol=r.symbol.decode(errors="replace"),
        side=Side(r.side),
        status=OrderStatus(r.status),
        quantity=r.quantity,
        filled_quantity=r.filled_quantity,
        average_price=r.average_price,
        last_quantity=r.last_quantity,
        last_price=r.last_price,
        commission=r.commission,
        realized_pnl=r.realized_pnl,
        timestamp_ms=r.timestamp_ms,
        reject_reason=RejectReason(r.reject_reason),
        is_exit=bool(r.is_exit),
        message=r.message.decode(errors="replace"),
    )


def _position(p: _native.Position) -> Position:
    return Position(
        symbol=p.symbol.decode(errors="replace"),
        quantity=p.quantity,
        average_price=p.average_price,
        realized_pnl=p.realized_pnl,
        last_price=p.last_price,
        exits=Exits(p.stop_loss, p.take_profit, p.trailing_pct),
        best_price=p.best_price,
    )
