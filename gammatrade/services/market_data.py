"""Publishes the live prices of one venue."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence

from prometheus_client import Counter, Gauge

from gammatrade.services import bus
from gammatrade.venues.base import Venue, VenueError

logger = logging.getLogger(__name__)

TICKS = Counter("gammatrade_ticks_total", "Prices received", ["source", "symbol"])
PRICE = Gauge("gammatrade_price", "Last price", ["source", "symbol"])
DELAY = Gauge("gammatrade_tick_delay_seconds", "Age of the last price when it arrived", ["source"])
RECONNECTS = Counter("gammatrade_reconnects_total", "Lost connections to the venue", ["source"])


async def run(venue: Venue, symbols: Sequence[str], name: str) -> None:
    client = bus.connect()
    channel = bus.ticks(name)
    logger.info("Publishing %s from %s", ", ".join(symbols), name)
    delay = 1.0
    try:
        while True:
            try:
                async for tick in venue.stream(symbols):
                    delay = 1.0
                    await client.publish(channel, bus.tick_to_pb(tick))
                    TICKS.labels(name, tick.symbol).inc()
                    PRICE.labels(name, tick.symbol).set(tick.price)
                    DELAY.labels(name).set(max(0.0, (bus.now_ms() - tick.timestamp_ms) / 1000))
            except VenueError:
                raise
            except Exception as error:
                logger.warning(
                    "Lost %s, trying again in %.0fs: %s", name, delay, error or type(error).__name__
                )
            RECONNECTS.labels(name).inc()
            await client.publish(channel, b"")  # tells the others to load what they miss
            await asyncio.sleep(delay)
            delay = min(2 * delay, 60.0)
    finally:
        await venue.close()
        await client.aclose()
