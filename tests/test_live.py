"""Live sessions against a scripted exchange."""

import asyncio
import dataclasses
import time
from collections.abc import AsyncIterator, Callable, Sequence

import pytest

from gammatrade import Bar, CostConfig, DataEvent, ExternalAdapter, RiskConfig, Strategy, Tick
from gammatrade.core.models import Order, OrderStatus, OrderType, Report, Side, TimeInForce
from gammatrade.indicators import SMA
from gammatrade.live import LiveSession, Observer, SessionStore
from gammatrade.live.state import SessionInUse, list_sessions, request_stop, session_fills
from gammatrade.venues.base import Account, Venue, VenueError, VenueOrder
from gammatrade.venues.combined import CombinedVenue
from gammatrade.venues.routing import DepthAwareRouter

SYMBOL = "BTC/USD"
FREE = CostConfig(cash=10_000, slippage_bps=0, commission_bps=0)


class FakeVenue(Venue):
    """Fills market orders at the last price. Tests change what goes wrong."""

    name = "fake"
    trades = True

    def __init__(self) -> None:
        self.price = 100.0
        self.ticks: asyncio.Queue[Tick | Exception] = asyncio.Queue()
        self.orders: dict[str, VenueOrder] = {}
        self.submitted: list[Order] = []
        self.fill_share = 1.0
        self.fee_rate = 0.0
        self.lose_answers = 0  # orders that arrive, though the answer doesn't
        self.lose_orders = 0  # orders that never arrive
        self.refuse = ""
        self.cash = 10_000.0
        self.held = 0.0
        self.history: list[Bar] = []
        self.connections = 0
        self.stops: OrderType | None = None  # what can wait as a stop loss
        self.fill_on_cancel = False  # the order fills just before it would be cancelled
        self.cancel_errors = 0
        self.changed: asyncio.Queue[str | Exception] = asyncio.Queue()

    def trade(self, price: float, volume: float = 1.0, at: int = 0) -> None:
        self.price = price
        self.ticks.put_nowait(Tick(SYMBOL, price, at or int(time.time() * 1000), volume=volume))

    def fetch_bars(self, symbol: str, timeframe: str, start_ms: int, end_ms: int) -> Sequence[Bar]:
        return [b for b in self.history if start_ms < b.timestamp_ms <= end_ms]

    async def stream(self, symbols: Sequence[str]) -> AsyncIterator[Tick]:
        self.connections += 1
        while True:
            item = await self.ticks.get()
            if isinstance(item, Exception):
                raise item
            yield item

    def stop_order_type(self, symbol: str, side: Side) -> OrderType | None:
        return self.stops

    async def account(self, symbols: Sequence[str]) -> Account:
        return Account(self.cash + self.held * self.price, self.cash, "USD", {SYMBOL: self.held})

    async def submit(self, order: Order) -> VenueOrder:
        if self.lose_orders:
            self.lose_orders -= 1
            raise TimeoutError("no answer")
        self.submitted.append(order)
        if order.side is Side.SELL and order.quantity > self.free + 1e-9:
            return VenueOrder(order.client_order_id, "", OrderStatus.REJECTED, message="not enough coins")
        if self.refuse:
            return VenueOrder(order.client_order_id, "", OrderStatus.REJECTED, message=self.refuse)
        filled = order.quantity * self.fill_share if order.type is OrderType.MARKET else 0.0
        self.set(order, filled)
        if self.lose_answers:
            self.lose_answers -= 1
            raise TimeoutError("no answer")
        return self.orders[order.client_order_id]

    def set(self, order: Order, filled: float) -> None:
        done = filled >= order.quantity
        status = OrderStatus.FILLED if done else OrderStatus.PARTIAL_FILL if filled else OrderStatus.SUBMITTED
        fee = filled * self.fee_rate if order.side is Side.BUY else 0.0
        before = self.orders.get(order.client_order_id)
        self.held += order.side.sign * (filled - (before.filled_quantity if before else 0.0))
        self.orders[order.client_order_id] = VenueOrder(
            order.client_order_id, f"v{len(self.orders)}", status, filled, self.price, fee_quantity=fee
        )

    async def order_changes(self, symbols: Sequence[str]) -> AsyncIterator[str]:
        while True:
            item = await self.changed.get()
            if isinstance(item, Exception):
                raise item
            yield item

    @property
    def waiting(self) -> list[Order]:
        return [o for o in self.submitted if o.client_order_id in self.orders and self._is_open(o)]

    def forget(self, order: Order) -> None:
        del self.orders[order.client_order_id]

    def expires_day_orders(self, symbol: str) -> bool:
        return False

    def keeps_stop(self, symbol: str, quantity: float) -> bool:
        return quantity >= 1

    def _is_open(self, order: Order) -> bool:
        return not self.orders[order.client_order_id].status.is_final

    @property
    def free(self) -> float:
        """Coins that no resting order holds on to."""
        return self.held - sum(
            o.quantity - self.orders[o.client_order_id].filled_quantity
            for o in self.waiting
            if o.side is Side.SELL
        )

    async def cancel(self, order: Order, venue_order_id: str) -> None:
        if self.cancel_errors:
            self.cancel_errors -= 1
            raise TimeoutError("no answer")
        if order.client_order_id not in self.orders:
            return
        old = self.orders[order.client_order_id]
        if old.status.is_final:
            return
        if self.fill_on_cancel:
            self.set(order, order.quantity)
            return
        self.orders[order.client_order_id] = VenueOrder(
            order.client_order_id,
            venue_order_id,
            OrderStatus.CANCELLED,
            old.filled_quantity,
            old.average_price,
        )

    async def find_order(self, order: Order, venue_order_id: str) -> VenueOrder | None:
        return self.orders.get(order.client_order_id)


class Manual(Strategy):
    """Does nothing by itself, so that tests can give the orders."""

    def on_start(self) -> None:
        self.seen: list[Bar] = []
        self.reports: list[Report] = []

    def on_bar(self, bar: Bar) -> None:
        self.seen.append(bar)

    def on_order(self, report: Report) -> None:
        self.reports.append(report)


class Problems(Observer):
    def __init__(self) -> None:
        self.messages: list[str] = []

    def on_problem(self, session: LiveSession, message: str) -> None:
        self.messages.append(message)


