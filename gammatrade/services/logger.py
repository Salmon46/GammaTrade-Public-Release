"""Writes prices, orders and account values to TimescaleDB."""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import UTC, datetime
from typing import Any

import asyncpg

from gammatrade.core.models import OrderStatus
from gammatrade.services import bus
from gammatrade.services import messages_pb2 as pb

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE EXTENSION IF NOT EXISTS timescaledb;
CREATE TABLE IF NOT EXISTS ticks (
    time TIMESTAMPTZ NOT NULL, source TEXT NOT NULL, symbol TEXT NOT NULL,
    price DOUBLE PRECISION NOT NULL, volume DOUBLE PRECISION NOT NULL
);
CREATE TABLE IF NOT EXISTS orders (
    client_order_id TEXT PRIMARY KEY, time TIMESTAMPTZ NOT NULL, strategy TEXT, venue TEXT, symbol TEXT,
    side TEXT, status TEXT, quantity DOUBLE PRECISION, filled_quantity DOUBLE PRECISION,
    average_price DOUBLE PRECISION, commission DOUBLE PRECISION, venue_order_id TEXT, message TEXT
);
CREATE TABLE IF NOT EXISTS accounts (
    time TIMESTAMPTZ NOT NULL, venue TEXT NOT NULL, equity DOUBLE PRECISION, cash DOUBLE PRECISION
);
SELECT create_hypertable('ticks', 'time', if_not_exists => TRUE);
SELECT create_hypertable('accounts', 'time', if_not_exists => TRUE);
SELECT add_retention_policy('ticks', INTERVAL '30 days', if_not_exists => TRUE);
CREATE INDEX IF NOT EXISTS orders_time ON orders (time DESC);
"""

UPSERT = """
INSERT INTO orders VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13)
ON CONFLICT (client_order_id) DO UPDATE SET
    time = EXCLUDED.time, status = EXCLUDED.status, filled_quantity = EXCLUDED.filled_quantity,
    average_price = EXCLUDED.average_price, commission = EXCLUDED.commission,
    venue_order_id = EXCLUDED.venue_order_id, message = EXCLUDED.message
WHERE orders.time <= EXCLUDED.time
"""


async def run() -> None:
    client = bus.connect()
    pool = await _open_database()
    logger.info("Writing to the database")
    tasks = [
        asyncio.create_task(work)
        for work in (_ticks(client, pool), _orders(client, pool), _accounts(client, pool))
    ]
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await pool.close()
        await client.aclose()


async def _open_database() -> asyncpg.Pool:
    for attempt in range(30):  # it takes a while to start the first time
        try:
            pool = await asyncpg.create_pool(
                host=os.getenv("POSTGRES_HOST", "localhost"),
                port=int(os.getenv("POSTGRES_PORT", "5432")),
                database=os.getenv("POSTGRES_DB", "gammatrade"),
                user=os.getenv("POSTGRES_USER", "gammatrade"),
                password=os.getenv("POSTGRES_PASSWORD", "gammatrade"),
                min_size=1,
                max_size=4,
            )
            await pool.execute(SCHEMA)
            return pool
        except (OSError, asyncpg.PostgresError):
            if attempt == 29:
                raise
            await asyncio.sleep(2)
    raise AssertionError


async def _ticks(client: Any, pool: asyncpg.Pool) -> None:
    waiting: list[tuple[datetime, str, str, float, float]] = []

    async def write() -> None:
        nonlocal waiting
        while True:
            await asyncio.sleep(1)
            if waiting:
                rows, waiting = waiting, []
                await pool.copy_records_to_table("ticks", records=rows)

    writer = asyncio.create_task(write())
    try:
        async with client.pubsub(ignore_subscribe_messages=True) as channel:
            await channel.psubscribe(bus.ticks("*"))
            async for message in channel.listen():
                if writer.done():
                    writer.result()  # raises what went wrong
                if not message["data"]:
                    continue  # the prices were interrupted
                tick = bus.tick_from_pb(message["data"])
                source = message["channel"].decode().rpartition(":")[2]
                waiting.append((_time(tick.timestamp_ms), source, tick.symbol, tick.price, tick.volume))
    finally:
        writer.cancel()


async def _orders(client: Any, pool: asyncpg.Pool) -> None:
    async for entry_id, data in bus.read_group(client, bus.UPDATES, "logger"):
        u = pb.OrderUpdate.FromString(data)
        await pool.execute(
            UPSERT, u.client_order_id, _time(u.timestamp_ms), u.strategy, u.venue, u.symbol,
            "BUY" if u.side == 1 else "SELL", OrderStatus(u.status).name, u.quantity, u.filled_quantity,
            u.average_price, u.commission, u.venue_order_id, u.message,
        )  # fmt: skip
        await client.xack(bus.UPDATES, "logger", entry_id)


async def _accounts(client: Any, pool: asyncpg.Pool) -> None:
    while True:
        async for key in client.scan_iter(bus.account_key("*")):
            data = await client.get(key)
            if data:
                a = pb.Account.FromString(data)
                if bus.now_ms() - a.timestamp_ms < 60_000:
                    await pool.execute(
                        "INSERT INTO accounts VALUES ($1, $2, $3, $4)",
                        _time(a.timestamp_ms),
                        a.venue,
                        a.equity,
                        a.cash,
                    )
        await asyncio.sleep(10)


def _time(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, UTC)
