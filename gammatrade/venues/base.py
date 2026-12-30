"""What GammaTrade needs from an exchange, broker or data provider."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from typing import Any, ClassVar, TypeVar

from gammatrade.adapters.base import ExecutionAdapter, MarketAdapter
from gammatrade.core.models import Bar, Order, OrderBook, OrderStatus, OrderType, Side, Tick

logger = logging.getLogger("gammatrade.venues")

Item = TypeVar("Item")


class VenueError(Exception):
    """The venue refused something, or the settings for it are wrong. Trying again won't help."""


@dataclass(frozen=True, slots=True)
class VenueOrder:
    """What a venue says about an order. All amounts are totals for the order."""

    client_order_id: str
    venue_order_id: str
    status: OrderStatus
    filled_quantity: float = 0.0
    average_price: float = 0.0
    commission: float = 0.0  # in the quote currency
    fee_quantity: float = 0.0  # coins that were kept out of a purchase as the fee
    message: str = ""


@dataclass(frozen=True, slots=True)
class Account:
    equity: float
    cash: float
    currency: str = "USD"
    positions: dict[str, float] = field(default_factory=dict)  # symbol -> quantity
    exposure: float = 0.0  # value of all positions, short ones counted as positive
    day_start_equity: float = 0.0  # 0 if the venue doesn't say


class Venue(MarketAdapter, ExecutionAdapter):
    """An exchange, broker or data provider: a `MarketAdapter` and an `ExecutionAdapter` in one.

    Data-only providers only need to implement ``fetch_bars`` (and optionally ``stream``).
    Execution venues additionally set ``trades = True`` and implement account and order lifecycle methods.
    Transient connection failures should raise any exception other than `VenueError` to trigger
    automatic reconnection.
    """

    name: ClassVar[str] = ""
    trades: ClassVar[bool] = False  # whether orders can be placed
    reports_balances: ClassVar[bool] = True  # whether account() returns broker-reported balances/positions

    # Market data

    def adjusts(self, symbol: str) -> bool:
        """Whether past prices change later, because they are adjusted for splits or dividends."""
        return False

    def history_ms(self, timeframe: str) -> int | None:
        """How far back bars go, if the venue only keeps recent ones."""
        return None

    def fetch_bars(self, symbol: str, timeframe: str, start_ms: int, end_ms: int) -> Sequence[Bar]:
        """Complete bars that closed after ``start_ms`` and up to ``end_ms``, oldest first."""
        raise VenueError(f"{self.name} has no historical bars")

    async def stream(self, symbols: Sequence[str]) -> AsyncIterator[Tick]:
        """Trades as they happen, until the connection breaks."""
        raise VenueError(f"{self.name} has no live prices")
        yield  # makes this a generator

    async def stream_order_books(self, symbols: Sequence[str], depth: int = 20) -> AsyncIterator[OrderBook]:
        """Level-2 aggregated order-book snapshots as they update."""
        raise VenueError(f"{self.name} has no live L2 order-book stream")
        yield  # makes this a generator

    # Trading

    async def connect(self) -> None:
        """Log in, and raise VenueError if that isn't possible."""

    async def close(self) -> None:
        """Close all connections."""

    def supports(self, order: Order) -> bool:
        """Whether the venue has this type of order. Stop orders it lacks are watched locally."""
        return order.type in (OrderType.MARKET, OrderType.LIMIT)

    def stop_order_type(self, symbol: str, side: Side) -> OrderType | None:
        """The type of order that can wait at the venue as a stop loss: STOP, STOP_LIMIT or None.

        ``side`` is that of the stop loss, so SELL for a long position. Only return a type if
        `find_order` and `cancel` work for such an order.
        """
        return None

    def keeps_stop(self, symbol: str, quantity: float) -> bool:
        """Whether a stop loss waits at the venue for as long as it takes, and not only today."""
        return True

    def expires_day_orders(self, symbol: str) -> bool:
        """Whether the venue ends DAY orders itself. If not, the session cancels them at 00:00 UTC."""
        return False

    def accepts(self, order: Order) -> bool:
        """Whether `submit` can take this order."""
        is_stop_loss = order.reduce_only and order.type is self.stop_order_type(order.symbol, order.side)
        return is_stop_loss or self.supports(order)

    async def account(self, symbols: Sequence[str]) -> Account:
        raise VenueError(f"{self.name} can't trade")

    async def submit(self, order: Order) -> VenueOrder:
        """Send an order. A refusal is a REJECTED VenueOrder, not an exception.

        An exception means nobody knows whether the order arrived, and the caller will look for it.
        """
        raise VenueError(f"{self.name} can't trade")

    async def cancel(self, order: Order, venue_order_id: str) -> None:
        raise VenueError(f"{self.name} can't trade")

    async def find_order(self, order: Order, venue_order_id: str) -> VenueOrder | None:
        """The current state of an order, or None if the venue has never seen it.

        ``venue_order_id`` is empty if the answer to `submit` was lost. None has to be certain, because
        the order then counts as never placed. Raise an exception if the venue can't tell.
        """
        raise VenueError(f"{self.name} can't trade")

    async def order_changes(self, symbols: Sequence[str]) -> AsyncIterator[str]:
        """The id of an order, ours or the venue's, each time something happens to it.

        Only makes things faster: the caller then asks `find_order`, and also asks now and then
        without being told. Raise VenueError if the venue has no such stream.
        """
        raise VenueError(f"{self.name} doesn't announce changes to orders")
        yield  # makes this a generator

    # Only for venues that are made of others

    def feed(self, symbol: str) -> Venue:
        """The venue that bars of a symbol really come from."""
        return self

    def released(self, symbol: str) -> None:
        """The session holds nothing in this symbol now, and has no orders for it."""

    def save_state(self) -> Any:
        """What to remember for the next start, as something that JSON can hold."""
        return None

    def load_state(self, state: Any) -> None:
        """Get back what `save_state` returned."""

    def describe(self) -> str:
        """Which account this trades on, for people to check."""
        return self.name


