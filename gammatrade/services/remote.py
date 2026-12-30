"""What a strategy service sees of the others: prices and a venue, both behind Redis."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Sequence

from gammatrade.adapters.base import ExternalAdapter
from gammatrade.core.models import Bar, DataEvent, Order, OrderStatus, OrderType, Side, Tick
from gammatrade.services import bus
from gammatrade.services import messages_pb2 as pb
from gammatrade.venues import create_venue
from gammatrade.venues.base import Account, Venue, VenueError, VenueOrder


class RemotePrices(Venue):
    """Ticks from a market data service. Past bars come straight from the source."""

    def __init__(self, source: str) -> None:
        self.name = source  # type: ignore[misc]
        self._source = create_venue(source)
        self._redis = bus.connect()

    def fetch_bars(self, symbol: str, timeframe: str, start_ms: int, end_ms: int) -> Sequence[Bar]:
        return self._source.fetch_bars(symbol, timeframe, start_ms, end_ms)

    async def stream(self, symbols: Sequence[str]) -> AsyncIterator[Tick]:
        async with self._redis.pubsub(ignore_subscribe_messages=True) as channel:
            await channel.subscribe(bus.ticks(self.name))
            async for message in channel.listen():
                if not message["data"]:
                    raise ConnectionError(f"the connection to {self.name} broke")
                tick = bus.tick_from_pb(message["data"])
                if tick.symbol in symbols:
                    yield tick
        raise ConnectionError("Redis closed the price channel")

    async def close(self) -> None:
        await self._source.close()
        await self._redis.aclose()


class RemoteExternalAdapter(ExternalAdapter):
    """Consumes normalized `DataEvent` messages from a distributed O-Adapter over Redis."""

    def __init__(self, source: str) -> None:
        super().__init__()
        self.name = source  # type: ignore[misc]
        self._redis = bus.connect()

    async def stream(self) -> AsyncIterator[DataEvent]:
        async with self._redis.pubsub(ignore_subscribe_messages=True) as channel:
            await channel.subscribe(bus.external(self.name))
            async for message in channel.listen():
                payload = message.get("data")
                if payload:
                    yield bus.external_from_pb(payload)
        raise ConnectionError(f"Redis closed external data channel for {self.name}")

    async def close(self) -> None:
        await self._redis.aclose()


class RemoteVenue(Venue):
    """Sends orders to the router, which passes them to the venue's execution service.

    ``venue`` is its name, with ``-real`` at the end for a real account.
    """

    trades = True

    def __init__(self, venue: str, strategy: str) -> None:
        self.name = venue  # type: ignore[misc]
        self.strategy = strategy
        self._redis = bus.connect()
        self._waiting: dict[str, asyncio.Future[VenueOrder]] = {}
        self._listener: asyncio.Task[None] | None = None
        self._last_prices: dict[str, float] = {}
        self._changes: asyncio.Queue[str] = asyncio.Queue()
        self._local: Venue | None = None  # only to know what the venue can do

    async def connect(self) -> None:
        self._listener = asyncio.create_task(self._listen())

    async def close(self) -> None:
        if self._listener:
            self._listener.cancel()
            await asyncio.gather(self._listener, return_exceptions=True)
        await self._redis.aclose()

    def note_price(self, tick: Tick) -> None:
        """Remember a price, which the router needs to value market orders."""
        self._last_prices[tick.symbol] = tick.price

    async def _listen(self) -> None:
        last = "$"
        while True:
            try:
                for _, entries in await self._redis.xread({bus.UPDATES: last}, count=500, block=1000):
                    for entry_id, fields in entries:
                        last = entry_id
                        update = pb.OrderUpdate.FromString(fields[b"data"])
                        if update.strategy == self.strategy:
                            self._changes.put_nowait(update.client_order_id)
                        future = self._waiting.pop(update.client_order_id, None)
                        if future and not future.done():
                            future.set_result(bus.update_to_venue_order(update))
            except (OSError, bus.redis.RedisError):
                await asyncio.sleep(1)

    def _what_it_can_do(self) -> Venue | None:
        """The venue itself, for questions that need no connection. None for the simulated account."""
        if self._local is None and self.name != "paper":
            self._local = create_venue(self.name.removesuffix("-real"))
        return self._local

    def stop_order_type(self, symbol: str, side: Side) -> OrderType | None:
        venue = self._what_it_can_do()
        return venue.stop_order_type(symbol, side) if venue else OrderType.STOP

    def keeps_stop(self, symbol: str, quantity: float) -> bool:
        venue = self._what_it_can_do()
        return venue.keeps_stop(symbol, quantity) if venue else True

    def expires_day_orders(self, symbol: str) -> bool:
        venue = self._what_it_can_do()
        return venue.expires_day_orders(symbol) if venue else True

    async def account(self, symbols: Sequence[str]) -> Account:
        for _ in range(60):  # the services start in any order
            with contextlib.suppress(OSError, bus.redis.RedisError):
                data = await self._redis.get(bus.account_key(self.name))
                if data:
                    account, read_ms = bus.account_from_pb(data)
                    if bus.now_ms() - read_ms < 60_000:
                        return account
            await asyncio.sleep(1)
        raise VenueError(f"No execution service is running for {self.name}")

    async def submit(self, order: Order) -> VenueOrder:
        future: asyncio.Future[VenueOrder] = asyncio.get_running_loop().create_future()
        self._waiting[order.client_order_id] = future
        try:
            await self._send(order, pb.OrderRequest.NEW)
            return await asyncio.wait_for(future, 10)
        finally:
            self._waiting.pop(order.client_order_id, None)

    async def order_changes(self, symbols: Sequence[str]) -> AsyncIterator[str]:
        while True:
            yield await self._changes.get()

    async def cancel(self, order: Order, venue_order_id: str) -> None:
        await self._send(order, pb.OrderRequest.CANCEL)

    async def find_order(self, order: Order, venue_order_id: str) -> VenueOrder | None:
        data = await self._redis.get(bus.order_key(order.client_order_id))
        if data is None:
            return None
        found = bus.update_to_venue_order(pb.OrderUpdate.FromString(data))
        return (
            found
            if found.status is not OrderStatus.PENDING
            else VenueOrder(found.client_order_id, "", OrderStatus.SUBMITTED)
        )

    async def _send(self, order: Order, action: pb.OrderRequest.Action) -> None:
        request = pb.OrderRequest(
            action=action,
            client_order_id=order.client_order_id,
            strategy=self.strategy,
            venue=self.name,
            symbol=order.symbol,
            side=order.side,
            type=order.type,
            time_in_force=order.time_in_force,
            quantity=order.quantity,
            limit_price=order.limit_price,
            stop_price=order.stop_price,
            reduce_only=order.reduce_only or order.is_exit,
            post_only=order.post_only,
            created_ms=order.created_ms,
            sent_ms=bus.now_ms(),
            reference_price=self._last_prices.get(order.symbol, 0.0),
        )
        await self._redis.xadd(bus.ORDERS, {"data": request.SerializeToString()}, maxlen=100_000)

    def describe(self) -> str:
        return f"{self.name} through the order router"