async def until(condition: Callable[[], object], seconds: float = 5.0) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        await asyncio.sleep(0.01)


class Running:
    """A session running in the background of a test."""

    def __init__(self, venue: FakeVenue, live: bool = True, name: str = "", strategy=None, **options) -> None:
        self.strategy = strategy or Manual()
        self.problems = Problems()
        store = SessionStore(name) if name else None
        options.setdefault("costs", FREE)
        self.session = LiveSession(
            self.strategy,
            [SYMBOL],
            venue,
            venue if live else None,
            store=store,
            observers=[self.problems],
            **options,
        )
        self.venue = venue

    async def __aenter__(self) -> "Running":
        self.task = asyncio.create_task(self.session.run())
        self.venue.trade(self.venue.price)
        await until(lambda: self.task.done() or self.session.engine.last_price(SYMBOL) > 0)
        if self.task.done():
            await self.task
        return self

    async def __aexit__(self, *error: object) -> None:
        self.session.stop()
        await asyncio.wait_for(self.task, 15)

    async def crash(self) -> None:
        """End without any of the cleaning up."""
        self.session._save = lambda: None  # type: ignore[method-assign]
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)

    @property
    def held(self) -> float:
        return self.session.engine.position(SYMBOL).quantity


async def test_paper_orders_fill_at_live_prices():
    async with Running(FakeVenue(), live=False) as run:
        run.strategy.buy(SYMBOL, 2)
        run.venue.trade(101)
        await until(lambda: run.held == 2)
        run.venue.trade(110)
        await until(lambda: run.session.engine.last_price(SYMBOL) == 110)
        run.strategy.close(SYMBOL)
        run.venue.trade(110)
        await until(lambda: run.held == 0)
        assert run.session.engine.portfolio().realized_pnl > 0
        assert not run.venue.submitted


async def test_a_venue_without_order_books_does_not_end_the_session():
    async with Running(FakeVenue(), stream_books=True) as run:
        await until(lambda: run.problems.messages)
        assert "No order books" in run.problems.messages[0]
        run.strategy.buy(SYMBOL, 2)
        await until(lambda: run.held == 2)
        assert not run.task.done()


async def test_the_depth_aware_router_works_without_order_books():
    venue = CombinedVenue({"one": FakeVenue()}, router=DepthAwareRouter())
    session = LiveSession(Manual(), [SYMBOL], venue, venue, costs=FREE)
    task = asyncio.create_task(session.run())
    await asyncio.sleep(0.3)
    assert not task.done()
    session.stop()
    await asyncio.wait_for(task, 15)


async def test_live_orders_go_to_the_venue_and_fills_come_back():
    async with Running(FakeVenue()) as run:
        report = run.strategy.buy(SYMBOL, 2)
        assert report.status is OrderStatus.SUBMITTED
        await until(lambda: run.held == 2)
        assert run.venue.submitted[0].client_order_id == report.client_order_id
        assert run.session.engine.portfolio().cash == pytest.approx(9_800)


async def test_partial_fills_are_followed_to_the_end():
    venue = FakeVenue()
    venue.fill_share = 0.25
    async with Running(venue) as run:
        run.strategy.buy(SYMBOL, 4)
        await until(lambda: run.held == 1)
        venue.set(venue.submitted[0], 3)
        await until(lambda: run.held == 3)
        venue.set(venue.submitted[0], 4)
        await until(lambda: run.held == 4 and not run.session.engine.open_orders())


async def test_an_order_whose_answer_got_lost_is_found_and_not_sent_twice():
    venue = FakeVenue()
    venue.lose_answers = 1
    async with Running(venue) as run:
        run.strategy.buy(SYMBOL, 2)
        await until(lambda: run.held == 2)
        assert len(venue.submitted) == 1
        assert "No answer" in run.problems.messages[0]


async def test_an_order_that_never_arrived_is_given_up(monkeypatch):
    monkeypatch.setattr("gammatrade.live.session.LOST_ORDER_MS", 100)
    venue = FakeVenue()
    venue.lose_orders = 1
    async with Running(venue) as run:
        run.strategy.buy(SYMBOL, 2)
        await until(lambda: run.strategy.reports[-1].status is OrderStatus.REJECTED)
        assert run.held == 0
        assert run.session.engine.portfolio().cash == pytest.approx(10_000)


async def test_stop_loss_closes_the_position_at_the_venue():
    async with Running(FakeVenue()) as run:
        run.strategy.buy(SYMBOL, 2, stop_loss=95)
        await until(lambda: run.held == 2)
        run.venue.trade(94)
        await until(lambda: run.held == 0)
        assert run.venue.submitted[-1].side is Side.SELL
        assert run.venue.held == 0


async def test_a_refused_stop_loss_is_tried_again():
    venue = FakeVenue()
    async with Running(venue) as run:
        run.strategy.buy(SYMBOL, 2, stop_loss=95)
        await until(lambda: run.held == 2)
        venue.refuse = "maintenance"
        venue.trade(94)
        await until(lambda: run.strategy.reports[-1].status is OrderStatus.REJECTED)
        venue.refuse = ""
        venue.trade(93)
        await until(lambda: run.held == 0, 8)


async def test_stop_loss_first_cancels_a_limit_order_that_holds_the_coins():
    async with Running(FakeVenue()) as run:
        run.strategy.buy(SYMBOL, 2, stop_loss=95)
        await until(lambda: run.held == 2)
        target = run.strategy.sell(SYMBOL, 2, limit=120)
        await until(lambda: len(run.venue.submitted) == 2)
        run.venue.trade(94)
        await until(lambda: run.held == 0)
        assert run.venue.orders[target.client_order_id].status is OrderStatus.CANCELLED


async def test_stop_orders_the_venue_lacks_are_watched_locally():
    async with Running(FakeVenue()) as run:
        run.strategy.buy(SYMBOL, 2, stop=105)
        run.venue.trade(104)
        await until(lambda: run.session.engine.last_price(SYMBOL) == 104)
        assert not run.venue.submitted
        run.venue.trade(106)
        await until(lambda: run.held == 2)
        assert run.venue.submitted[0].type is OrderType.MARKET


