"""Places orders at one venue, and tells the other services what becomes of them.

Every order survives a restart at any moment. Its state is in Redis before it goes to the venue,
and an order whose fate is unknown is looked up there by its client order id.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass

from prometheus_client import Counter, Gauge, Histogram

from gammatrade.core.models import Order, OrderStatus
from gammatrade.services import bus
from gammatrade.services import messages_pb2 as pb
from gammatrade.venues.base import Venue, VenueError, VenueOrder, changes

logger = logging.getLogger(__name__)

ORDERS = Counter("gammatrade_orders_total", "Orders by final status", ["venue", "status"])
LATENCY = Histogram(
    "gammatrade_order_seconds",
    "Time from the strategy's decision to the venue's answer",
    ["venue"],
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
)
EQUITY = Gauge("gammatrade_account_equity", "Value of the account", ["venue"])
CASH = Gauge("gammatrade_account_cash", "Cash in the account", ["venue"])
POSITION = Gauge("gammatrade_account_position", "Quantity held", ["venue", "symbol"])

LOST_ORDER_S = 30.0
ACCOUNT_INTERVAL_S = 10.0


@dataclass
class OpenOrder:
    request: pb.OrderRequest
    order: Order
    last: VenueOrder
    since: float  # monotonic time


class ExecutionService:
    def __init__(self, venue: Venue, symbols: Sequence[str], name: str = "") -> None:
        self.venue = venue
        self.name = name or venue.name  # apart for a test account and a real one
        self._booking = asyncio.Lock()
        LATENCY.labels(self.name)  # from zero, so that the first order counts
        self.symbols = list(symbols)
        self._redis = bus.connect()
        self._open: dict[str, OpenOrder] = {}
        self._recent: dict[str, OpenOrder] = {}
        self._open_key = f"gt:open:{self.name}"

    async def run(self) -> None:
        await self.venue.connect()
        logger.info("Trading on %s", self.venue.describe())
        await self._publish_account()
        await self._recover()
        tasks = [
            asyncio.create_task(work)
            for work in (
                self._read_orders(),
                self._follow_orders(),
                self._hear_changes(),
                self._follow_account(),
            )
        ]
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self.venue.close()
            await self._redis.aclose()

    async def _recover(self) -> None:
        for data in (await self._redis.hgetall(self._open_key)).values():
            request = pb.OrderRequest.FromString(data)
            state = await self._redis.get(bus.order_key(request.client_order_id))
            last = bus.update_to_venue_order(pb.OrderUpdate.FromString(state)) if state else _pending(request)
            self._open[request.client_order_id] = OpenOrder(
                request, bus.order_from_pb(request), last, time.monotonic()
            )
        if self._open:
            logger.info("Following %d orders of an earlier run", len(self._open))

    async def _read_orders(self) -> None:
        stream = bus.venue_orders(self.name)
        async for entry_id, data in bus.read_group(self._redis, stream, "execution"):
            request = pb.OrderRequest.FromString(data)
            if request.action == pb.OrderRequest.CANCEL:
                await self._cancel(request)
            else:
                await self._submit(request)
            await self._redis.xack(stream, "execution", entry_id)

    async def _submit(self, request: pb.OrderRequest) -> None:
        key = request.client_order_id
        # Only the first one gets through, however often the message arrives
        if await self._redis.exists(bus.order_key(key)):
            return
        if bus.now_ms() - request.sent_ms > bus.MAX_ORDER_AGE_MS:
            await self._publish(request, _refused(request, "the order is too old"))
            return
        order = bus.order_from_pb(request)
        # Both or none. An order that is known but not followed would never end.
        async with self._redis.pipeline(transaction=True) as pipe:
            pending = self._to_update(request, _pending(request)).SerializeToString()
            pipe.set(bus.order_key(key), pending, ex=bus.ORDER_LIFETIME_S)
            pipe.hset(self._open_key, key, request.SerializeToString())
            await pipe.execute()
        self._open[key] = OpenOrder(request, order, _pending(request), time.monotonic())
        try:
            if not self.venue.accepts(order):
                reason = (
                    f"{self.name} does not support post_only orders"
                    if order.post_only
                    else f"{self.name} has no {order.type.name.lower()} orders"
                )
                answer = _refused(request, reason)
            else:
                answer = await self.venue.submit(order)
        except VenueError as error:
            answer = _refused(request, str(error))
        except Exception as error:
            # It may have arrived. _follow_orders() finds out.
            logger.warning("No answer to an order for %s: %s", order.symbol, error or type(error).__name__)
            return
        LATENCY.labels(self.name).observe(max(0.0, (bus.now_ms() - request.sent_ms) / 1000))
        await self._book(key, answer)

    async def _cancel(self, request: pb.OrderRequest) -> None:
        found = self._open.get(request.client_order_id)
        if found is None:
            return  # done, or never arrived
        try:
            await self.venue.cancel(found.order, found.last.venue_order_id)
            answer = await self.venue.find_order(found.order, found.last.venue_order_id)
            if answer is not None:
                await self._book(request.client_order_id, answer)
        except Exception as error:
            logger.warning("Could not cancel an order for %s: %s", request.symbol, error)

    async def _follow_orders(self) -> None:
        checked: dict[str, float] = {}
        while True:
            await asyncio.sleep(0.25)
            for key, found in list(self._open.items()):
                now = time.monotonic()
                age = now - found.since
                if now - checked.get(key, found.since) < (1.0 if age < 60 else 5.0):
                    continue
                checked[key] = now
                await self._check(key, found)
            checked = {k: v for k, v in checked.items() if k in self._open}

    async def _hear_changes(self) -> None:
        async for changed in changes(self.venue, self.symbols):
            for key, found in list(self._open.items()):
                if changed in (key, found.last.venue_order_id):
                    await self._check(key, found)
            for key, found in list(self._recent.items()):
                if changed in (key, found.last.venue_order_id) and key not in self._open:
                    await self._check(key, found)

    async def _check(self, key: str, found: OpenOrder) -> None:
        try:
            answer = await self.venue.find_order(found.order, found.last.venue_order_id)
        except Exception as error:
            logger.debug("Could not check %s: %s", key, error)
            return
        if answer is not None:
            await self._book(key, answer)
        elif not found.last.venue_order_id and time.monotonic() - found.since > LOST_ORDER_S:
            await self._book(key, _refused(found.request, "the order never reached the venue"))

    async def _book(self, key: str, answer: VenueOrder) -> None:
        # One at a time, or an old partial fill could be published after the last one
        async with self._booking:
            found = self._open.get(key) or self._recent.get(key)
            if found is None or answer == found.last:
                return
            is_bust = answer.filled_quantity < found.last.filled_quantity and (
                "trade bust" in answer.message.lower() or self.venue.name == "fix44"
            )
            if answer.filled_quantity < found.last.filled_quantity and not is_bust:
                return
            if answer.filled_quantity != found.last.filled_quantity:
                # First the account, so that the router knows about the position before the strategy
                # can react to the fill or trade cancellation
                await self._publish_account()
            await self._publish(found.request, answer)
            found.last = answer
            if answer.status.is_final:
                self._open.pop(key, None)
                self._recent[key] = found
                if len(self._recent) > 500:
                    self._recent.pop(next(iter(self._recent)))
            elif key not in self._open:
                self._open[key] = found
                await self._redis.hset(self._open_key, key, found.request.SerializeToString())

    async def _publish(self, request: pb.OrderRequest, answer: VenueOrder) -> None:
        data = self._to_update(request, answer).SerializeToString()
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.set(bus.order_key(request.client_order_id), data, ex=bus.ORDER_LIFETIME_S)
            pipe.xadd(bus.UPDATES, {"data": data}, maxlen=100_000)
            if answer.status.is_final:
                pipe.hdel(self._open_key, request.client_order_id)
            await pipe.execute()
        if answer.status.is_final:
            ORDERS.labels(self.name, answer.status.name.lower()).inc()
        logger.info(
            "%s %s for %s: %s %.8g of %.8g %s",
            "BUY" if request.side == 1 else "SELL",
            request.symbol,
            request.strategy,
            answer.status.name.lower(),
            answer.filled_quantity,
            request.quantity,
            answer.message,
        )

    async def _follow_account(self) -> None:
        while True:
            await asyncio.sleep(ACCOUNT_INTERVAL_S)
            await self._publish_account()

    async def _publish_account(self) -> None:
        try:
            account = await self.venue.account(self.symbols)
        except VenueError:
            raise
        except Exception as error:
            # The old one expires, and then the router stops sending orders
            logger.warning("Could not read the account: %s", error or type(error).__name__)
            return
        day_start = account.day_start_equity or await self._day_start(account.equity)
        message = pb.Account(
            venue=self.name,
            equity=account.equity,
            cash=account.cash,
            currency=account.currency,
            exposure=account.exposure,
            day_start_equity=day_start,
            positions=account.positions,
            timestamp_ms=bus.now_ms(),
        )
        await self._redis.set(bus.account_key(self.name), message.SerializeToString())
        EQUITY.labels(self.name).set(account.equity)
        CASH.labels(self.name).set(account.cash)
        for symbol in {*self.symbols, *account.positions}:
            POSITION.labels(self.name, symbol).set(account.positions.get(symbol, 0.0))

    async def _day_start(self, equity: float) -> float:
        """The first equity seen today (UTC), for venues that don't say."""
        key = f"gt:day_start:{self.name}:{bus.now_ms() // 86_400_000}"
        await self._redis.set(key, equity, nx=True, ex=2 * 86_400)
        return float(await self._redis.get(key) or equity)

    def _to_update(self, request: pb.OrderRequest, answer: VenueOrder) -> pb.OrderUpdate:
        return pb.OrderUpdate(
            client_order_id=request.client_order_id,
            strategy=request.strategy,
            venue=self.name,
            symbol=request.symbol,
            side=request.side,
            status=answer.status,
            quantity=request.quantity,
            filled_quantity=answer.filled_quantity,
            average_price=answer.average_price,
            commission=answer.commission,
            fee_quantity=answer.fee_quantity,
            venue_order_id=answer.venue_order_id,
            message=answer.message,
            timestamp_ms=bus.now_ms(),
        )


def _pending(request: pb.OrderRequest) -> VenueOrder:
    return VenueOrder(request.client_order_id, "", OrderStatus.PENDING)


def _refused(request: pb.OrderRequest, message: str) -> VenueOrder:
    return VenueOrder(request.client_order_id, "", OrderStatus.REJECTED, message=message)