def split_pair(symbol: str) -> tuple[str, str] | None:
    """("BTC", "USD") for a pair such as BTC/USD or BTC/USDT:USDT, None for a stock."""
    match = re.fullmatch(r"([^/:]+)/([^/:]+)(?::.+)?", symbol)
    return (match[1], match[2]) if match else None


def rejected(order: Order, message: str) -> VenueOrder:
    return VenueOrder(order.client_order_id, "", OrderStatus.REJECTED, message=message)


async def in_thread(function, *args, **kwargs):
    """Run a blocking client library call without stopping everything else."""
    return await asyncio.to_thread(function, *args, **kwargs)


async def until_done(queue: asyncio.Queue[Item], tasks: Sequence[asyncio.Task[None]]) -> AsyncIterator[Item]:
    """What the tasks put in the queue, until one of them ends or fails."""
    getter: asyncio.Task[Item] | None = None
    try:
        while True:
            getter = asyncio.create_task(queue.get())
            done, _ = await asyncio.wait({getter, *tasks}, return_when=asyncio.FIRST_COMPLETED)
            if getter in done:
                item = getter.result()
                getter = None
                yield item
                continue
            getter.cancel()
            for task in done:
                task.result()  # type: ignore[func-returns-value]
            raise ConnectionError("the connection was closed")
    finally:
        to_cancel: list[asyncio.Task[Any]] = list(tasks)
        if getter is not None and not getter.done():
            to_cancel.append(getter)
        for task in to_cancel:
            task.cancel()
        await asyncio.gather(*to_cancel, return_exceptions=True)


async def changes(venue: Venue, symbols: Sequence[str]) -> AsyncIterator[str]:
    """`Venue.order_changes` that connects again by itself, and waits forever if there is no such stream."""
    delay = 1.0
    while True:
        try:
            async for order_id in venue.order_changes(symbols):
                delay = 1.0
                yield order_id
        except VenueError as error:
            logger.debug("%s", error)
            await asyncio.Event().wait()
        except Exception as error:
            logger.debug("Lost the order stream of %s: %s", venue.name, error)
        await asyncio.sleep(delay)
        delay = min(2 * delay, 60.0)