async def test_a_purchase_waits_for_the_sale_that_pays_for_it():
    venue = FakeVenue()
    venue.fill_share = 1.0
    other = "ETH/USD"
    run = Running(venue)
    run.session.symbols.append(other)
    async with run:
        run.strategy.buy(SYMBOL, 90)
        await until(lambda: run.held == 90)
        venue.ticks.put_nowait(Tick(other, 100.0, int(time.time() * 1000)))
        await until(lambda: run.session.engine.last_price(other) > 0)
        venue.fill_share = 0.5
        run.strategy.close(SYMBOL)
        purchase = run.strategy.buy(other, 90)
        assert purchase.status is OrderStatus.SUBMITTED
        await asyncio.sleep(0.5)
        assert len(venue.submitted) == 2
        venue.fill_share = 1.0
        venue.set(venue.submitted[1], 90)
        await until(lambda: run.session.engine.position(other).quantity == 90)


async def test_closing_twice_sends_one_order():
    venue = FakeVenue()
    venue.fill_share = 1.0
    async with Running(venue) as run:
        run.strategy.buy(SYMBOL, 2)
        await until(lambda: run.held == 2)
        venue.fill_share = 0.5
        assert run.strategy.close(SYMBOL) is not None
        assert run.strategy.close(SYMBOL) is None
        await until(lambda: len(venue.submitted) == 2)


async def test_cancelling():
    async with Running(FakeVenue()) as run:
        resting = run.strategy.buy(SYMBOL, 1, limit=50)
        waiting = run.strategy.buy(SYMBOL, 1, stop=500)
        await until(lambda: resting.client_order_id in run.venue.orders)
        run.strategy.cancel(resting)
        run.strategy.cancel(waiting)
        await until(lambda: not run.session.engine.open_orders())


async def test_coins_kept_as_a_fee_leave_the_position():
    venue = FakeVenue()
    venue.fee_rate = 0.0025
    async with Running(venue) as run:
        run.strategy.buy(SYMBOL, 2)
        await until(lambda: 0 < run.held < 2)
        assert run.held == pytest.approx(2 * 0.9975)


async def test_a_restart_continues_with_the_same_position():
    venue = FakeVenue()
    async with Running(venue, name="a") as run:
        run.strategy.buy(SYMBOL, 2, stop_loss=95)
        await until(lambda: run.held == 2)
    async with Running(venue, name="a") as run:
        assert run.held == 2
        assert run.session.engine.portfolio().cash == pytest.approx(9_800)
        venue.trade(94)
        await until(lambda: run.held == 0)
    assert [f["side"] for f in session_fills("a")] == ["SELL", "BUY"]


async def test_a_paper_restart_keeps_position_and_orders():
    venue = FakeVenue()
    async with Running(venue, live=False, name="p") as run:
        run.strategy.buy(SYMBOL, 2)
        venue.trade(100)
        await until(lambda: run.held == 2)
        run.strategy.sell(SYMBOL, 2, limit=120)
    async with Running(venue, live=False, name="p") as run:
        assert run.held == 2
        venue.trade(121)
        await until(lambda: run.held == 0)


async def test_fills_that_happened_during_a_crash_are_booked_once(monkeypatch):
    monkeypatch.setattr("gammatrade.live.state.STALE_SECONDS", 0)
    venue = FakeVenue()
    venue.fill_share = 0.5
    run = Running(venue, name="c")
    await run.__aenter__()
    run.strategy.buy(SYMBOL, 4)
    await until(lambda: run.held == 2)
    await run.crash()
    venue.set(venue.submitted[0], 4)
    async with Running(venue, name="c") as again:
        await until(lambda: again.held == 4)
        assert again.session.engine.portfolio().cash == pytest.approx(9_600)
        assert len(venue.submitted) == 1


async def test_a_crashed_session_starts_again_without_help(monkeypatch):
    monkeypatch.setattr("gammatrade.live.state.STALE_SECONDS", 1.0)
    monkeypatch.setattr("gammatrade.live.session.HEARTBEAT_SECONDS", 0.1)
    venue = FakeVenue()
    run = Running(venue, name="again")
    await run.__aenter__()
    run.strategy.buy(SYMBOL, 2)
    await until(lambda: run.held == 2)
    await run.crash()
    async with Running(venue, name="again") as again:
        assert again.held == 2


async def test_two_runs_of_one_session_are_refused(monkeypatch):
    monkeypatch.setattr("gammatrade.live.session.HEARTBEAT_SECONDS", 0.1)
    async with Running(FakeVenue(), name="x"):
        with pytest.raises(SessionInUse):
            await Running(FakeVenue(), name="x").session.run()


async def test_waits_for_an_account_that_is_a_moment_behind(monkeypatch):
    monkeypatch.setattr("gammatrade.live.session.BALANCE_DELAY", 0.2)
    venue = FakeVenue()
    async with Running(venue, name="late") as run:
        run.strategy.buy(SYMBOL, 2)
        await until(lambda: run.held == 2)
    venue.held = 0
    asyncio.get_running_loop().call_later(0.1, setattr, venue, "held", 2)
    async with Running(venue, name="late") as again:
        await until(lambda: again.held == 2)


async def test_refuses_to_start_if_the_account_lacks_the_position(monkeypatch):
    monkeypatch.setattr("gammatrade.live.session.BALANCE_DELAY", 0)
    venue = FakeVenue()
    async with Running(venue, name="m") as run:
        run.strategy.buy(SYMBOL, 2)
        await until(lambda: run.held == 2)
    venue.held = 0.5
    with pytest.raises(VenueError, match="Someone else traded it"):
        await Running(venue, name="m").session.run()


async def test_refuses_more_cash_than_the_account_has():
    venue = FakeVenue()
    venue.cash = 500
    with pytest.raises(VenueError, match="smaller --cash"):
        await Running(venue).session.run()


async def test_reconnects_when_the_prices_stop():
    async with Running(FakeVenue()) as run:
        run.venue.ticks.put_nowait(ConnectionResetError("gone"))
        run.venue.trade(105)
        await until(lambda: run.session.engine.last_price(SYMBOL) == 105)
        assert run.venue.connections == 2
        assert "Lost the price stream" in run.problems.messages[0]


