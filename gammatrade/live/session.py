"""Runs a strategy on live prices, with simulated or real orders."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import time
import uuid
from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace

from gammatrade.adapters.base import ExternalAdapter
from gammatrade.core.engine import Engine
from gammatrade.core.models import (
    Bar,
    CostConfig,
    Exits,
    InstrumentSpec,
    Order,
    OrderBook,
    OrderStatus,
    OrderType,
    Position,
    RejectReason,
    Report,
    RiskConfig,
    Side,
    Tick,
    TimeInForce,
    timeframe_ms,
)
from gammatrade.live.observers import Observer
from gammatrade.live.state import SessionInUse, SessionState, SessionStore, TrackedOrder
from gammatrade.strategy import GUARD, Strategy
from gammatrade.venues.base import Venue, VenueError, VenueOrder, changes

logger = logging.getLogger("gammatrade.live")

BAR_GRACE_MS = 2_000  # how long to wait for the last trades of a bar, in a quiet market
LOST_ORDER_MS = 30_000  # an order the venue doesn't know after this long never arrived
QUIET_SECONDS = 300.0
STOP_LIMIT_ROOM = 0.05  # a stop-limit sells down to 5% below the stop
TRAIL_STEP = 0.001  # move the stop at the venue once the trailing stop is 0.1% further
BALANCE_DELAY = 5.0  # seconds that a venue may need to count the last trade
HEARTBEAT_SECONDS = 5.0
TRAIL_SECONDS = 15.0
DAY_MS = 86_400_000


@dataclass
class _FillLedger:
    tracked: TrackedOrder
    filled: float = 0.0
    avg_price: float = 0.0
    commission: float = 0.0
    realized_pnl: float = 0.0
    closed_qty: float = 0.0
    closed_cost: float = 0.0


class _StrategyError(Exception):
    """Wraps an error in the strategy, so that it isn't taken for a lost connection."""


