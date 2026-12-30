"""Several venues in one session."""

import asyncio

import pytest
from test_live import SYMBOL, FakeVenue, Running, until

from gammatrade import Bar
from gammatrade.core.models import Order, OrderStatus, OrderType, Side, Tick
from gammatrade.data import load_bars
from gammatrade.venues import CombinedVenue, Offer, Router, VenueError, create_venue
from gammatrade.venues.combined import parse
from gammatrade.venues.routing import BestPrice


class Two(CombinedVenue):
    """Two scripted brokers, with what `Running` needs."""

    def __init__(self, router: Router | None = None) -> None:
        self.one, self.two = FakeVenue(), FakeVenue()
        super().__init__({"one": self.one, "two": self.two}, router=router)
        self.price = 100.0

    def trade(self, price: float) -> None:
        self.one.trade(price)
        self.two.trade(price)


def order(side: Side = Side.BUY) -> Order:
    return Order("id", SYMBOL, side, 1)


def test_the_names_of_several_venues():
    assert parse("kraken+coinbase") == [("kraken", []), ("coinbase", [])]
    assert parse("alpaca[AAPL, SPY]+kraken") == [("alpaca", ["AAPL", "SPY"]), ("kraken", [])]
    assert parse("mine.py:Broker[BTC/USD]") == [("mine.py:Broker", ["BTC/USD"])]
    for wrong in ("kraken+", "kraken+kraken", "alpaca[AAPL"):
        with pytest.raises(ValueError, match="venue"):
            parse(wrong)


def test_best_price_counts_fees():
    offers = [Offer("one", 99, 101), Offer("two", 99.5, 100.9), Offer("old", 200, 1, age_seconds=60)]
    assert BestPrice().choose(order(), offers) == "two"
    assert BestPrice().choose(order(Side.SELL), offers) == "two"
    dear = BestPrice(fees_bps="one=0, two=100")
    assert dear.choose(order(), offers) == "one"
    assert dear.choose(order(Side.SELL), offers) == "one"
    assert BestPrice().choose(order(), [Offer("one"), Offer("two")]) == "one"
    with pytest.raises(ValueError, match="fees_bps"):
        BestPrice(fees_bps="one:5")


def test_symbols_belong_to_venues():
    one, two = FakeVenue(), FakeVenue()
    venue = CombinedVenue({"one": one, "two": two}, {"one": ["AAPL"], "two": [SYMBOL]})
    assert venue.feed("AAPL") is one
    assert venue.feed(SYMBOL) is two
    with pytest.raises(VenueError, match="set up for MSFT"):
        venue.feed("MSFT")


def test_history_comes_from_each_symbols_venue(tmp_path, monkeypatch):
    file = tmp_path / "feeds.py"
    file.write_text(
        "from gammatrade import Bar\nfrom gammatrade.venues import Venue\n"
        "class Feed(Venue):\n"
        "    def fetch_bars(self, symbol, timeframe, start_ms, end_ms):\n"
        "        return [Bar(symbol, end_ms, *[self.price] * 4, 1)]\n"
        "class A(Feed):\n    name, price = 'a', 1\nclass B(Feed):\n    name, price = 'b', 2\n"
    )
    source = f"{file}:A[X]+{file}:B[Y]"
    assert {b.symbol: b.close for b in load_bars(["X", "Y"], source, cache=False)} == {"X": 1, "Y": 2}


def test_bars_come_from_the_next_venue_if_one_fails():
    class Broken(FakeVenue):
        def fetch_bars(self, *_):
            raise ConnectionError("down")

    two = FakeVenue()
    two.history = [Bar(SYMBOL, 5, 1, 1, 1, 1, 1)]
    assert CombinedVenue({"one": Broken(), "two": two}).fetch_bars(SYMBOL, "1h", 0, 9) == two.history


async def test_a_position_stays_at_its_broker():
    class Alternate(Router):
        turn = 0

        def choose(self, order, offers):
            self.turn += 1
            return offers[self.turn % 2].venue

    venue = Two(Alternate())
    async with Running(venue) as run:
        run.strategy.buy(SYMBOL, 1)
        await until(lambda: run.held == 1)
        run.strategy.buy(SYMBOL, 1)
        await until(lambda: run.held == 2)
        assert (venue.one.held, venue.two.held) == (0, 2)
        run.strategy.close(SYMBOL)
        await until(lambda: run.held == 0)
        assert (venue.one.held, venue.two.held) == (0, 0)
        await until(lambda: not venue._homes)
        run.strategy.buy(SYMBOL, 1)
        await until(lambda: run.held == 1)
        assert (venue.one.held, venue.two.held) == (1, 0)