async def test_past_bars_warm_up_the_indicators():
    venue = FakeVenue()
    minute = int(time.time()) // 60 * 60_000
    venue.history = [Bar(SYMBOL, minute - 60_000 * i, 100, 101, 99, 100 + i, 5) for i in range(30)][::-1]
    async with Running(venue, timeframe="1m", warm_up=20) as run:
        assert len(run.strategy.bars[SYMBOL]) == 20
        assert not run.strategy.seen


async def test_bars_are_built_from_ticks(monkeypatch):
    monkeypatch.setattr("gammatrade.live.session.BAR_GRACE_MS", 0)
    async with Running(FakeVenue(), timeframe="1m") as run:
        run.session._partial_until = 0
        run.session._building.clear()
        minute = int(time.time()) // 60 * 60_000
        for price in (10, 14, 8, 12):
            run.venue.trade(price, volume=2, at=minute - 30_000)
        await until(lambda: run.strategy.seen)
        assert run.strategy.seen == [Bar(SYMBOL, minute, 10, 14, 8, 12, 8)]
        run.venue.trade(99, at=minute - 20_000)  # late, for a bar that is done
        await asyncio.sleep(0.1)
        assert len(run.strategy.seen) == 1


async def test_a_bar_ends_with_the_first_trade_after_it():
    async with Running(FakeVenue(), timeframe="1m") as run:
        run.session._partial_until = 0
        run.session._building.clear()
        minute = int(time.time()) // 60 * 60_000
        # In the future, so that the time alone can't end the bar
        run.venue.trade(10, at=minute + 90_000)
        run.venue.trade(12, at=minute + 119_999)
        await asyncio.sleep(0.1)
        assert not run.strategy.seen
        run.venue.trade(99, at=minute + 120_000)
        await until(lambda: run.strategy.seen, 1)
        assert [(b.timestamp_ms, b.open, b.close) for b in run.strategy.seen] == [(minute + 120_000, 10, 12)]


