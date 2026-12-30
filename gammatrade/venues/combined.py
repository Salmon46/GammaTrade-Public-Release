"""Several venues that look like one."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import AsyncIterator, Sequence
from dataclasses import replace
from typing import Any

from gammatrade.core.models import Bar, Order, OrderBook, OrderType, Side, Tick
from gammatrade.venues.base import Account, Venue, VenueError, VenueOrder, changes, until_done
from gammatrade.venues.routing import First, Offer, Router

logger = logging.getLogger("gammatrade.venues")

SILENT_SECONDS = 30.0  # without a price, while another venue has some
RETRY_SECONDS = 60.0  # before a broker that didn't answer gets a new position
SEPARATOR = "|"  # between the venue and its order id


def parse(spec: str) -> list[tuple[str, list[str]]]:
    """``alpaca[AAPL,SPY]+kraken`` as names with their symbols. No symbols means all of them."""
    found = []
    for item in re.split(r"\+(?![^\[]*\])", spec):
        match = re.fullmatch(r"\s*([^\[\]]+?)\s*(?:\[([^\[\]]*)\])?\s*", item)
        if match is None:
            raise ValueError(
                f"Write several venues as kraken+coinbase or alpaca[AAPL,SPY]+kraken, not {spec!r}"
            )
        found.append((match[1], [s.strip() for s in (match[2] or "").split(",") if s.strip()]))
    names = [name for name, _ in found]
    if len(set(names)) < len(names):
        raise ValueError(f"{spec!r} has the same venue twice")
    return found


class CombinedVenue(Venue):
    """Prices come from the first venue that has the symbol, and from the next one while it is down.

    A `Router` picks the broker of each new position. The position stays there until it is closed.
    """

    def __init__(
        self,
        venues: dict[str, Venue],
        symbols: dict[str, list[str]] | None = None,
        router: Router | None = None,
    ) -> None:
        self.name = " and ".join(v.name for v in venues.values())  # type: ignore[misc]
        self.venues = venues
        self.router = router or First()
        self._symbols = symbols or {}
        self.trades = any(v.trades for v in venues.values())  # type: ignore[misc]
        self._homes: dict[str, str] = {}  # symbol -> broker, while a position or an order is there
        self._ticks: dict[tuple[str, str], tuple[Tick, float]] = {}  # (venue, symbol) -> last, when
        self._books: dict[tuple[str, str], tuple[OrderBook, float]] = {}  # (venue, symbol) -> book, when
        self._streaming: dict[str, bool | None] = {}  # None until the first price or failure
        self._failed: dict[str, float] = {}  # when a broker last didn't answer

    def describe(self) -> str:
        return " and ".join(venue.describe() for venue in self.venues.values())

    # Who does what

    def _with(self, symbol: str) -> list[str]:
        """Venues for a symbol, in order."""
        found = [n for n in self.venues if not self._symbols.get(n) or symbol in self._symbols[n]]
        if not found:
            raise VenueError(f"None of {', '.join(self.venues)} is set up for {symbol}")
        return found

    def _brokers(self, symbol: str) -> list[str]:
        found = [n for n in self._with(symbol) if self.venues[n].trades]
        if not found:
            raise VenueError(f"No broker for {symbol}. {', '.join(self._with(symbol))} only has prices")
        return found

    def has_one_broker_each(self, symbols: Sequence[str]) -> bool:
        """Whether nobody has to choose, or to remember the choice."""
        return all(len(self._brokers(s)) == 1 for s in symbols)

    def _is_down(self, name: str) -> bool:
        silent = self._streaming.get(name) is False
        return silent or time.monotonic() - self._failed.get(name, -RETRY_SECONDS) < RETRY_SECONDS

    def _home(self, symbol: str, order: Order | None = None) -> Venue:
        if symbol not in self._homes:
            brokers = self._brokers(symbol)
            if order is None:
                return self.venues[brokers[0]]
            offers = [self._offer(n, symbol) for n in brokers if not self._is_down(n)]
            offers = offers or [self._offer(n, symbol) for n in brokers]
            chosen = offers[0].venue if len(offers) == 1 else self.router.choose(order, offers)
            if chosen not in {o.venue for o in offers}:
                raise VenueError(f"The router chose {chosen!r}, which isn't one of the offers")
            self._homes[symbol] = chosen
            if len(brokers) > 1:
                logger.info("%s goes to %s", symbol, chosen)
        return self.venues[self._homes[symbol]]

    def _offer(self, name: str, symbol: str) -> Offer:
        now = time.monotonic()
        tick, at = self._ticks.get((name, symbol), (None, 0.0))
        book_entry = self._books.get((name, symbol))
        book = book_entry[0] if book_entry is not None else None
        book_age = (now - book_entry[1]) if book_entry is not None else float("inf")
        if tick is None:
            if book_entry is not None:
                book_obj = book_entry[0]
                return Offer(
                    name,
                    book_obj.best_bid,
                    book_obj.best_ask,
                    book_obj.mid_price,
                    book_age,
                    book=book_obj,
                    book_age_seconds=book_age,
                )
            return Offer(name)
        return Offer(
            name,
            tick.bid,
            tick.ask,
            tick.price,
            now - at,
            book=book,
            book_age_seconds=book_age,
        )

    def _holder(self, symbol: str) -> str | None:
        """Where a position would be. None if it could be at any of several brokers."""
        brokers = self._brokers(symbol)
        return self._homes.get(symbol) or (brokers[0] if len(brokers) == 1 else None)

    def released(self, symbol: str) -> None:
        self._homes.pop(symbol, None)

    def save_state(self) -> Any:
        return dict(self._homes)

    def load_state(self, state: Any) -> None:
        if gone := {s: v for s, v in state.items() if v not in self.venues}:
            symbol, name = next(iter(gone.items()))
            raise VenueError(f"{symbol} is held at {name}, which isn't in the settings any more")
        self._homes = dict(state)

    # Market data

    def feed(self, symbol: str) -> Venue:
        return self.venues[self._with(symbol)[0]]

    def adjusts(self, symbol: str) -> bool:
        return self.feed(symbol).adjusts(symbol)

    def history_ms(self, timeframe: str) -> int | None:
        kept = [ms for v in self.venues.values() if (ms := v.history_ms(timeframe)) is not None]
        return min(kept, default=None)

    def fetch_bars(self, symbol: str, timeframe: str, start_ms: int, end_ms: int) -> Sequence[Bar]:
        names = self._with(symbol)
        for name in names[:-1]:
            try:
                return self.venues[name].fetch_bars(symbol, timeframe, start_ms, end_ms)
            except Exception as error:
                logger.warning("No bars for %s from %s, asking the next venue: %s", symbol, name, error)
        return self.venues[names[-1]].fetch_bars(symbol, timeframe, start_ms, end_ms)

    async def stream(self, symbols: Sequence[str]) -> AsyncIterator[Tick]:
        feeds: dict[str, list[str]] = {}
        for symbol in symbols:
            for name in self._with(symbol):
                feeds.setdefault(name, []).append(symbol)
        self._streaming = dict.fromkeys(feeds)
        self._ticks.clear()
        queue: asyncio.Queue[tuple[str, Tick]] = asyncio.Queue()
        tasks = [asyncio.create_task(self._follow(name, own, queue)) for name, own in feeds.items()]
        async for name, tick in until_done(queue, tasks):
            now = time.monotonic()
            self._ticks[name, tick.symbol] = tick, now
            if self._is_source(name, tick.symbol, now):
                yield tick

    async def _follow(self, name: str, symbols: list[str], queue: asyncio.Queue[tuple[str, Tick]]) -> None:
        delay = 1.0
        while True:
            try:
                async for tick in self.venues[name].stream(symbols):
                    if not self._streaming[name]:
                        logger.info("Prices from %s", name)
                    self._streaming[name], delay = True, 1.0
                    queue.put_nowait((name, tick))
                raise ConnectionError("the price stream ended")
            except VenueError:
                raise
            except Exception as error:
                self._streaming[name] = False
                if all(state is False for state in self._streaming.values()):
                    raise  # nobody has prices, so the session has to know
                logger.warning("Lost the prices of %s, using the next venue: %s", name, error)
            await asyncio.sleep(delay)
            delay = min(2 * delay, 60.0)

    def _is_source(self, name: str, symbol: str, now: float) -> bool:
        """Whether this is the first venue with fresh prices. Mixing them would make up movements."""
        for earlier in self._with(symbol):
            if earlier == name:
                return True
            last = self._ticks.get((earlier, symbol))
            if self._streaming.get(earlier) and last and now - last[1] < SILENT_SECONDS:
                return False
        return False

    async def stream_order_books(self, symbols: Sequence[str], depth: int = 20) -> AsyncIterator[OrderBook]:
        feeds: dict[str, list[str]] = {}
        for symbol in symbols:
            for name in self._with(symbol):
                feeds.setdefault(name, []).append(symbol)
        self._books.clear()
        queue: asyncio.Queue[tuple[str, OrderBook]] = asyncio.Queue()
        unsupported: set[str] = set()

        async def follow(name: str, own: list[str]) -> None:
            try:
                async for book in self.venues[name].stream_order_books(own, depth=depth):
                    queue.put_nowait((name, book))
            except VenueError:
                unsupported.add(name)

        pending: set[asyncio.Task[Any]] = {
            asyncio.create_task(follow(name, own)) for name, own in feeds.items()
        }
        getter: asyncio.Task[Any] | None = None
        try:
            while pending or not queue.empty():
                while not queue.empty():
                    name, book = queue.get_nowait()
                    now = time.monotonic()
                    self._books[name, book.symbol] = book, now
                    if self._is_book_source(name, book.symbol, now):
                        yield book
                if not pending:
                    break
                getter = asyncio.create_task(queue.get())
                done, _ = await asyncio.wait({getter, *pending}, return_when=asyncio.FIRST_COMPLETED)
                if getter in done:
                    name, book = getter.result()
                    getter = None
                    now = time.monotonic()
                    self._books[name, book.symbol] = book, now
                    if self._is_book_source(name, book.symbol, now):
                        yield book
                else:
                    getter.cancel()
                for task in done:
                    if task in pending:
                        pending.discard(task)
                        task.result()
            if len(unsupported) == len(feeds):
                raise VenueError(f"{self.name} does not support L2 order-book streaming")
        finally:
            to_cancel = list(pending)
            if getter is not None and not getter.done():
                to_cancel.append(getter)
            for task in to_cancel:
                task.cancel()
            if to_cancel:
                await asyncio.gather(*to_cancel, return_exceptions=True)

    def _is_book_source(self, name: str, symbol: str, now: float) -> bool:
        """Yield a book only if it comes from the symbol's active price source or position home."""
        home = self._homes.get(symbol)
        if home is not None and home != name:
            return False
        for earlier in self._with(symbol):
            if earlier == name:
                return True
            last_tick = self._ticks.get((earlier, symbol))
            if self._streaming.get(earlier) and last_tick and now - last_tick[1] < SILENT_SECONDS:
                return False
            last_book = self._books.get((earlier, symbol))
            if last_book and now - last_book[1] < SILENT_SECONDS:
                return False
        return False

    # Trading

    async def connect(self) -> None:
        for venue in self.venues.values():
            if venue.trades:
                await venue.connect()

    async def close(self) -> None:
        for name, venue in self.venues.items():
            try:
                await venue.close()
            except Exception as error:
                logger.warning("Could not close %s: %s", name, error)

    def supports(self, order: Order) -> bool:
        return self._home(order.symbol, order).supports(order)

    def accepts(self, order: Order) -> bool:
        return self._home(order.symbol, order).accepts(order)

    def stop_order_type(self, symbol: str, side: Side) -> OrderType | None:
        return self._home(symbol).stop_order_type(symbol, side)

    def keeps_stop(self, symbol: str, quantity: float) -> bool:
        return self._home(symbol).keeps_stop(symbol, quantity)

    def expires_day_orders(self, symbol: str) -> bool:
        return self._home(symbol).expires_day_orders(symbol)

    async def account(self, symbols: Sequence[str]) -> Account:
        """All brokers together. Of a symbol, only what its own broker holds."""
        names = dict.fromkeys(n for s in symbols for n in self._brokers(s))
        own = {n: [s for s in symbols if n in self._brokers(s)] for n in names}
        found = dict(
            zip(names, await asyncio.gather(*(self.venues[n].account(own[n]) for n in names)), strict=True)
        )
        currencies = {a.currency for a in found.values()}
        if len(currencies) > 1:
            raise VenueError(f"The accounts have different currencies: {', '.join(sorted(currencies))}")
        positions = {
            s: found[n].positions.get(s, 0.0) for s in symbols for n in [self._holder(s)] if n in found
        }
        starts = [a.day_start_equity for a in found.values()]
        return Account(
            sum(a.equity for a in found.values()),
            sum(a.cash for a in found.values()),
            currencies.pop(),
            positions,
            sum(a.exposure for a in found.values()),
            sum(starts) if all(starts) else 0.0,
        )

    async def submit(self, order: Order) -> VenueOrder:
        venue = self._home(order.symbol, order)
        name = self._homes[order.symbol]
        try:
            return _mark(name, await venue.submit(order))
        except VenueError:
            raise
        except Exception:
            self._failed[name] = time.monotonic()
            raise

    async def cancel(self, order: Order, venue_order_id: str) -> None:
        name, own_id = _split(venue_order_id)
        await self.venues[name or self._homes[order.symbol]].cancel(order, own_id)

    async def find_order(self, order: Order, venue_order_id: str) -> VenueOrder | None:
        name, own_id = _split(venue_order_id)
        if name:
            found = await self.venues[name].find_order(order, own_id)
            return _mark(name, found) if found else None
        # The answer got lost. Any broker may have it, and None needs all of them to be sure.
        home = self._homes.get(order.symbol)
        names = sorted(self._brokers(order.symbol), key=lambda n: n != home)
        for name in names:
            found = await self.venues[name].find_order(order, "")
            if found:
                self._homes[order.symbol] = name
                return _mark(name, found)
        return None

    async def order_changes(self, symbols: Sequence[str]) -> AsyncIterator[str]:
        queue: asyncio.Queue[str] = asyncio.Queue()

        async def listen(name: str, own: list[str]) -> None:
            async for order_id in changes(self.venues[name], own):
                queue.put_nowait(order_id)  # it may be our id
                queue.put_nowait(f"{name}{SEPARATOR}{order_id}")  # or the venue's

        names = dict.fromkeys(n for s in symbols for n in self._brokers(s))
        tasks = [asyncio.create_task(listen(n, [s for s in symbols if n in self._brokers(s)])) for n in names]
        async for order_id in until_done(queue, tasks):
            yield order_id


def _mark(name: str, found: VenueOrder) -> VenueOrder:
    """The venue belongs to the order id, so that a restart knows where to ask."""
    if not found.venue_order_id:
        return found
    return replace(found, venue_order_id=f"{name}{SEPARATOR}{found.venue_order_id}")


def _split(marked: str) -> tuple[str, str]:
    name, separator, own_id = marked.partition(SEPARATOR)
    return (name, own_id) if separator else ("", marked)