class LiveSession:
    """One strategy on live prices.

    ``prices`` is where trades come from. Orders go to ``venue``, or are filled by the engine at
    live prices if it is None (paper trading). With a ``store`` the session can be stopped and
    continued.
    """

    def __init__(
        self,
        strategy: Strategy,
        symbols: Sequence[str],
        prices: Venue,
        venue: Venue | None = None,
        *,
        timeframe: str = "1h",
        costs: CostConfig | None = None,
        risk: RiskConfig | None = None,
        store: SessionStore | None = None,
        observers: Sequence[Observer] = (),
        external: Sequence[ExternalAdapter] = (),
        warm_up: int = 500,
        setup: str = "",
        stream_books: bool = False,
        book_depth: int = 20,
        reconcile_policy: str = "halt",
        instruments: Mapping[str, InstrumentSpec] | Sequence[InstrumentSpec] | None = None,
    ) -> None:
        if not symbols:
            raise ValueError("No symbols given")
        if reconcile_policy not in ("halt", "adopt", "flatten"):
            raise ValueError(
                f"Unknown reconcile_policy {reconcile_policy!r}; use 'halt', 'adopt', or 'flatten'"
            )
        self.strategy = strategy
        self.symbols = list(dict.fromkeys(symbols))
        self.prices = prices
        self.venue = venue
        self.timeframe = timeframe
        self.costs = costs or CostConfig()
        self.risk = risk or RiskConfig()
        self.engine = Engine(self.costs, risk, live=venue is not None, fill_on_next_tick=True)
        if instruments:
            items = instruments.values() if isinstance(instruments, Mapping) else instruments
            for spec in items:
                self.engine.register_instrument(spec)
        self.store = store
        self.observers = list(observers)
        self.external = list(external)
        self.warm_up_bars = warm_up
        self._setup = setup
        from gammatrade.venues.routing import DepthAwareRouter

        self.stream_books = stream_books
        self._watch_router_books = not stream_books and isinstance(
            getattr(venue, "router", None), DepthAwareRouter
        )
        self.book_depth = book_depth
        self.reconcile_policy = reconcile_policy

        self._length = timeframe_ms(timeframe)
        self._building: dict[int, dict[str, Bar]] = defaultdict(dict)  # closing time -> symbol -> bar
        self._last_bar: dict[str, int] = {}
        self._partial_until = 0  # bars up to here started before the prices did
        self._orders: dict[str, TrackedOrder] = {}
        self._order_fills: dict[str, _FillLedger] = {}
        self._recent_filled: dict[str, _FillLedger] = {}
        self._outbox: asyncio.Queue[str] = asyncio.Queue()
        self._locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._local_stops: set[str] = set()  # stop orders the venue doesn't have
        self._failed_exits: dict[str, int] = defaultdict(int)
        self._guarding = venue is not None  # keep stop losses at the venue
        self._guard_failures: dict[str, int] = defaultdict(int)
        self._guard_after: dict[str, float] = {}  # when to try again after a refusal
        self._withdrawing: set[str] = set()  # orders we asked the venue to cancel
        self._expired: set[str] = set()  # day orders of an earlier day
        self._unanswered: dict[str, float] = {}  # since when the venue can't say how an order is doing
        self._lost = False  # another process runs this session now
        self._last_tick = 0.0
        self._latest: dict[str, Tick] = {}
        self._seen: dict[str, int] = {}  # when the last trade of each symbol was, by the venue's clock
        self._has_trades: set[str] = set()
        self._quiet = False
        self._was_halted = False
        self._stopping = asyncio.Event()
        self._bar_ended = asyncio.Event()
        self._close_on_stop = False
        self._pending_flatten: set[str] = set()

    def describe(self) -> str:
        where = self.venue.describe() if self.venue else f"paper trading at {self.prices.name} prices"
        name = getattr(self.strategy, "name", type(self.strategy).__name__)
        return f"{name} on {', '.join(self.symbols)}, {self.timeframe} bars, {where}"

    # What strategies use

    @property
    def now_ms(self) -> int:
        return int(time.time() * 1000)

    def submit(self, order: Order) -> Report:
        if order.symbol not in self.symbols:
            raise ValueError(f"{order.symbol} is not part of this session ({', '.join(self.symbols)})")
        report = self.engine.submit(order)
        if self.venue is not None and report.status is OrderStatus.SUBMITTED:
            self._track(order.client_order_id)
        self._record(report)
        return report

    def cancel(self, client_order_id: str) -> None:
        if self.venue is None:
            report = self.engine.cancel(client_order_id)
            if report:
                self._record(report)
            return
        tracked = self._orders.get(client_order_id)
        if tracked is None:
            return
        if not tracked.sent:
            self._local_stops.discard(client_order_id)
            self._update(VenueOrder(client_order_id, "", OrderStatus.CANCELLED, message="cancelled"))
        else:
            self._background(self._cancel(tracked))

    def amend(
        self,
        client_order_id: str,
        *,
        quantity: float = 0.0,
        limit_price: float = 0.0,
        stop_price: float = 0.0,
    ) -> Report | None:
        if self.venue is None:
            report = self.engine.amend(
                client_order_id,
                quantity=quantity,
                limit_price=limit_price,
                stop_price=stop_price,
                now_ms=self.now_ms,
            )
            if report and report.status is not OrderStatus.REJECTED:
                self._record(report)
            return report
        tracked = self._orders.get(client_order_id)
        if tracked is None:
            return None
        if not all(math.isfinite(v) and v >= 0 for v in (quantity, limit_price, stop_price)):
            msg = "amend rejected: quantity and prices must be finite and non-negative"
            self._problem(f"{msg} for {client_order_id}")
            return Report(
                client_order_id=client_order_id,
                symbol=tracked.order.symbol,
                side=tracked.order.side,
                status=OrderStatus.REJECTED,
                quantity=tracked.order.quantity,
                filled_quantity=tracked.order.filled_quantity,
                last_quantity=0.0,
                last_price=0.0,
                average_price=tracked.order.average_price,
                commission=tracked.order.commission,
                realized_pnl=0.0,
                timestamp_ms=self.now_ms,
                reject_reason=RejectReason.INVALID_ORDER,
                message=msg,
            )
        proposed = replace(
            tracked.order,
            quantity=quantity if quantity > 0 else tracked.order.quantity,
            limit_price=limit_price if limit_price > 0 else tracked.order.limit_price,
            stop_price=stop_price if stop_price > 0 else tracked.order.stop_price,
        )
        if not tracked.sent:
            ok, check_rep = self.engine.check_amend(
                client_order_id,
                quantity=proposed.quantity,
                limit_price=proposed.limit_price,
                stop_price=proposed.stop_price,
                now_ms=self.now_ms,
            )
            if not ok:
                self._problem(f"Amend blocked by risk limits for {client_order_id}: {check_rep.message}")
                return check_rep
            tracked.order = proposed
            return self.engine.amend(
                client_order_id,
                quantity=proposed.quantity,
                limit_price=proposed.limit_price,
                stop_price=proposed.stop_price,
            )
        if not hasattr(self.venue, "amend"):
            msg = f"{self.venue.name} does not support in-place order amend; cancel and resubmit instead"
            self._problem(msg)
            return Report(
                client_order_id=client_order_id,
                symbol=tracked.order.symbol,
                side=tracked.order.side,
                status=OrderStatus.REJECTED,
                quantity=tracked.order.quantity,
                filled_quantity=tracked.order.filled_quantity,
                last_quantity=0.0,
                last_price=0.0,
                average_price=tracked.order.average_price,
                commission=tracked.order.commission,
                realized_pnl=0.0,
                timestamp_ms=self.now_ms,
                message=msg,
            )
        ok, check_rep = self.engine.check_amend(
            client_order_id,
            quantity=proposed.quantity,
            limit_price=proposed.limit_price,
            stop_price=proposed.stop_price,
            now_ms=self.now_ms,
            record=True,
        )
        if not ok:
            self._problem(f"Amend blocked by risk limits for {client_order_id}: {check_rep.message}")
            return check_rep
        self._background(self._amend_live(tracked, proposed))
        return None

    async def _amend_live(self, tracked: TrackedOrder, proposed: Order) -> None:
        assert self.venue is not None
        try:
            answer = await self.venue.amend(proposed)  # type: ignore[attr-defined]
        except Exception as error:
            self._problem(f"Could not amend order {tracked.order.client_order_id}: {_text(error)}")
            return
        tracked.order = proposed
        self.engine.amend(
            proposed.client_order_id,
            quantity=proposed.quantity,
            limit_price=proposed.limit_price,
            stop_price=proposed.stop_price,
        )
        self._update(answer)

    # Running

    def stop(self) -> None:
        """Make `run` return."""
        self._stopping.set()

    async def run(self, close_positions: bool = False) -> None:
        """Trade until `stop`. Raises VenueError if the venue or its settings are wrong."""
        tasks: list[asyncio.Task[None]] = []
        self._tasks: set[asyncio.Task[None]] = set()
        started = False
        try:
            state = await self._open(self.store) if self.store else None
            tasks.append(asyncio.create_task(self._stay_alive()))
            if state is not None and self.venue is not None and state.venue is not None:
                self.venue.load_state(state.venue)
            if self.venue is not None:
                await self.venue.connect()
            if state is not None:
                self._restore(state)
            self.strategy.start(self)
            if self.venue is not None:
                await self._check_account(first_run=state is None)
            await self._warm_up()
            if state is not None and state.strategy is not None:
                self.strategy.load_state(state.strategy)
            started = True
            if self.store:
                if self._setup:
                    self.store.save_setup(self._setup)
                self.store.add_equity(self.now_ms, self.engine.equity())
                self._save()
            self._tell("on_start")
            loops = [self._follow_prices(), self._close_bars_on_time(), self._housekeeping()]
            if self.stream_books:
                loops.append(self._follow_books())
            elif self._watch_router_books:
                loops.append(self._watch_books_for_routing())
            all_sources = [*self.external, *self.strategy.data_sources()]
            loops += [self._follow_data(source) for source in all_sources]
            if self.venue is not None:
                loops += [self._send_orders(), self._follow_orders(), self._guard_positions()]
                loops.append(self._hear_changes())
            tasks += [asyncio.create_task(loop) for loop in loops]
            stopping = asyncio.create_task(self._stopping.wait())
            tasks.append(stopping)  # type: ignore[arg-type]
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
            if self._lost:
                pass
            elif close_positions or self._close_on_stop:
                await self._close_everything()
            elif self.venue is not None:
                await self._leave_guarded()
        finally:
            for task in [*tasks, *self._tasks]:
                task.cancel()
            await asyncio.gather(*tasks, *self._tasks, return_exceptions=True)
            try:
                if started:
                    self.strategy.on_stop()
                    self._save()
                    self._tell("on_stop")
                if self.venue is not None:
                    try:
                        await self.venue.close()
                    except Exception as error:
                        logger.warning("Could not close venue %s cleanly: %s", self.venue.name, _text(error))
                    else:
                        if started:
                            self._save()
                if self.prices is not self.venue:
                    with contextlib.suppress(Exception):
                        await self.prices.close()
            finally:
                if self.store:
                    self.store.close()

    async def _close_everything(self) -> None:
        self._guarding = False
        for order in self.engine.open_orders():
            self.cancel(order.client_order_id)
        for position in self.engine.positions():
            if position.is_open:
                self.strategy.close(position.symbol)
                if self.venue is None and position.symbol in self._latest:
                    # Without waiting for a trade, which can take long in a quiet market
                    self._on_tick(
                        replace(self._latest[position.symbol], timestamp_ms=self.now_ms, volume=0.0)
                    )
        for _ in range(60):
            if not any(p.is_open for p in self.engine.positions()):
                return
            await asyncio.sleep(0.5)
        self._problem("Some positions did not close in time")

    # Prices

    async def _warm_up(self) -> None:
        """Give the indicators past bars, so that the first new bar can already be traded."""
        if self.warm_up_bars:
            end = self.now_ms // self._length * self._length
            start = end - self.warm_up_bars * self._length
            longer = {t: timeframe_ms(t) for t in self.strategy.longer_timeframes()}
            if longer:
                # The short bars have to begin with a whole long one
                start = start // max(longer.values()) * max(longer.values())
            for timeframe, length in longer.items():
                await self._add_longer_bars(timeframe, start - self.warm_up_bars * length, start)
            await self._add_past_bars(start, end)

    async def _add_longer_bars(self, timeframe: str, start_ms: int, end_ms: int) -> None:
        for symbol in self.symbols:
            try:
                bars = await asyncio.to_thread(self.prices.fetch_bars, symbol, timeframe, start_ms, end_ms)
            except (VenueError, OSError) as error:
                self._problem(f"No past {timeframe} bars for {symbol}, so indicators start empty: {error}")
                continue
            for bar in bars:
                self.strategy.warm_up_longer(timeframe, bar)

    async def _add_past_bars(self, start_ms: int, end_ms: int, only: str = "") -> None:
        bars: list[Bar] = []
        for symbol in [only] if only else self.symbols:
            begin = max(start_ms, self._last_bar.get(symbol, 0))
            if begin >= end_ms:
                continue
            try:
                bars += await asyncio.to_thread(self.prices.fetch_bars, symbol, self.timeframe, begin, end_ms)
            except (VenueError, OSError) as error:
                if only:
                    logger.debug("No bars to fill the gap of %s: %s", symbol, error)
                    continue
                self._problem(f"No past bars for {symbol}, so indicators start empty: {error}")
        ready = {}
        for bar in sorted(bars, key=lambda b: b.timestamp_ms):
            ready[bar.symbol] = self.strategy.warm_up(bar)
            self._last_bar[bar.symbol] = bar.timestamp_ms
        for symbol, is_ready in ready.items():
            if not is_ready:
                logger.info("%s needs more bars before the strategy starts on it", symbol)

    async def _follow_prices(self) -> None:
        delay, connected_at = 1.0, 0.0
        while True:
            self._partial_until = (self.now_ms // self._length + 1) * self._length
            connected_at = time.monotonic()
            try:
                async for tick in self.prices.stream(self.symbols):
                    with _strategy_errors():
                        self._on_tick(tick)
                raise ConnectionError("the price stream ended")
            except _StrategyError as error:
                raise error.__cause__ or error from None
            except VenueError:
                raise
            except Exception as error:
                if time.monotonic() - connected_at > 60:
                    delay = 1.0
                self._problem(f"Lost the price stream, trying again in {delay:.0f}s: {_text(error)}")
            await asyncio.sleep(delay)
            delay = min(2 * delay, 60.0)
            # Bars missed in the meantime go to the indicators only. Their prices are gone.
            self._building.clear()
            end = self.now_ms // self._length * self._length
            await self._add_past_bars(min(self._last_bar.values(), default=end), end)

    async def _follow_books(self) -> None:
        delay = 1.0
        source = self.venue if self.venue is not None and hasattr(self.venue, "router") else self.prices
        while True:
            try:
                async for book in source.stream_order_books(self.symbols, depth=self.book_depth):
                    with _strategy_errors():
                        self._on_book(book)
                raise ConnectionError("the order-book stream ended")
            except _StrategyError as error:
                raise error.__cause__ or error from None
            except VenueError as error:
                self._problem(f"No order books, so on_book is never called: {_text(error)}")
                await asyncio.Event().wait()  # the session goes on without them
            except Exception as error:
                self._problem(f"Lost L2 order-book stream, retrying in {delay:.0f}s: {_text(error)}")
            await asyncio.sleep(delay)
            delay = min(2 * delay, 60.0)

    async def _watch_books_for_routing(self) -> None:
        """Keep L2 books updated inside CombinedVenue for DepthAwareRouter without feeding the engine."""
        assert self.venue is not None
        delay = 1.0
        while True:
            try:
                async for _ in self.venue.stream_order_books(self.symbols, depth=self.book_depth):
                    pass
                raise ConnectionError("the order-book stream ended")
            except VenueError as error:
                logger.info("Router L2 book stream unavailable: %s", error)
                await asyncio.Event().wait()  # the router compares quotes instead
            except Exception as error:
                logger.warning("Lost router L2 book stream, retrying in %.0fs: %s", delay, _text(error))
            await asyncio.sleep(delay)
            delay = min(2 * delay, 60.0)

    def _on_book(self, book: OrderBook) -> None:
        if book.symbol not in self.symbols or book.mid_price <= 0:
            return
        reports = self.engine.on_book(book)
        for report in reports:
            self._record(report)
            if self.venue is not None and report.status is OrderStatus.SUBMITTED and report.is_exit:
                self._track(report.client_order_id)
        self.strategy.on_book(book)

    def _on_tick(self, tick: Tick) -> None:
        if tick.price <= 0 or tick.symbol not in self.symbols:
            return
        self._last_tick = time.monotonic()
        self._latest[tick.symbol] = tick
        if tick.volume > 0:
            self._has_trades.add(tick.symbol)
        if tick.volume > 0 or tick.symbol not in self._has_trades:
            # A quote may overtake the last trade before it, so it only counts where there are no trades
            self._seen[tick.symbol] = max(tick.timestamp_ms, self._seen.get(tick.symbol, 0))
        self._quiet = False
        reports = self.engine.on_tick(tick)
        for report in reports:
            if self.venue is not None and report.is_exit and report.status is OrderStatus.SUBMITTED:
                self._track(report.client_order_id)
            self._record(report)
        self._trigger_local_stops(tick)
        self._add_to_bar(tick)
        self.strategy.on_tick(tick)
        self._tell("on_tick", tick)
        if self.engine.halt_reason and not self._was_halted:
            self._problem(f"No new positions: {self.engine.halt_reason}")
        self._was_halted = bool(self.engine.halt_reason)

    def _add_to_bar(self, tick: Tick) -> None:
        closes = (tick.timestamp_ms // self._length + 1) * self._length
        if closes <= self._last_bar.get(tick.symbol, 0):
            return  # too late, the bar is done
        bar = self._building[closes].get(tick.symbol)
        price = tick.price
        if bar is None:
            bar = Bar(tick.symbol, closes, price, price, price, price, tick.volume)
        else:
            bar = Bar(
                tick.symbol,
                closes,
                bar.open,
                max(bar.high, price),
                min(bar.low, price),
                price,
                bar.volume + tick.volume,
            )
        self._building[closes][tick.symbol] = bar
        if min(self._building) <= self._seen_until():
            self._bar_ended.set()

    def _seen_until(self) -> int:
        """The time up to which the trades of all symbols are known. Venues send them in order."""
        return min(self._seen.values()) if len(self._seen) == len(self.symbols) else 0

    async def _close_bars_on_time(self) -> None:
        while True:
            now = self.now_ms
            next_close = (now // self._length + 1) * self._length
            if self._ended_bars(now):
                await self._close_bars(now)
                continue
            self._bar_ended.clear()
            with contextlib.suppress(TimeoutError):
                wait = min(1.0, (next_close + BAR_GRACE_MS - now) / 1000)
                await asyncio.wait_for(self._bar_ended.wait(), wait)

    def _ended_bars(self, now_ms: int) -> list[int]:
        """Bars that nothing can change any more, or that waited long enough for a late trade."""
        seen = self._seen_until()
        return sorted(t for t in self._building if t <= seen or t + BAR_GRACE_MS <= now_ms)

    async def _close_bars(self, now_ms: int) -> None:
        for closes in self._ended_bars(now_ms):
            bars = self._building.pop(closes)
            for symbol in bars:
                last = self._last_bar.get(symbol, closes)
                missed = closes - last > self._length
                if missed:
                    # Nobody traded, or the venue's library lost its connection without a word
                    await self._add_past_bars(last, closes - self._length, only=symbol)
                if closes <= self._partial_until:
                    # The prices started in the middle of this bar, so ask for the whole one
                    bars[symbol] = await self._complete(bars[symbol])
                elif missed:
                    bars[symbol] = await self._complete(bars[symbol], attempts=1)
            self.on_bars([bars[s] for s in self.symbols if s in bars])

    async def _complete(self, partial: Bar, attempts: int = 3) -> Bar:
        for attempt in range(attempts):
            with contextlib.suppress(VenueError, OSError):
                found = await asyncio.to_thread(
                    self.prices.fetch_bars,
                    partial.symbol,
                    self.timeframe,
                    partial.timestamp_ms - self._length,
                    partial.timestamp_ms,
                )
                if found and found[-1].timestamp_ms == partial.timestamp_ms:
                    return found[-1]
            if attempt < attempts - 1:
                await asyncio.sleep(2)
        logger.debug("Only a part of the bar is known for %s", partial.symbol)
        return partial

    def on_bars(self, bars: Sequence[Bar]) -> None:
        """Pass bars that closed together to the strategy."""
        bars = [b for b in bars if b.timestamp_ms > self._last_bar.get(b.symbol, 0)]
        ready = []
        for bar in bars:
            self._last_bar[bar.symbol] = bar.timestamp_ms
            if self.strategy.warm_up(bar):
                ready.append(bar)
        self._tell("on_bars", bars)
        for bar in ready:
            self.strategy.on_bar(bar)
        if bars and self.store:
            self.store.add_equity(bars[0].timestamp_ms, self.engine.equity())
            self._save()

    async def _follow_data(self, source: ExternalAdapter) -> None:
        delay = 1.0
        try:
            while True:
                try:
                    async for event in source.stream():
                        delay = 1.0
                        with _strategy_errors():
                            self.strategy.on_data(event)
                except asyncio.CancelledError:
                    raise
                except _StrategyError as error:
                    raise error.__cause__ or error from None
                except Exception as error:
                    self._problem(f"External adapter {source.name} error: {_text(error)}")
                await asyncio.sleep(min(delay, max(1.0, source.interval)))
                delay = min(2 * delay, 60.0)
        finally:
            with contextlib.suppress(Exception):
                await source.close()

    # Orders at the venue

    def _track(self, client_order_id: str, send: bool = True) -> TrackedOrder:
        order = next(o for o in self.engine.open_orders() if o.client_order_id == client_order_id)
        tracked = self._orders[client_order_id] = TrackedOrder(order)
        # On disk before it is sent. After a crash the next run can ask the venue about it.
        self._save()
        if send:
            self._outbox.put_nowait(client_order_id)
        return tracked

    async def _send_orders(self) -> None:
        while True:
            tracked = self._orders.get(await self._outbox.get())
            if tracked is not None:
                self._background(self._send_in_turn(tracked))

    async def _send_in_turn(self, tracked: TrackedOrder) -> None:
        # One at a time for each symbol, so that a slow answer only holds up its own symbol
        async with self._locks[tracked.order.symbol]:
            still_wanted = self._orders.get(tracked.order.client_order_id) is tracked
            if still_wanted and not tracked.sent:
                await self._send(tracked)

    async def _send(self, tracked: TrackedOrder) -> None:
        assert self.venue is not None
        order = tracked.order
        if _is_guard(order):
            pass
        elif order.type in (OrderType.STOP, OrderType.STOP_LIMIT) and not order.triggered:
            if not self.venue.supports(order):
                self._local_stops.add(order.client_order_id)
                return
        elif order.triggered:
            kind = OrderType.LIMIT if order.type is OrderType.STOP_LIMIT else OrderType.MARKET
            order = replace(order, type=kind, stop_price=0.0)
        elif not self.venue.supports(order):
            message = f"{self.venue.name} has no {order.type.name.lower()} orders"
            self._update(VenueOrder(order.client_order_id, "", OrderStatus.REJECTED, message=message))
            return
        if not _is_guard(order) and not await self._free_position(order):
            return
        order = replace(order, quantity=tracked.order.quantity)
        if order.is_exit or order.reduce_only:
            failures = self._failed_exits[order.symbol]
            if order.is_exit and failures:
                await asyncio.sleep(min(60, 2**failures))
        else:
            await self._wait_for_funds(order)
        if order.client_order_id not in self._orders:
            return  # cancelled in the meantime
        # On disk first, so that after a crash the next run asks about it instead of sending it again
        if self.store is not None:
            self.store.record_intent(order)
        tracked.sent_ms = self.now_ms
        self._save()
        if self._lost:
            return
        try:
            answer = await self.venue.submit(order)
            if self.store is not None:
                self.store.update_intent(order.client_order_id, answer.status.name, answer.venue_order_id)
            self._update(answer)
        except VenueError as error:
            if self.store is not None:
                self.store.update_intent(order.client_order_id, "REJECTED")
            self._update(VenueOrder(order.client_order_id, "", OrderStatus.REJECTED, message=str(error)))
        except Exception as error:
            # It may have arrived anyway. _follow_orders() finds out.
            self._problem(f"No answer to an order for {order.symbol}, checking: {_text(error)}")

    async def _free_position(self, order: Order) -> bool:
        """Cancel what holds on to the coins or shares an order needs. False if the order is done for.

        The stop loss at the venue always has to go first: some venues refuse a purchase while one
        waits. Closing a position also cancels the orders that would have closed it later.
        """
        must_close = order.is_exit or order.reduce_only
        closing_sell = order.side is Side.SELL and not self.risk.allow_short
        in_the_way = self._in_the_way(order) if closing_sell and order.type is OrderType.MARKET else []
        blocking = [
            t
            for t in self._orders.values()
            if t.order.symbol == order.symbol
            and t.order.client_order_id != order.client_order_id
            and (_is_guard(t.order) or (must_close and t.order.side == order.side) or t in in_the_way)
        ]
        if not await self._withdraw(blocking, give_up=not must_close):
            message = "the stop loss at the venue could not be cancelled"
            self._update(VenueOrder(order.client_order_id, "", OrderStatus.REJECTED, message=message))
            return False
        if must_close or closing_sell:
            # Some of it may have been sold in the meantime, or already sent to the broker
            open_by_id = {o.client_order_id: o for o in self.engine.open_orders()}
            in_flight = 0.0
            for other in self._orders.values():
                if (
                    other.sent
                    and other.order.client_order_id != order.client_order_id
                    and other.order.symbol == order.symbol
                    and other.order.side == order.side
                    and not _is_guard(other.order)
                ):
                    live_o = open_by_id.get(other.order.client_order_id)
                    in_flight += (
                        live_o.remaining
                        if live_o is not None
                        else max(0.0, other.order.quantity - other.order.filled_quantity)
                    )
            held = max(0.0, -self.engine.position(order.symbol).quantity * order.side.sign)
            left = max(0.0, held - in_flight)
            if left <= 1e-12:
                message = (
                    "another order already covers this position"
                    if held > 1e-12
                    else "the position is already closed"
                )
                self._update(VenueOrder(order.client_order_id, "", OrderStatus.CANCELLED, message=message))
                return False
            tracked = self._orders.get(order.client_order_id)
            if tracked is not None and order.quantity > left:
                tracked.order = replace(tracked.order, quantity=left)
        return True

    def _in_the_way(self, order: Order) -> list[TrackedOrder]:
        """Resting sell orders at the venue that a market sale can't go through without.

        A stop is only given up when the whole position is sold, never by a partial sale.
        """
        still_open = {o.client_order_id: o for o in self.engine.open_orders()}
        selling = {
            t.order.client_order_id: still_open.get(t.order.client_order_id, t.order).remaining
            for t in self._orders.values()
            if t.sent
            and t.order.symbol == order.symbol
            and t.order.side is order.side
            and t.order.client_order_id != order.client_order_id
            and not _is_guard(t.order)
        }
        held = max(0.0, self.engine.position(order.symbol).quantity)
        sells_all = order.quantity >= held * (1 - 1e-9)
        missing = min(order.quantity, held) - (held - sum(selling.values()))
        found: list[TrackedOrder] = []
        for client_order_id, remaining in selling.items():
            tracked = self._orders[client_order_id]
            is_limit = tracked.order.type is OrderType.LIMIT
            if missing > 1e-9 * held and (
                is_limit or (sells_all and tracked.order.type is not OrderType.MARKET)
            ):
                found.append(tracked)
                missing -= remaining
        return found if sells_all or missing <= 1e-9 * held else []

    async def _withdraw(self, orders: Sequence[TrackedOrder], give_up: bool) -> bool:
        """Cancel orders, and wait until the venue says what became of them."""
        assert self.venue is not None
        started = asked = time.monotonic()
        first, warned = True, False
        self._withdrawing.update(t.order.client_order_id for t in orders)
        while True:
            left = [t for t in orders if self._orders.get(t.order.client_order_id) is t]
            if not left:
                return True
            now = time.monotonic()
            for tracked in left:
                if not tracked.sent:
                    self.cancel(tracked.order.client_order_id)
                    continue
                if tracked.venue_order_id and (first or now - asked > 2):
                    try:
                        await self.venue.cancel(tracked.order, tracked.venue_order_id)
                    except Exception as error:
                        logger.debug("Could not cancel %s: %s", tracked.order.client_order_id, _text(error))
                known = await self._check_order(tracked)
                if not known and tracked.venue_order_id and now - started > LOST_ORDER_MS / 1000:
                    # It can't hold up a stop loss forever
                    message = "the venue doesn't know the order any more"
                    status = OrderStatus.CANCELLED
                    self._update(VenueOrder(tracked.order.client_order_id, "", status, message=message))
            if first or now - asked > 2:
                asked, first = now, False
            if now - started > 30 and give_up:
                return False
            if now - started > 90 and all(
                t.order.client_order_id in self._unanswered and not t.venue_order_id for t in left
            ):
                return True  # nobody will ever know, and the position has to be closed
            if now - started > 10 and not warned:
                warned = True
                symbol = left[0].order.symbol
                self._problem(
                    f"Closing {symbol} waits until the venue confirms that another order is cancelled"
                )
            if any(self._orders.get(t.order.client_order_id) is t for t in orders):
                await asyncio.sleep(0.25)

    # Stop losses at the venue. They wait there for the time when this program doesn't run.

    async def _guard_positions(self) -> None:
        busy: dict[str, asyncio.Task[None]] = {}
        try:
            while True:
                for symbol in self.symbols:
                    task = busy.get(symbol)
                    if task is not None and task.done():
                        if not task.cancelled() and task.exception():
                            logger.error("The stop loss for %s failed", symbol, exc_info=task.exception())
                        task = None
                    if task is None and not self._locks[symbol].locked():
                        busy[symbol] = asyncio.create_task(self._guard(symbol))
                await asyncio.sleep(0.5)
        finally:
            for task in busy.values():
                task.cancel()

    async def _guard(self, symbol: str) -> None:
        """Make the stop loss at the venue match the position."""
        async with self._locks[symbol]:
            wanted = self._wanted_guard(symbol)
            guard = self._find_guard(symbol)
            if guard is not None:
                if wanted is not None and not self._outdated(guard, wanted):
                    return
                if not await self._withdraw([guard], give_up=True):
                    return
                wanted = self._wanted_guard(symbol)  # it may have filled
            if wanted is None or time.monotonic() < self._guard_after.get(symbol, 0.0):
                return
            if self.engine.submit(wanted).status is OrderStatus.SUBMITTED:
                guard = self._track(wanted.client_order_id, send=False)
                await self._send(guard)
                if guard.venue_order_id:
                    self._guard_failures[symbol] = 0

    def _find_guard(self, symbol: str) -> TrackedOrder | None:
        return next(
            (t for t in self._orders.values() if t.order.symbol == symbol and _is_guard(t.order)), None
        )

    def _wanted_guard(self, symbol: str) -> Order | None:
        assert self.venue is not None
        position = self.engine.position(symbol)
        stop, price = position.stop_price, self.engine.last_price(symbol)
        if not self._guarding or not position.is_open or not stop:
            return None
        side = Side.SELL if position.quantity > 0 else Side.BUY
        if price and (price - stop) * position.quantity <= 0:
            return None  # reached, so the engine is closing it
        kind = self.venue.stop_order_type(symbol, side)
        if kind is None:
            return None
        quantity = abs(position.quantity)
        for tracked in self._orders.values():
            order = tracked.order
            if order.symbol != symbol or _is_guard(order) or order.client_order_id in self._local_stops:
                continue
            if order.type is OrderType.MARKET or order.triggered or not tracked.sent:
                return None  # the position is about to change
            if order.side is side:
                quantity -= order.remaining  # the venue has set this part aside already
        if quantity < 0.01 * abs(position.quantity):
            return None
        limit = stop * (1 - STOP_LIMIT_ROOM * -side.sign) if kind is OrderType.STOP_LIMIT else 0.0
        return Order(
            client_order_id=GUARD + uuid.uuid4().hex[: 32 - len(GUARD)],
            symbol=symbol,
            side=side,
            quantity=quantity,
            type=kind,
            limit_price=limit,
            stop_price=stop,
            reduce_only=True,
            created_ms=self.now_ms,
        )

    def _outdated(self, guard: TrackedOrder, wanted: Order) -> bool:
        if abs(guard.order.remaining - wanted.quantity) > 0.001 * wanted.quantity:
            return guard.order.filled_quantity == 0
        moved = abs(wanted.stop_price / guard.order.stop_price - 1)
        if self.engine.position(wanted.symbol).exits.trailing_stop:
            return moved > TRAIL_STEP and self.now_ms - guard.sent_ms > 1000 * TRAIL_SECONDS
        return moved > 1e-9

    async def _leave_guarded(self) -> None:
        """Before the program ends, check that the stop losses are at the venue."""
        for symbol in self.symbols:
            if not self.engine.position(symbol).stop_price:
                continue
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._guard(symbol), 15)
            guard = self._find_guard(symbol)
            position = self.engine.position(symbol)
            if not position.is_open:
                continue
            assert self.venue is not None
            if guard is None or not guard.venue_order_id:
                self._problem(f"Nobody watches the stop loss for {symbol} until this session runs again")
            elif not self.venue.keeps_stop(symbol, abs(position.quantity)):
                self._problem(
                    f"The stop loss for {symbol} only waits at the venue until the market closes today"
                )

    async def _wait_for_funds(self, order: Order) -> None:
        """Let earlier sales go first. The venue only knows about their money once they fill."""

        def pending_sales() -> bool:
            for tracked in self._orders.values():
                other = tracked.order
                held = self.engine.position(other.symbol).quantity
                closes = held * other.side.sign < 0
                earlier = other.created_ms <= order.created_ms
                if other.symbol != order.symbol and other.type is OrderType.MARKET and closes and earlier:
                    return True
            return False

        for _ in range(300):
            if not pending_sales():
                return
            await asyncio.sleep(0.1)

    def _trigger_local_stops(self, tick: Tick) -> None:
        for client_order_id in list(self._local_stops):
            tracked = self._orders[client_order_id]
            order = tracked.order
            if order.symbol != tick.symbol:
                continue
            if tick.price >= order.stop_price if order.side is Side.BUY else tick.price <= order.stop_price:
                self._local_stops.discard(client_order_id)
                tracked.order = replace(order, triggered=True)
                self._outbox.put_nowait(client_order_id)

    async def _follow_orders(self) -> None:
        """Ask the venue about open orders: every second at first, then less often."""
        checked: dict[str, float] = {}
        while True:
            for client_order_id, tracked in list(self._orders.items()):
                self._end_with_the_day(tracked)
                age = self.now_ms - tracked.sent_ms
                wait = 1.0 if age < 60_000 else 5.0
                if not tracked.sent or time.monotonic() - checked.get(client_order_id, 0.0) < wait:
                    continue
                checked[client_order_id] = time.monotonic()
                await self._check_order(tracked)
            checked = {k: v for k, v in checked.items() if k in self._orders}
            await asyncio.sleep(0.25)

    def _end_with_the_day(self, tracked: TrackedOrder) -> None:
        """Cancel a day order at 00:00 UTC, like a backtest does, if the venue doesn't have them."""
        assert self.venue is not None
        order = tracked.order
        if (
            order.time_in_force is TimeInForce.DAY
            and self.now_ms // DAY_MS > order.created_ms // DAY_MS
            and order.client_order_id not in self._expired
            and not self.venue.expires_day_orders(order.symbol)
        ):
            self._expired.add(order.client_order_id)
            self.cancel(order.client_order_id)

    async def _hear_changes(self) -> None:
        """Check an order as soon as the venue says that something happened to it."""
        assert self.venue is not None
        async for changed in changes(self.venue, self.symbols):
            matched = False
            for tracked in list(self._orders.values()):
                if tracked.sent and changed in (tracked.order.client_order_id, tracked.venue_order_id):
                    self._background(self._check_order(tracked))
                    matched = True
            if not matched and changed in self._recent_filled:
                recent_tracked = self._recent_filled[changed].tracked
                self._background(self._check_order(recent_tracked))

    async def _check_order(self, tracked: TrackedOrder) -> bool:
        """Book what the venue says about an order. False if it says that there is no such order."""
        assert self.venue is not None
        order = tracked.order
        try:
            found = await self.venue.find_order(order, tracked.venue_order_id)
        except Exception as error:
            logger.debug("Could not check %s: %s", order.client_order_id, _text(error))
            since = self._unanswered.setdefault(order.client_order_id, time.monotonic())
            if time.monotonic() - since > 60:
                self._unanswered[order.client_order_id] = float("inf")  # say it once
                self._problem(
                    f"{self.venue.name} doesn't say what became of an order for {order.symbol}. Check it "
                    f"there: {_text(error)}"
                )
            return True
        self._unanswered.pop(order.client_order_id, None)
        if found is not None:
            self._update(found)
            return True
        if not tracked.venue_order_id and self.now_ms - tracked.sent_ms > LOST_ORDER_MS:
            message = "the order never reached the venue"
            self._update(VenueOrder(order.client_order_id, "", OrderStatus.REJECTED, message=message))
        return False

    async def _cancel(self, tracked: TrackedOrder) -> None:
        assert self.venue is not None
        for _ in range(100):  # the order may still be on its way
            if tracked.venue_order_id or tracked.order.client_order_id not in self._orders:
                break
            await asyncio.sleep(0.1)
        if tracked.order.client_order_id not in self._orders:
            return
        try:
            await self.venue.cancel(tracked.order, tracked.venue_order_id)
            await self._check_order(tracked)
        except Exception as error:
            self._problem(f"Could not cancel an order for {tracked.order.symbol}: {_text(error)}")

    def _update(self, answer: VenueOrder) -> None:
        tracked = self._orders.get(answer.client_order_id)
        if tracked is None:
            if answer.message.startswith("trade bust") and answer.client_order_id in self._recent_filled:
                ledger = self._recent_filled[answer.client_order_id]
                busted = ledger.filled - answer.filled_quantity
                if busted > 1e-12:
                    sym = ledger.tracked.order.symbol
                    side_sign = ledger.tracked.order.side.sign
                    pos = self.engine.position(sym)
                    signed_delta = -busted * side_sign
                    new_qty = pos.quantity + signed_delta
                    if abs(new_qty) < 1e-12:
                        new_qty = 0.0
                    px = (
                        answer.average_price
                        or ledger.avg_price
                        or pos.average_price
                        or self.engine.last_price(sym)
                    )
                    busted_closed = min(busted, ledger.closed_qty)
                    pnl_rev = 0.0
                    entry_avg = 0.0
                    if busted_closed > 1e-12:
                        entry_avg = ledger.closed_cost / ledger.closed_qty
                        if busted >= ledger.filled - 1e-12 and busted_closed >= ledger.closed_qty - 1e-12:
                            pnl_rev = ledger.realized_pnl
                        else:
                            pnl_rev = (px - entry_avg) * busted_closed * (-side_sign)
                        ledger.realized_pnl -= pnl_rev
                        ledger.closed_qty -= busted_closed
                        ledger.closed_cost = max(0.0, ledger.closed_cost - busted_closed * entry_avg)
                    comm_diff = answer.commission - ledger.commission
                    ledger.commission = answer.commission
                    ledger.filled = answer.filled_quantity
                    if new_qty == 0.0:
                        new_avg = 0.0
                    elif busted_closed > 1e-12 and pos.quantity * signed_delta >= -1e-12:
                        kept = abs(pos.quantity)
                        new_avg = (kept * pos.average_price + busted_closed * entry_avg) / (
                            kept + busted_closed
                        )
                    else:
                        new_avg = pos.average_price
                    port = self.engine.portfolio()
                    new_port = replace(
                        port,
                        cash=port.cash - signed_delta * px - comm_diff,
                        realized_pnl=port.realized_pnl - pnl_rev,
                        commission=port.commission + comm_diff,
                    )
                    new_pos = replace(
                        pos,
                        quantity=new_qty,
                        average_price=new_avg,
                        realized_pnl=pos.realized_pnl - pnl_rev,
                    )
                    self.engine.restore(new_port, [new_pos], [])
                    self._problem(f"Trade bust on {sym}: reversed {busted:g} units ({answer.message})")
                    self._save()
            return
        order = tracked.order
        if answer.venue_order_id and answer.venue_order_id != tracked.venue_order_id:
            tracked.venue_order_id = answer.venue_order_id
            self._save()
        if self.store is not None:
            self.store.update_intent(answer.client_order_id, answer.status.name, answer.venue_order_id)
        pos_before = self.engine.position(order.symbol)
        report = self.engine.venue_update(
            answer.client_order_id,
            answer.status,
            answer.filled_quantity,
            answer.average_price,
            answer.commission,
            self.now_ms,
            answer.message,
        )
        if answer.fee_quantity > tracked.fee_quantity:
            self.engine.remove_from_position(order.symbol, answer.fee_quantity - tracked.fee_quantity)
            tracked.fee_quantity = answer.fee_quantity
        if report is None:
            return
        if report.last_quantity > 1e-12 or report.last_quantity < -1e-12:
            ledger = self._order_fills.setdefault(order.client_order_id, _FillLedger(tracked))
            ledger.tracked = tracked
            ledger.filled = report.filled_quantity
            if report.average_price > 0:
                ledger.avg_price = report.average_price
            ledger.commission = answer.commission
            ledger.realized_pnl += report.realized_pnl
            if report.last_quantity > 1e-12 and pos_before.quantity * order.side.sign < 0:
                closed_here = min(report.last_quantity, abs(pos_before.quantity))
                ledger.closed_qty += closed_here
                ledger.closed_cost += closed_here * pos_before.average_price
            elif report.last_quantity < -1e-12:
                busted = -report.last_quantity
                busted_closed = min(busted, ledger.closed_qty)
                if busted_closed > 1e-12:
                    entry_avg = ledger.closed_cost / ledger.closed_qty
                    ledger.closed_qty -= busted_closed
                    ledger.closed_cost = max(0.0, ledger.closed_cost - busted_closed * entry_avg)
        if answer.status.is_final:
            done_ledger = self._order_fills.pop(answer.client_order_id, None)
            if answer.filled_quantity > 1e-12:
                if done_ledger is None:
                    done_ledger = _FillLedger(
                        tracked,
                        filled=answer.filled_quantity,
                        avg_price=answer.average_price,
                        commission=answer.commission,
                    )
                self._recent_filled[answer.client_order_id] = done_ledger
                if len(self._recent_filled) > 500:
                    self._recent_filled.pop(next(iter(self._recent_filled)))
            del self._orders[answer.client_order_id]
            self._local_stops.discard(answer.client_order_id)
            self._drop_dust(order, answer)
            if order.is_exit:
                # Some venues refuse an order by cancelling it
                still_open = self.engine.position(order.symbol).is_open
                failed = still_open and not answer.filled_quantity
                if failed and answer.client_order_id not in self._withdrawing | self._expired:
                    why = f": {answer.message}" if answer.message else ""
                    self._problem(f"The order that closes {order.symbol} was not accepted, trying again{why}")
                self._failed_exits[order.symbol] = self._failed_exits[order.symbol] + 1 if failed else 0
        self._record(report)
        if answer.status.is_final:
            for ids in (self._withdrawing, self._expired):
                ids.discard(answer.client_order_id)
            self._unanswered.pop(answer.client_order_id, None)
        if report.last_quantity > 0 and not self.risk.allow_short:
            self._cancel_sales_of_nothing(order.symbol)
        self._save()

    def _cancel_sales_of_nothing(self, symbol: str) -> None:
        """Once a target is reached, a stop order for the same shares would sell short."""
        if self.engine.position(symbol).quantity > 0:
            return
        for tracked in list(self._orders.values()):
            order = tracked.order
            if order.symbol == symbol and order.side is Side.SELL and not _is_guard(order):
                self.cancel(order.client_order_id)

    def _drop_dust(self, order: Order, answer: VenueOrder) -> None:
        """A venue may sell slightly less than asked for, because of fees or its lot size."""
        left = self.engine.position(order.symbol).quantity
        closing = left * order.side.sign < 0
        if not (closing and answer.status is OrderStatus.FILLED):
            return
        scale = max(1.0, answer.filled_quantity)
        shortfall = max(0.0, order.quantity - answer.filled_quantity)
        tiny_rounding = abs(left) <= 1e-9 * scale
        venue_shortfall = shortfall > 1e-12 and abs(left) <= shortfall + 1e-9 * scale
        if (tiny_rounding or venue_shortfall) and abs(left) < 0.01 * answer.filled_quantity:
            self.engine.remove_from_position(order.symbol, abs(left))

    # State

    def _restore(self, state: SessionState) -> None:
        held = {p.symbol for p in state.positions if p.is_open} | {t.order.symbol for t in state.orders}
        if missing := sorted(held - set(self.symbols)):
            raise VenueError(
                f"The session still has a position or an order in {', '.join(missing)}. Add it to the symbols, "
                "or start over with a new --name"
            )
        self._pending_flatten = set(state.pending_flatten)
        self.engine.restore(state.portfolio, state.positions, [t.order for t in state.orders])
        for tracked in state.orders:
            if self.venue is None:
                continue
            self._orders[tracked.order.client_order_id] = tracked
            if not tracked.sent:
                self._outbox.put_nowait(tracked.order.client_order_id)

    async def _check_account(self, first_run: bool) -> None:
        """Check startup cash and reconcile open positions using reconcile_policy."""
        assert self.venue is not None
        reports_balances = bool(getattr(self.venue, "reports_balances", True))
        account = await self.venue.account(self.symbols) if reports_balances else None
        if first_run:
            if account is not None and self.costs.cash > account.cash * 1.0001:
                raise VenueError(
                    f"The session wants {self.costs.cash:,.2f} {account.currency}, but the account has "
                    f"{account.cash:,.2f} in cash. Set a smaller --cash"
                )
            return
        if self.store is not None:
            for intent in self.store.pending_intents():
                cid = intent["client_order_id"]
                if cid in self._orders:
                    continue
                try:
                    found = await self.venue.find_order(intent["order"], intent["venue_order_id"])
                except Exception as error:
                    logger.warning("Could not query pending intent %s at startup: %s", cid, _text(error))
                    continue
                if found is not None:
                    self.store.update_intent(cid, found.status.name, found.venue_order_id)
                    if not found.status.is_final:
                        self.engine.restore(self.engine.portfolio(), [], [intent["order"]])
                        self._orders[cid] = TrackedOrder(
                            intent["order"], found.venue_order_id, intent["created_ms"]
                        )
                else:
                    self.store.update_intent(cid, "LOST")
        for tracked in list(self._orders.values()):
            if tracked.sent:
                await self._check_order(tracked)
        if self.reconcile_policy != "flatten":
            self._pending_flatten.clear()  # the session goes on with the position
        if not reports_balances:
            if self.reconcile_policy in ("adopt", "flatten"):
                raise VenueError(
                    f"{self.venue.name} does not report broker positions; reconcile_policy="
                    f"{self.reconcile_policy!r} requires a venue that exposes account positions."
                )
            if any(p.is_open for p in self.engine.positions()):
                self._problem(
                    f"{self.venue.name} does not report broker balances or positions; verify open "
                    "positions directly at the venue."
                )
            return
        assert account is not None
        if any(not _is_guard(t.order) for t in self._orders.values()):
            return  # fills that are still unknown explain any difference

        def missing(position: Position) -> bool:
            assert account is not None
            held = account.positions.get(position.symbol, 0.0)
            return abs(held) < 0.99 * abs(position.quantity) or held * position.quantity < 0

        def needs_reconcile(position: Position) -> bool:
            if missing(position):
                return True
            return (
                self.reconcile_policy == "flatten"
                and position.symbol in self._pending_flatten
                and position.is_open
            )

        if any(map(missing, self.engine.positions())):
            await asyncio.sleep(BALANCE_DELAY)
            account = await self.venue.account(self.symbols)
        for position in self.engine.positions():
            if needs_reconcile(position):
                held = account.positions.get(position.symbol, 0.0)
                if self.reconcile_policy == "adopt":
                    self._pending_flatten.discard(position.symbol)
                    self._problem(
                        f"Reconcile(adopt): local {position.symbol} was {position.quantity:.8g}, "
                        f"venue holds {held:.8g}; adopting venue quantity"
                    )
                    self._adopt_position(position, held)
                elif self.reconcile_policy == "flatten":
                    self._problem(
                        f"Reconcile(flatten): local {position.symbol} was {position.quantity:.8g}, "
                        f"venue holds {held:.8g}; flattening residual venue exposure"
                    )
                    remaining = held
                    fill_price = 0.0
                    if abs(held) > 1e-12:
                        flat_order = Order(
                            client_order_id=f"reconcile{uuid.uuid4().hex[:12]}",
                            symbol=position.symbol,
                            side=Side.SELL if held > 0 else Side.BUY,
                            quantity=abs(held),
                            reduce_only=True,
                            created_ms=self.now_ms,
                        )
                        # Align local quantity to broker exposure and mark pending_flatten on disk
                        # before submitting, so a mid-flatten crash cannot leave a phantom position
                        # and a failed flatten retries on the next run.
                        self._pending_flatten.add(position.symbol)
                        self._adopt_position(position, held)
                        self._save()
                        if not await self._free_position(flat_order):
                            self._save()
                            left = self.engine.position(position.symbol).quantity
                            if left:  # it was for more than the account had
                                raise VenueError(
                                    f"The stop loss for {position.symbol} filled before it was cancelled, and the "
                                    f"account now has {left:.8g}. Run the same command again to close that"
                                )
                            continue  # the stop loss closed the position before it was cancelled
                        # The stop loss may have sold a part, and selling more than is left could go short
                        remaining = held = self.engine.position(position.symbol).quantity
                        flat_order = replace(flat_order, quantity=abs(held))
                        if self.store is not None:
                            self.store.record_intent(flat_order)
                        try:
                            reply = await self.venue.submit(flat_order)
                        except Exception as error:
                            if self.store is not None and isinstance(error, VenueError):
                                self.store.update_intent(flat_order.client_order_id, "REJECTED")
                            if not isinstance(error, VenueError):
                                self.engine.restore(self.engine.portfolio(), [], [flat_order])
                                self._orders[flat_order.client_order_id] = TrackedOrder(
                                    flat_order, "", flat_order.created_ms or 1
                                )
                            self._save()
                            self._problem(
                                f"Reconcile(flatten) failed to close {position.symbol} ({error}); "
                                f"venue still holds {held:.8g}"
                            )
                            raise VenueError(
                                f"Reconcile(flatten) failed to close {position.symbol}: {error}"
                            ) from error
                        if self.store is not None:
                            self.store.update_intent(
                                flat_order.client_order_id, reply.status.name, reply.venue_order_id
                            )
                        if not reply.status.is_final:
                            for _ in range(10):
                                await asyncio.sleep(0.1)
                                try:
                                    polled = await self.venue.find_order(flat_order, reply.venue_order_id)
                                except Exception as error:
                                    self._problem(
                                        f"Reconcile(flatten) status check failed for {position.symbol}: "
                                        f"{_text(error)}"
                                    )
                                    break
                                if polled is not None:
                                    reply = polled
                                    if reply.status.is_final:
                                        break
                        if not reply.status.is_final:
                            with contextlib.suppress(Exception):
                                await self.venue.cancel(flat_order, reply.venue_order_id)
                            try:
                                checked = await self.venue.find_order(flat_order, reply.venue_order_id)
                                if checked is not None:
                                    reply = checked
                            except Exception as error:
                                self._problem(
                                    f"Reconcile(flatten) post-cancel check failed for {position.symbol}: "
                                    f"{_text(error)}"
                                )
                        if self.store is not None:
                            self.store.update_intent(
                                flat_order.client_order_id, reply.status.name, reply.venue_order_id
                            )
                        fill_price = reply.average_price
                        if reply.status is OrderStatus.FILLED:
                            remaining = 0.0
                        else:
                            filled = max(0.0, min(abs(held), reply.filled_quantity))
                            remaining = (held - filled) if held > 0 else (held + filled)
                            if abs(remaining) <= 1e-12:
                                remaining = 0.0
                        current_pos = self.engine.position(position.symbol)
                        if abs(remaining) > 1e-12:
                            self._adopt_position(current_pos, remaining, price=fill_price)
                            if not reply.status.is_final:
                                tracked_flat = replace(
                                    flat_order,
                                    status=reply.status,
                                    filled_quantity=reply.filled_quantity,
                                    average_price=reply.average_price,
                                )
                                self.engine.restore(self.engine.portfolio(), [], [tracked_flat])
                                self._orders[flat_order.client_order_id] = TrackedOrder(
                                    tracked_flat, reply.venue_order_id, flat_order.created_ms or 1
                                )
                            self._save()
                            detail = reply.message or reply.status.name.lower()
                            self._problem(
                                f"Reconcile(flatten) could not close {position.symbol} ({detail}); "
                                f"venue still holds {remaining:.8g}"
                            )
                            raise VenueError(
                                f"Reconcile(flatten) did not close {position.symbol} ({detail}); "
                                f"venue still holds {remaining:.8g}"
                            )
                        self._pending_flatten.discard(position.symbol)
                        self._adopt_position(current_pos, 0.0, price=fill_price)
                        self._save()
                    else:
                        self._pending_flatten.discard(position.symbol)
                        self._adopt_position(position, 0.0)
                        self._save()
                else:
                    raise VenueError(
                        f"The session holds {position.quantity:.8g} {position.symbol}, but the account has "
                        f"{held:.8g}. Someone else traded it. Start over with a new --name, or delete this session"
                    )

    def _adopt_position(self, position: Position, held: float, price: float = 0.0) -> None:
        """Align a local position to ``held`` while crediting cash for the closed difference."""
        px = price or position.last_price or self.engine.last_price(position.symbol) or position.average_price
        delta = position.quantity - held
        cash_delta = delta * px
        if abs(held) <= 1e-12:
            closed = position.quantity
            pnl_delta = closed * (px - position.average_price) if position.average_price > 0 else 0.0
            adopted = replace(
                position,
                quantity=0.0,
                average_price=0.0,
                realized_pnl=position.realized_pnl + pnl_delta,
                exits=Exits(),
                best_price=0.0,
            )
        elif held * position.quantity < 0:
            closed = position.quantity
            pnl_delta = closed * (px - position.average_price) if position.average_price > 0 else 0.0
            adopted = replace(
                position,
                quantity=held,
                average_price=px,
                realized_pnl=position.realized_pnl + pnl_delta,
                exits=Exits(),
                best_price=px,
            )
        else:
            pnl_delta = delta * (px - position.average_price) if position.average_price > 0 else 0.0
            adopted = replace(
                position,
                quantity=held,
                realized_pnl=position.realized_pnl + pnl_delta,
            )
        port = self.engine.portfolio()
        self.engine.restore(
            replace(port, cash=port.cash + cash_delta, realized_pnl=port.realized_pnl + pnl_delta),
            [adopted],
            [],
        )

    def _save(self) -> None:
        # A position that was closed and opened again is not the one that `flatten` was meant for
        self._pending_flatten = {s for s in self._pending_flatten if self.engine.position(s).is_open}
        if self.store is None:
            return
        current = {o.client_order_id: o for o in self.engine.open_orders()}
        if self.venue is None:
            orders = [TrackedOrder(order) for order in current.values()]
        else:
            orders = [
                replace(
                    t, order=replace(current[key], triggered=t.order.triggered, quantity=t.order.quantity)
                )
                for key, t in self._orders.items()
                if key in current
            ]
        positions = self.engine.positions()
        venue = self.venue.save_state() if self.venue else None
        state = SessionState(
            self.engine.portfolio(),
            positions,
            orders,
            self.strategy.save_state(),
            venue,
            sorted(self._pending_flatten),
        )
        if not self.store.save(state):
            self._give_up()

    def _give_up(self) -> None:
        if not self._lost:
            self._lost = True
            self._problem("Another process has taken over this session, so this one stops")
            self.stop()

    async def _open(self, store: SessionStore) -> SessionState | None:
        """Claim the session. After a crash it still looks like it runs, until its heartbeat is too old."""
        last_seen = None
        while True:
            try:
                return store.open()
            except SessionInUse as error:
                if self._stopping.is_set() or last_seen not in (None, error.heartbeat):
                    raise
                if last_seen is None:
                    logger.info(
                        "The last run didn't end properly, or still runs. This takes up to 30 seconds"
                    )
                last_seen = error.heartbeat
            await asyncio.sleep(min(1.0, HEARTBEAT_SECONDS))

    async def _stay_alive(self) -> None:
        """Loading past bars can take longer than it takes for a session to count as abandoned."""
        while self.store:
            if not self.store.heartbeat():
                self._give_up()
            await asyncio.sleep(HEARTBEAT_SECONDS)
        await asyncio.Event().wait()

    def _record(self, report: Report) -> None:
        if report.client_order_id.startswith(GUARD):
            ended = report.status in (OrderStatus.REJECTED, OrderStatus.CANCELLED)
            if ended and not report.filled_quantity and report.client_order_id not in self._withdrawing:
                self._guard_refused(report)
            if report.last_quantity == 0:
                return
            report = replace(report, is_exit=True, message="stop loss")
        if self.store and report.last_quantity > 0:
            self.store.add_fill(report)
        if self.venue is None:
            self._save()
        self._tell("on_report", report)
        self.strategy.on_order(report)

    def _guard_refused(self, report: Report) -> None:
        failures = self._guard_failures[report.symbol] = self._guard_failures[report.symbol] + 1
        self._guard_after[report.symbol] = time.monotonic() + min(600, 5 * 2**failures)
        if failures == 1:
            self._problem(
                f"No stop loss at the venue for {report.symbol}, so it only works while this runs: {report.message}"
            )

    async def _housekeeping(self) -> None:
        self._last_tick = time.monotonic()
        while True:
            for _ in range(5):
                await asyncio.sleep(1)
                self._release_symbols()
                if self.store:
                    requested, self._close_on_stop = self.store.stop_requested()
                    if requested:
                        self.stop()
                        return
            self._save()  # also tells others that this session is alive
            if time.monotonic() - self._last_tick > QUIET_SECONDS and not self._quiet:
                self._quiet = True
                self._problem(f"No prices for {QUIET_SECONDS / 60:.0f} minutes. Is the market closed?")

    def _release_symbols(self) -> None:
        """Tell the venue which symbols it is done with, so that the next position can go elsewhere."""
        if self.venue is None:
            return
        busy = {o.symbol for o in self.engine.open_orders()} | {t.order.symbol for t in self._orders.values()}
        busy |= {p.symbol for p in self.engine.positions() if p.is_open}
        for symbol in self.symbols:
            if symbol not in busy:
                self.venue.released(symbol)

    # Helpers

    def _tell(self, method: str, *args: object) -> None:
        for observer in self.observers:
            try:
                getattr(observer, method)(self, *args)
            except Exception:
                logger.exception("%s failed", type(observer).__name__)

    def _problem(self, message: str) -> None:
        self._tell("on_problem", message)

    def _background(self, work) -> None:  # type: ignore[no-untyped-def]
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)


@contextlib.contextmanager
def _strategy_errors() -> Iterator[None]:
    try:
        yield
    except Exception as error:
        raise _StrategyError from error


def _is_guard(order: Order) -> bool:
    return order.client_order_id.startswith(GUARD)


def _text(error: Exception) -> str:
    return str(error) or type(error).__name__