async def test_a_bar_waits_for_all_symbols():
    venue = FakeVenue()
    session = LiveSession(Manual(), [SYMBOL, "ETH/USD"], venue, timeframe="1m", warm_up=0)
    session.strategy.start(session)
    end = (int(time.time()) // 60 + 5) * 60_000
    for symbol in session.symbols:
        session._on_tick(Tick(symbol, 10, end - 1))
    session._on_tick(Tick(SYMBOL, 11, end + 1))
    assert not session._ended_bars(end - 1)
    session._on_tick(Tick("ETH/USD", 11, end + 1, bid=1, ask=2))  # a quote may overtake a trade
    assert session._ended_bars(end - 1) == [end]
    session._has_trades.add("ETH/USD")
    session._seen["ETH/USD"] = end - 1
    session._on_tick(Tick("ETH/USD", 11, end + 2, bid=1, ask=2))
    assert not session._ended_bars(end - 1)
    session._on_tick(Tick("ETH/USD", 11, end + 2, volume=1))
    assert session._ended_bars(end - 1) == [end]


async def test_daily_loss_limit_stops_new_positions():
    async with Running(FakeVenue(), risk=RiskConfig(max_daily_loss=0.05)) as run:
        run.strategy.buy(SYMBOL, 90)
        await until(lambda: run.held == 90)
        run.venue.trade(90)
        await until(lambda: run.session.engine.halt_reason)
        assert run.strategy.buy(SYMBOL, 1).status is OrderStatus.REJECTED
        assert run.strategy.close(SYMBOL).status is OrderStatus.SUBMITTED
        assert any("No new positions" in m for m in run.problems.messages)


# Stop losses that wait at the venue


def with_stops(kind: OrderType = OrderType.STOP) -> FakeVenue:
    venue = FakeVenue()
    venue.stops = kind
    return venue


async def test_a_stop_loss_waits_at_the_venue():
    venue = with_stops(OrderType.STOP_LIMIT)
    async with Running(venue) as run:
        run.strategy.buy(SYMBOL, 2, stop_loss=90)
        await until(lambda: venue.waiting)
        stop = venue.waiting[0]
        assert (stop.side, stop.quantity, stop.stop_price) == (Side.SELL, 2, 90)
        assert stop.limit_price == pytest.approx(85.5)
        assert not run.strategy.open_orders()  # strategies don't see it
    assert venue.waiting == [stop]  # still there once the session is off


async def test_it_fills_while_the_session_is_off():
    venue = with_stops()
    async with Running(venue, name="off") as run:
        run.strategy.buy(SYMBOL, 2, stop_loss=90)
        await until(lambda: venue.waiting)
    venue.price = 90
    venue.set(venue.waiting[0], 2)
    async with Running(venue, name="off") as run:
        await until(lambda: run.held == 0)
        assert run.session.engine.portfolio().cash == pytest.approx(9_980)
        assert run.strategy.reports[-1].is_exit
    assert len(session_fills("off")) == 2
    assert session_fills("off")[0]["reason"] == "stop loss"
    assert venue.held == 0


async def test_the_session_and_the_venue_never_both_sell():
    venue = with_stops()
    async with Running(venue) as run:
        run.strategy.buy(SYMBOL, 2, stop_loss=90)
        await until(lambda: venue.waiting)
        venue.fill_on_cancel = True
        venue.trade(89)
        await until(lambda: run.held == 0)
        await until(lambda: not run.session.engine.open_orders())
        assert venue.held == 0
        assert [o.type for o in venue.submitted] == [OrderType.MARKET, OrderType.STOP]


async def test_the_session_sells_the_rest_of_a_stop_that_filled_in_part():
    venue = with_stops()
    async with Running(venue) as run:
        run.strategy.buy(SYMBOL, 2, stop_loss=90)
        await until(lambda: venue.waiting)
        venue.set(venue.waiting[0], 0.5)
        venue.trade(89)
        await until(lambda: run.held == 0)
        assert venue.held == 0
        assert venue.submitted[-1].quantity == pytest.approx(1.5)


async def test_an_exit_waits_until_the_stop_is_cancelled():
    venue = with_stops()
    async with Running(venue) as run:
        run.strategy.buy(SYMBOL, 2, stop_loss=90)
        await until(lambda: venue.waiting)
        venue.cancel_errors = 1
        run.strategy.close(SYMBOL)
        await asyncio.sleep(1)
        assert len(venue.submitted) == 2  # nothing sold yet
        await until(lambda: run.held == 0)
        assert venue.held == 0
        assert not venue.waiting


async def test_the_stop_follows_the_position():
    venue = with_stops()
    async with Running(venue) as run:
        run.strategy.buy(SYMBOL, 2, stop_loss=90)
        await until(lambda: venue.waiting)
        run.strategy.set_exits(SYMBOL, stop_loss=95)
        await until(lambda: [o.stop_price for o in venue.waiting] == [95])
        run.strategy.sell(SYMBOL, 1)
        await until(lambda: run.held == 1 and [o.quantity for o in venue.waiting] == [1])
        run.strategy.buy(SYMBOL, 3)
        await until(lambda: run.held == 4 and [o.quantity for o in venue.waiting] == [4])
        run.strategy.sell(SYMBOL, 3, limit=120)  # these three can't back the stop loss as well
        await until(lambda: sorted(o.quantity for o in venue.waiting) == [1, 3])
        run.strategy.close(SYMBOL)
        await until(lambda: run.held == 0)
        assert venue.held == 0
        assert not venue.waiting


async def test_the_stop_trails(monkeypatch):
    monkeypatch.setattr("gammatrade.live.session.TRAIL_SECONDS", 0)
    venue = with_stops()
    async with Running(venue) as run:
        run.strategy.buy(SYMBOL, 2, trailing_stop=0.1)
        await until(lambda: [o.stop_price for o in venue.waiting] == [90])
        venue.trade(120)
        await until(lambda: [o.stop_price for o in venue.waiting] == [pytest.approx(108)])
        venue.trade(115)
        await asyncio.sleep(0.7)
        assert venue.waiting[0].stop_price == pytest.approx(108)


async def test_a_refused_stop_is_reported_and_still_watched():
    venue = with_stops()
    async with Running(venue) as run:
        run.strategy.buy(SYMBOL, 2, stop_loss=90)
        await until(lambda: run.held == 2)
        venue.refuse = "no stops today"
        await until(lambda: any("no stops today" in m for m in run.problems.messages))
        venue.refuse = ""
        venue.trade(89)
        await until(lambda: run.held == 0)


async def test_close_on_exit_leaves_nothing_behind():
    venue = with_stops()
    run = Running(venue)
    task = asyncio.create_task(run.session.run(close_positions=True))
    venue.trade(100)
    await until(lambda: run.session.engine.last_price(SYMBOL) > 0)
    run.strategy.buy(SYMBOL, 2, stop_loss=90)
    await until(lambda: venue.waiting)
    run.session.stop()
    await asyncio.wait_for(task, 10)
    assert venue.held == 0
    assert not venue.waiting


async def test_the_venue_can_announce_a_fill():
    venue = FakeVenue()
    async with Running(venue) as run:
        run.strategy.buy(SYMBOL, 2, limit=90)
        await until(lambda: venue.orders)
        tracked = next(iter(run.session._orders.values()))
        await until(lambda: tracked.venue_order_id)
        tracked.sent_ms -= 120_000  # after a minute the session only asks every 5 seconds
        venue.changed.put_nowait(ConnectionResetError("gone"))  # it connects again by itself
        await asyncio.sleep(1.2)
        venue.set(venue.submitted[0], 2)
        venue.changed.put_nowait(tracked.venue_order_id)
        await until(lambda: run.held == 2, seconds=0.5)


async def test_a_stop_the_venue_forgot_does_not_block_the_exit(monkeypatch):
    monkeypatch.setattr("gammatrade.live.session.LOST_ORDER_MS", 500)
    venue = with_stops()
    async with Running(venue) as run:
        run.strategy.buy(SYMBOL, 2, stop_loss=90)
        await until(lambda: venue.waiting)
        venue.forget(venue.waiting[0])
        run.strategy.close(SYMBOL)
        await until(lambda: run.held == 0)
        assert venue.held == 0


async def test_stops_when_asked_from_another_process():
    store = SessionStore("asked")
    session = LiveSession(Manual(), [SYMBOL], FakeVenue(), store=store)
    with pytest.raises(ValueError, match="running"):
        request_stop("asked")
    task = asyncio.create_task(session.run())
    await until(lambda: any(row["running"] for row in list_sessions()))
    request_stop("asked")
    await asyncio.wait_for(task, 5)
    (row,) = list_sessions()
    assert not row["running"] and not row["stopping"]


async def test_selling_everything_cancels_the_other_sales():
    venue = FakeVenue()
    async with Running(venue) as run:
        run.strategy.buy(SYMBOL, 2)
        await until(lambda: run.held == 2)
        run.strategy.sell(SYMBOL, 2, stop=80)
        run.strategy.sell(SYMBOL, 2, limit=120)
        await until(lambda: len(venue.orders) >= 2)
        run.strategy.close(SYMBOL)
        await until(lambda: run.held == 0)
        await until(lambda: not venue.waiting)
        await until(lambda: not run.strategy.open_orders())


async def test_an_exit_the_venue_cancels_is_tried_again():
    venue = FakeVenue()
    async with Running(venue) as run:
        run.strategy.buy(SYMBOL, 2, stop_loss=90)
        await until(lambda: run.held == 2)
        submit, calls = venue.submit, []

        async def cancels_once(order: Order) -> VenueOrder:
            calls.append(order)
            if len(calls) == 1:
                return VenueOrder(order.client_order_id, "x", OrderStatus.CANCELLED)
            return await submit(order)

        venue.submit = cancels_once  # type: ignore[method-assign]
        venue.trade(89)
        await until(lambda: calls)
        await until(lambda: run.held == 0 or venue.trade(89), seconds=15)
        assert len(calls) == 2
        assert run.problems.messages


async def test_the_daily_loss_limit_survives_a_restart():
    venue = FakeVenue()
    risk = RiskConfig(max_daily_loss=0.05)
    async with Running(venue, name="daily", risk=risk) as run:
        run.strategy.buy(SYMBOL, 50)
        await until(lambda: run.held == 50)
        venue.trade(80)
        await until(lambda: run.session.engine.portfolio().halted)
    async with Running(venue, name="daily", risk=risk) as run:
        portfolio = run.session.engine.portfolio()
        assert portfolio.halted_today
        assert "day" in portfolio.halt_reason
        assert run.strategy.buy(SYMBOL, 1).status is OrderStatus.REJECTED


async def test_a_session_taken_over_by_another_process_sends_nothing():
    venue = FakeVenue()
    run = Running(venue, name="twice")
    async with run:
        assert run.session.store
        run.session.store._db.execute("UPDATE sessions SET owner='another'")
        run.strategy.buy(SYMBOL, 1)
        await asyncio.wait_for(asyncio.shield(run.task), 10)
    assert not venue.submitted
    assert any("Another process" in m for m in run.problems.messages)


async def test_refuses_to_forget_a_position():
    venue = FakeVenue()
    async with Running(venue, name="symbols") as run:
        run.strategy.buy(SYMBOL, 1)
        await until(lambda: run.held == 1)
    session = LiveSession(Manual(), ["ETH/USD"], venue, venue, store=SessionStore("symbols"), costs=FREE)
    with pytest.raises(VenueError, match="still has a position or an order in BTC/USD"):
        await session.run()


async def test_day_orders_end_at_midnight():
    venue = FakeVenue()
    async with Running(venue) as run:
        run.strategy.buy(SYMBOL, 1, limit=50, time_in_force=TimeInForce.DAY)
        await until(lambda: venue.waiting)
        await asyncio.sleep(0.2)
        assert venue.waiting
        tracked = next(iter(run.session._orders.values()))
        await until(lambda: tracked.venue_order_id)
        tracked.order = dataclasses.replace(tracked.order, created_ms=tracked.order.created_ms - 86_400_000)
        await until(lambda: not venue.waiting)
        await until(lambda: not run.strategy.open_orders())


async def test_a_strategy_can_remember_things():
    class Counting(Manual):
        def on_start(self) -> None:
            super().on_start()
            self.count = 0

        def save_state(self) -> dict[str, int]:
            return {"count": self.count}

        def load_state(self, state: dict[str, int]) -> None:
            self.count = state["count"]

    for expected in (0, 7):
        run = Running(FakeVenue(), live=False, name="memory")
        run.strategy = run.session.strategy = Counting()
        async with run:
            assert run.strategy.count == expected
            run.strategy.count = 7


async def test_missed_bars_are_loaded(monkeypatch):
    minute = 60_000
    venue = FakeVenue()
    session = LiveSession(Manual(), [SYMBOL], venue, timeframe="1m", warm_up=0)
    session.strategy.start(session)
    start = 30_000_000 * minute
    session._last_bar[SYMBOL] = start
    venue.history = [Bar(SYMBOL, start + n * minute, n, n, n, n, 9) for n in range(1, 5)]
    monkeypatch.setattr(LiveSession, "now_ms", start + 4 * minute)
    session._building = {start + 4 * minute: {SYMBOL: Bar(SYMBOL, start + 4 * minute, 4, 4, 4, 4, 1)}}
    await session._close_bars(start + 5 * minute)
    assert [b.timestamp_ms for b in session.strategy.bars[SYMBOL]] == [
        start + n * minute for n in range(1, 5)
    ]
    assert session.strategy.bars[SYMBOL][-1].volume == 9


async def test_indicators_on_longer_bars_are_ready_at_the_start():
    hour, day = 3_600_000, 86_400_000

    class Prices(FakeVenue):
        def fetch_bars(self, symbol, timeframe, start_ms, end_ms):  # type: ignore[no-untyped-def]
            length = day if timeframe == "1d" else hour
            closes = range((start_ms // length + 1) * length, end_ms + 1, length)
            return [Bar(symbol, t, t, t, t, t, 1) for t in closes]

    class Trend(Manual):
        def on_start(self) -> None:
            super().on_start()
            self.trend = self.indicator(SMA, 25, timeframe="1d")

    session = LiveSession(Trend(), [SYMBOL], Prices(), timeframe="1h", warm_up=30)
    session.strategy.start(session)
    await session._warm_up()
    today = session.now_ms // day * day
    # Each day counted once, though some come as daily bars and the last ones as hours
    assert session.strategy.trend[SYMBOL].value == pytest.approx(today - 12 * day)


async def test_reconcile_flatten_tracks_position_when_closing_order_is_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("GAMMATRADE_HOME", str(tmp_path))
    monkeypatch.setattr("gammatrade.live.session.BALANCE_DELAY", 0.0)

    venue = FakeVenue()
    async with Running(venue, name="flat-refuse") as run:
        run.strategy.buy(SYMBOL, 3)
        await until(lambda: run.held == 3)

    # Broker holds 2 (diverged from local 3) and refuses the flatten order
    class RefusingFlattenVenue(FakeVenue):
        async def submit(self, order: Order) -> VenueOrder:
            self.submitted.append(order)
            return VenueOrder(order.client_order_id, "", OrderStatus.REJECTED, message="market closed")

    refusing = RefusingFlattenVenue()
    refusing.held = 2.0
    refusing.cash = venue.cash
    problems = Problems()
    store = SessionStore("flat-refuse")
    session = LiveSession(
        Manual(),
        [SYMBOL],
        refusing,
        refusing,
        costs=CostConfig(cash=10_000, commission_bps=0, slippage_bps=0),
        store=store,
        observers=[problems],
        warm_up=0,
        reconcile_policy="flatten",
    )
    with pytest.raises(VenueError, match="market closed"):
        await session.run()

    assert any("market closed" in msg for msg in problems.messages)
    assert session.engine.position(SYMBOL).quantity == pytest.approx(2.0)
    saved = next(row["state"] for row in list_sessions() if row["name"] == "flat-refuse")
    assert saved is not None
    assert any(p.symbol == SYMBOL and p.quantity == pytest.approx(2.0) for p in saved.positions)

    # When the broker diverges again and fills the flatten order, local and venue drop to 0
    filling = FakeVenue()
    filling.held = 1.0
    filling.cash = venue.cash
    async with Running(filling, name="flat-refuse", reconcile_policy="flatten") as run2:
        assert run2.held == pytest.approx(0.0)
        assert filling.held == pytest.approx(0.0)


async def test_reconcile_flatten_cancels_unfilled_and_tracks_unclear_order(tmp_path, monkeypatch):
    monkeypatch.setenv("GAMMATRADE_HOME", str(tmp_path))
    monkeypatch.setattr("gammatrade.live.session.BALANCE_DELAY", 0.0)

    venue = FakeVenue()
    async with Running(venue, name="flat-pending") as run:
        run.strategy.buy(SYMBOL, 3)
        await until(lambda: run.held == 3)

    # Case A: Broker accepts flatten order as SUBMITTED without filling, and honors cancel()
    class PendingCancelableVenue(FakeVenue):
        def __init__(self) -> None:
            super().__init__()
            self.fill_share = 0.0

    pending = PendingCancelableVenue()
    pending.held = 2.0
    pending.cash = venue.cash
    s1 = LiveSession(
        Manual(),
        [SYMBOL],
        pending,
        pending,
        costs=CostConfig(cash=10_000, commission_bps=0, slippage_bps=0),
        store=SessionStore("flat-pending"),
        warm_up=0,
        reconcile_policy="flatten",
    )
    with pytest.raises(VenueError, match="cancelled"):
        await s1.run()
    assert not pending.waiting
    assert s1.engine.position(SYMBOL).quantity == pytest.approx(2.0)

    # Case B: Broker accepts flatten order, find_order errors, and cancel fails -> order saved as tracked
    class UnclearFlattenVenue(FakeVenue):
        def __init__(self) -> None:
            super().__init__()
            self.fill_share = 0.0
            self.fail_queries = True

        async def cancel(self, order: Order, venue_order_id: str) -> None:
            if self.fail_queries:
                raise TimeoutError("cancel timeout")
            await super().cancel(order, venue_order_id)

        async def find_order(self, order: Order, venue_order_id: str) -> VenueOrder | None:
            if self.fail_queries:
                raise TimeoutError("status timeout")
            return await super().find_order(order, venue_order_id)

    unclear = UnclearFlattenVenue()
    unclear.held = 1.5
    unclear.cash = venue.cash
    s2 = LiveSession(
        Manual(),
        [SYMBOL],
        unclear,
        unclear,
        costs=CostConfig(cash=10_000, commission_bps=0, slippage_bps=0),
        store=SessionStore("flat-pending"),
        warm_up=0,
        reconcile_policy="flatten",
    )
    with pytest.raises(VenueError, match="submitted"):
        await s2.run()
    saved = next(row["state"] for row in list_sessions() if row["name"] == "flat-pending")
    assert saved is not None
    assert len(saved.orders) == 1
    assert any(p.symbol == SYMBOL and p.quantity == pytest.approx(1.5) for p in saved.positions)

    unclear.fail_queries = False
    flat_order = unclear.submitted[-1]
    unclear.set(flat_order, flat_order.quantity)
    assert unclear.held == pytest.approx(0.0)

    async with Running(unclear, name="flat-pending", reconcile_policy="flatten") as run3:
        assert run3.held == pytest.approx(0.0)


async def test_reconcile_flatten_cancels_stop_retries_and_uses_alnum_id(tmp_path, monkeypatch):
    monkeypatch.setenv("GAMMATRADE_HOME", str(tmp_path))
    monkeypatch.setattr("gammatrade.live.session.BALANCE_DELAY", 0.0)

    # First run buys 3 with a resting stop loss at the broker (reserves coins in FakeVenue.free)
    venue = FakeVenue()
    venue.stops = OrderType.STOP
    async with Running(venue, name="flat-stop") as run:
        run.strategy.buy(SYMBOL, 3, stop_loss=90)
        await until(lambda: run.held == 3 and len(venue.waiting) == 1)

    # Next run: broker holds 2 (diverged from 3) and refuses first flatten attempt
    refusing = FakeVenue()
    refusing.stops = OrderType.STOP
    refusing.held = 2.0
    refusing.cash = venue.cash
    refusing.orders = dict(venue.orders)
    refusing.submitted = list(venue.submitted)
    refusing.refuse = "temporarily halted"
    s1 = LiveSession(
        Manual(),
        [SYMBOL],
        refusing,
        refusing,
        costs=CostConfig(cash=10_000, commission_bps=0, slippage_bps=0),
        store=SessionStore("flat-stop"),
        warm_up=0,
        reconcile_policy="flatten",
    )
    with pytest.raises(VenueError, match="temporarily halted"):
        await s1.run()
    assert not refusing.waiting
    flat_submitted = refusing.submitted[-1]
    assert flat_submitted.client_order_id.isalnum()

    refusing.refuse = ""
    async with Running(refusing, name="flat-stop", reconcile_policy="flatten") as run2:
        assert run2.held == pytest.approx(0.0)
        assert refusing.held == pytest.approx(0.0)


def flattening(venue: FakeVenue) -> Running:
    venue.ticks = asyncio.Queue()
    return Running(venue, name="flatten", reconcile_policy="flatten")


async def test_flatten_leaves_a_later_position_alone(monkeypatch):
    monkeypatch.setattr("gammatrade.live.session.BALANCE_DELAY", 0.0)
    venue = FakeVenue()
    async with Running(venue, name="flatten") as run:
        run.strategy.buy(SYMBOL, 5)
        await until(lambda: run.held == 5)
    venue.held, venue.refuse = 2.0, "market closed"
    with pytest.raises(VenueError, match="market closed"):
        async with flattening(venue):
            pass
    venue.refuse, venue.ticks = "", asyncio.Queue()
    async with Running(venue, name="flatten") as run:  # the default policy goes on with the position
        run.strategy.close(SYMBOL)
        await until(lambda: run.held == 0)
        run.strategy.buy(SYMBOL, 7)
        await until(lambda: run.held == 7)
    async with flattening(venue) as run:
        assert (run.held, venue.held) == (7, 7)


@pytest.mark.parametrize("sold", [0.5, 2, 5])
async def test_flatten_sells_only_what_the_stop_loss_left(monkeypatch, sold):
    class Margin(FakeVenue):
        """Lets an account go short, and fills a part of the stop loss just before it is cancelled."""

        free = 1e9
        late = False

        async def cancel(self, order: Order, venue_order_id: str) -> None:
            if self.late and order.type is OrderType.STOP:
                self.set(order, sold)
                self.orders[order.client_order_id] = dataclasses.replace(
                    self.orders[order.client_order_id], status=OrderStatus.CANCELLED
                )
            else:
                await super().cancel(order, venue_order_id)

    monkeypatch.setattr("gammatrade.live.session.BALANCE_DELAY", 0.0)
    venue = Margin()
    venue.stops = OrderType.STOP
    async with Running(venue, name="flatten") as run:
        run.strategy.buy(SYMBOL, 5, stop_loss=90)
        await until(lambda: run.held == 5 and venue.waiting)
    venue.held, venue.late = 2.0, True
    if sold > 2:  # the stop loss was for more than the account had
        with pytest.raises(VenueError, match="now has -3"):
            async with flattening(venue):
                pass
    async with flattening(venue) as run:
        assert run.held == pytest.approx(0)
        assert venue.held == pytest.approx(0)


async def test_changes_to_an_order_are_limited_too():
    class Changes(FakeVenue):
        changed_orders = 0

        async def amend(self, order: Order) -> VenueOrder:
            self.changed_orders += 1
            return self.orders[order.client_order_id]

    venue = Changes()
    async with Running(venue, risk=RiskConfig(max_orders_per_second=5)) as run:
        placed = run.strategy.buy(SYMBOL, 1, limit=50)
        await until(lambda: venue.waiting)
        await asyncio.sleep(1.1)
        for price in range(51, 81):
            run.strategy.amend(placed, limit=price)
        await until(lambda: venue.changed_orders >= 5)
        await asyncio.sleep(0.05)
        assert venue.changed_orders == 5


async def test_refused_amend_in_paper_keeps_on_order_quiet():
    async with Running(FakeVenue(), live=False, risk=RiskConfig(max_order_size=10)) as run:
        placed = run.strategy.buy(SYMBOL, 1, limit=50)
        assert len(run.session.engine.open_orders()) == 1
        rep = run.strategy.amend(placed, quantity=500)
        assert rep is not None
        assert rep.status is OrderStatus.REJECTED
        assert all(r.status is not OrderStatus.REJECTED for r in run.strategy.reports)
        assert len(run.session.engine.open_orders()) == 1
        assert run.session.engine.open_orders()[0].quantity == pytest.approx(1.0)


async def test_duplicate_sells_never_go_short_with_shorting_off():
    class SlowSellVenue(FakeVenue):
        async def submit(self, order: Order) -> VenueOrder:
            if order.side is Side.SELL:
                self.submitted.append(order)
                # Fill immediately without rejecting shorts, simulating a broker with margin
                self.set(order, order.quantity)
                return self.orders[order.client_order_id]
            return await super().submit(order)

    venue = SlowSellVenue()
    venue.fill_share = 1.0
    async with Running(venue) as run:
        run.strategy.buy(SYMBOL, 10)
        await until(lambda: run.held == 10)
        # Keep the first sell unfilled at the venue so the second sell sees it in flight
        orig_submit = venue.submit

        async def resting_sell(order: Order) -> VenueOrder:
            if order.side is Side.SELL:
                venue.submitted.append(order)
                venue.set(order, 0.0)
                return venue.orders[order.client_order_id]
            return await orig_submit(order)

        venue.submit = resting_sell  # type: ignore[method-assign]
        run.strategy.sell(SYMBOL, 10)
        run.strategy.sell(SYMBOL, 10)
        await until(lambda: len(venue.submitted) >= 2)
        await asyncio.sleep(0.1)
        sells = [o for o in venue.submitted if o.side is Side.SELL]
        assert sum(o.quantity for o in sells) == pytest.approx(10.0)
        # Now fill the resting sell: position ends at 0, never -10
        venue.set(sells[0], sells[0].quantity)
        venue.changed.put_nowait(sells[0].client_order_id)
        await until(lambda: run.held == 0)
        assert venue.held == pytest.approx(0.0)


async def test_partial_sell_does_not_drop_intentional_leftover():
    venue = FakeVenue()
    venue.cash = 200_000.0
    async with Running(venue, costs=CostConfig(cash=200_000, slippage_bps=0, commission_bps=0)) as run:
        run.strategy.buy(SYMBOL, 1005)
        await until(lambda: run.held == 1005)
        run.strategy.sell(SYMBOL, 1000)
        await until(lambda: venue.held == 5)
        await asyncio.sleep(0.05)
        assert run.held == pytest.approx(5.0)


async def test_market_sell_cancels_resting_limit_sell_and_closes():
    venue = FakeVenue()
    async with Running(venue) as run:
        run.strategy.buy(SYMBOL, 10)
        await until(lambda: run.held == 10)
        lim = run.strategy.sell(SYMBOL, 10, limit=120)
        await until(lambda: lim.client_order_id in venue.orders)
        run.strategy.sell(SYMBOL, 10)
        await until(lambda: run.held == 0)
        assert venue.held == pytest.approx(0.0)
        assert not venue.waiting


async def test_partial_market_sell_keeps_resting_orders_that_are_not_in_the_way():
    venue = FakeVenue()
    async with Running(venue) as run:
        run.strategy.buy(SYMBOL, 10)
        await until(lambda: run.held == 10)
        target = run.strategy.sell(SYMBOL, 5, limit=120)
        await until(lambda: target.client_order_id in venue.orders)
        stop = run.strategy.sell(SYMBOL, 10, stop=80)
        run.strategy.sell(SYMBOL, 2)
        await until(lambda: run.held == 8)
        waiting = {o.client_order_id for o in run.strategy.open_orders(SYMBOL)}
        assert waiting == {target.client_order_id, stop.client_order_id}


@pytest.mark.parametrize("hook", ["on_tick", "on_data"])
async def test_a_mistake_in_the_strategy_is_not_a_lost_connection(hook):
    def broken(self, _):
        raise KeyError("mistake")

    class Source(ExternalAdapter):
        name = "source"

        async def fetch(self):
            return DataEvent("source", 1, {})

    strategy = type("Broken", (Manual,), {hook: broken})()
    session = LiveSession(strategy, [SYMBOL], FakeVenue(), costs=FREE, external=[Source()], warm_up=0)
    session.prices.trade(100)
    with pytest.raises(KeyError, match="mistake"):
        await asyncio.wait_for(session.run(), 5)