async def test_stop_losses_wait_at_the_broker_that_holds_the_position():
    class Second(Router):
        def choose(self, order, offers):
            return offers[-1].venue

    venue = Two(Second())
    venue.one.stops = venue.two.stops = OrderType.STOP
    async with Running(venue) as run:
        run.strategy.buy(SYMBOL, 1, stop_loss=90)
        await until(lambda: venue.two.waiting)
        assert venue.two.waiting[0].stop_price == 90
        assert not venue.one.submitted


async def test_a_restart_remembers_the_broker(tmp_path, monkeypatch):
    monkeypatch.setenv("GAMMATRADE_HOME", str(tmp_path))

    class Second(Router):
        def choose(self, order, offers):
            return offers[-1].venue

    venue = Two(Second())
    async with Running(venue, name="two") as run:
        run.strategy.buy(SYMBOL, 1)
        await until(lambda: run.held == 1)

    again = Two()  # would choose the first one
    again.two.held, again.two.cash = venue.two.held, venue.two.cash
    async with Running(again, name="two") as run:
        assert run.held == 1
        run.strategy.close(SYMBOL)
        await until(lambda: run.held == 0)
        assert again.two.held == 0
        assert not again.one.submitted


async def test_a_lost_answer_is_found_at_the_right_broker():
    venue = Two()
    venue.one.lose_answers = 1
    async with Running(venue) as run:
        run.strategy.buy(SYMBOL, 1)
        await until(lambda: run.held == 1)
        assert len(venue.one.submitted) == 1
        assert not venue.two.submitted


async def test_new_positions_avoid_a_broker_that_does_not_answer():
    venue = Two()
    venue.one.lose_answers = 1
    async with Running(venue) as run:
        run.strategy.buy(SYMBOL, 1)
        await until(lambda: run.held == 1)
        run.strategy.close(SYMBOL)
        await until(lambda: run.held == 0 and not venue._homes)
        run.strategy.buy(SYMBOL, 1)
        await until(lambda: run.held == 1)
        assert venue.two.held == 1


async def next_price(stream) -> float:
    return (await asyncio.wait_for(anext(stream), 3)).price


async def test_prices_change_over_when_a_feed_breaks_and_back():
    venue = Two()
    stream = venue.stream([SYMBOL])
    venue.one.trade(1)
    assert await next_price(stream) == 1
    venue.two.trade(2)  # only the first venue counts
    venue.one.trade(3)
    assert await next_price(stream) == 3
    venue.one.ticks.put_nowait(ConnectionError("gone"))
    waiting = asyncio.create_task(anext(stream))
    await until(lambda: venue._streaming["one"] is False)
    venue.two.trade(4)
    assert (await asyncio.wait_for(waiting, 3)).price == 4
    venue.one.trade(5)  # connected again after a second
    assert await next_price(stream) == 5
    await stream.aclose()


async def test_a_feed_that_is_down_from_the_start_does_not_matter():
    venue = Two()
    venue.one.ticks.put_nowait(ConnectionError("down"))
    stream = venue.stream([SYMBOL])
    waiting = asyncio.create_task(anext(stream))
    await until(lambda: venue._streaming.get("one") is False)
    venue.two.trade(7)
    assert (await asyncio.wait_for(waiting, 3)).price == 7
    await stream.aclose()


async def test_the_session_hears_when_all_feeds_are_down():
    venue = Two()
    for one in (venue.one, venue.two):
        one.ticks.put_nowait(ConnectionError("down"))
    with pytest.raises(ConnectionError):
        await asyncio.wait_for(anext(venue.stream([SYMBOL])), 3)


async def test_accounts_are_added_up():
    venue = Two()
    account = await venue.account([SYMBOL])
    assert account.cash == 20_000
    assert account.positions == {}  # what it holds there isn't ours

    async def euros(symbols):
        from gammatrade.venues import Account

        return Account(1, 1, "EUR")

    venue.two.account = euros
    with pytest.raises(VenueError, match="different currencies"):
        await venue.account([SYMBOL])


