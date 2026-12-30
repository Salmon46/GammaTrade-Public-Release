"""Messages between the services: the Redis keys they use, and conversions."""

from __future__ import annotations

import os
import time
from collections.abc import AsyncIterator
from typing import Any

import redis.asyncio as redis

from gammatrade.core.models import DataEvent, Order, OrderStatus, OrderType, Side, Tick, TimeInForce
from gammatrade.services import messages_pb2 as pb
from gammatrade.venues.base import Account, VenueOrder

ORDERS = "gt:orders"  # stream: strategies -> router
UPDATES = "gt:updates"  # stream: router and execution services -> everyone
HALT = "gt:halt"  # reason why the router refuses new positions
RESUME = "gt:resume"  # tells the router to forget the limits that were hit

MAX_ORDER_AGE_MS = 15_000
ORDER_LIFETIME_S = 7 * 86_400


def venue_orders(venue: str) -> str:
    """Stream: router -> execution service."""
    return f"{ORDERS}:{venue}"


def ticks(source: str) -> str:
    """Pub/Sub channel for live market data ticks from an M-Adapter."""
    return f"gt:ticks:{source}"


def external(source: str) -> str:
    """Pub/Sub channel for live external/alternative data events from an O-Adapter."""
    return f"gt:external:{source}"


def account_key(venue: str) -> str:
    return f"gt:account:{venue}"


def order_key(client_order_id: str) -> str:
    """The latest update of an order."""
    return f"gt:order:{client_order_id}"


def connect() -> Any:  # its type hints cover both the sync and the async client
    return redis.Redis(
        host=os.getenv("REDIS_HOST", "localhost"),
        port=int(os.getenv("REDIS_PORT", "6379")),
        socket_connect_timeout=5,
        health_check_interval=30,
    )


def now_ms() -> int:
    return int(time.time() * 1000)


async def read_group(client: Any, stream: str, group: str) -> AsyncIterator[tuple[bytes, bytes]]:
    """Entries of a stream as (id, data). Ones that were never acknowledged come again."""
    try:
        await client.xgroup_create(stream, group, id="$", mkstream=True)
    except redis.ResponseError as error:
        if "BUSYGROUP" not in str(error):
            raise
    last = "0"  # first what an earlier run didn't finish
    while True:
        found = await client.xreadgroup(group, "1", {stream: last}, count=500, block=1000)
        entries = found[0][1] if found else []
        if last != ">" and not entries:
            last = ">"
        for entry_id, fields in entries:
            yield entry_id, fields.get(b"data", b"")
            if last != ">":
                last = entry_id


def tick_to_pb(tick: Tick) -> bytes:
    return pb.Tick(
        symbol=tick.symbol,
        price=tick.price,
        timestamp_ms=tick.timestamp_ms,
        bid=tick.bid,
        ask=tick.ask,
        volume=tick.volume,
    ).SerializeToString()


def tick_from_pb(data: bytes) -> Tick:
    t = pb.Tick.FromString(data)
    return Tick(t.symbol, t.price, t.timestamp_ms, t.bid, t.ask, t.volume)


def external_to_pb(event: DataEvent) -> bytes:
    numeric: dict[str, float] = {}
    tags: dict[str, str] = {}
    for key, value in event.values.items():
        if isinstance(value, bool):
            numeric[key] = 1.0 if value else 0.0
        elif isinstance(value, int | float):
            numeric[key] = float(value)
        elif value is not None:
            tags[key] = str(value)
    return pb.ExternalData(
        source=event.source,
        timestamp_ms=event.timestamp_ms,
        values=numeric,
        tags=tags,
    ).SerializeToString()


def external_from_pb(data: bytes) -> DataEvent:
    msg = pb.ExternalData.FromString(data)
    combined: dict[str, Any] = dict(msg.values)
    combined.update(msg.tags)
    return DataEvent(msg.source, msg.timestamp_ms, combined)


def order_from_pb(request: pb.OrderRequest) -> Order:
    return Order(
        client_order_id=request.client_order_id,
        symbol=request.symbol,
        side=Side(request.side),
        quantity=request.quantity,
        type=OrderType(request.type),
        time_in_force=TimeInForce(request.time_in_force),
        limit_price=request.limit_price,
        stop_price=request.stop_price,
        reduce_only=request.reduce_only,
        post_only=request.post_only,
        created_ms=request.created_ms,
    )


def update_to_venue_order(update: pb.OrderUpdate) -> VenueOrder:
    return VenueOrder(
        update.client_order_id,
        update.venue_order_id,
        OrderStatus(update.status),
        update.filled_quantity,
        update.average_price,
        update.commission,
        update.fee_quantity,
        update.message,
    )


def account_from_pb(data: bytes) -> tuple[Account, int]:
    """The account, and when it was read."""
    a = pb.Account.FromString(data)
    account = Account(
        a.equity,
        a.cash,
        a.currency,
        dict(a.positions),
        exposure=a.exposure,
        day_start_equity=a.day_start_equity,
    )
    return account, a.timestamp_ms