async def test_a_quote_from_the_better_broker_wins():
    venue = Two(BestPrice())
    async with Running(venue) as run:
        venue.one.ticks.put_nowait(Tick(SYMBOL, 100, 1, bid=99, ask=102))
        venue.two.ticks.put_nowait(Tick(SYMBOL, 100, 1, bid=99, ask=101))
        await until(lambda: venue._offer("two", SYMBOL).ask == 101)
        await until(lambda: venue._offer("one", SYMBOL).ask == 102)
        report = run.strategy.buy(SYMBOL, 1)
        assert report.status is OrderStatus.SUBMITTED
        await until(lambda: run.held == 1)
        assert venue.two.held == 1


def test_a_router_from_a_file(tmp_path):
    file = tmp_path / "mine.py"
    file.write_text(
        "from gammatrade.venues import Router\n"
        "class Last(Router):\n    def choose(self, order, offers): return offers[-1].venue\n"
    )
    venue = create_venue("kraken+coinbase", router=str(file))
    assert venue.router.choose(order(), [Offer("a"), Offer("b")]) == "b"
    assert list(venue.venues) == ["kraken", "coinbase"]


def test_only_some_combinations_need_a_choice():
    venues = {"one": FakeVenue(), "two": FakeVenue()}
    assert not CombinedVenue(venues).has_one_broker_each([SYMBOL])
    assert CombinedVenue(venues, {"one": ["A"], "two": ["B"]}).has_one_broker_each(["A", "B"])


def test_parts_of_the_services(monkeypatch):
    pytest.importorskip("prometheus_client")
    pytest.importorskip("redis")
    from gammatrade.plugins import Part
    from gammatrade.services.__main__ import _parts

    monkeypatch.setenv("STRATEGY_RULES", "cooldown:minutes=30; rules.py:Mine:a=1,b=2 ;")
    assert _parts("STRATEGY_RULES") == [
        Part("cooldown", {"minutes": "30"}),
        Part("rules.py:Mine", {"a": "1", "b": "2"}),
    ]
    monkeypatch.setenv("STRATEGY_RULES", "")
    assert _parts("STRATEGY_RULES") == []


@pytest.mark.parametrize("steps", range(6))
async def test_stopping_order_books_as_a_feed_drops_does_not_hang(steps):
    """Cancelling stream_order_books right as a venue feed drops must exit cleanly."""
    from gammatrade.core.models import BookLevel, OrderBook

    drop = asyncio.Event()
    entered_second = asyncio.Event()

    class BookVenue(FakeVenue):
        def __init__(self, should_drop: bool) -> None:
            super().__init__()
            self._should_drop = should_drop

        async def stream_order_books(self, symbols, depth=20):
            yield OrderBook(SYMBOL, 1, (BookLevel(99.0, 1.0),), (BookLevel(101.0, 1.0),))
            if self._should_drop:
                await drop.wait()
                return
            entered_second.set()
            await asyncio.Event().wait()

    one, two = BookVenue(should_drop=True), BookVenue(should_drop=False)
    venue = CombinedVenue({"one": one, "two": two})

    received = 0

    async def consume() -> None:
        nonlocal received
        async for _ in venue.stream_order_books([SYMBOL]):
            received += 1

    task = asyncio.create_task(consume())
    await until(lambda: received >= 1 and entered_second.is_set())
    drop.set()
    for _ in range(steps):
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=1.0)
    current = asyncio.current_task()
    lingering = [t for t in asyncio.all_tasks() if t is not current and not t.done()]
    assert lingering == []


async def test_until_done_cancels_pending_getter():
    """until_done cancels and awaits its queue getter on shutdown."""
    from gammatrade.venues.base import until_done

    queue: asyncio.Queue[int] = asyncio.Queue()
    worker = asyncio.create_task(asyncio.Event().wait())

    async def drain() -> None:
        async for _ in until_done(queue, [worker]):
            pass

    consumer = asyncio.create_task(drain())
    await asyncio.sleep(0)
    consumer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(consumer, timeout=1.0)
    assert worker.cancelled()
    current = asyncio.current_task()
    lingering = [t for t in asyncio.all_tasks() if t is not current and not t.done()]
    assert lingering == []
