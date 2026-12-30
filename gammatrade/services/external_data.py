"""Publishes normalized external/alternative data events from an O-Adapter onto Redis."""

from __future__ import annotations

import asyncio
import logging

from prometheus_client import Counter

from gammatrade.adapters.base import ExternalAdapter
from gammatrade.services import bus

logger = logging.getLogger(__name__)

EVENTS = Counter("gammatrade_external_events_total", "External data events published", ["source"])
ERRORS = Counter("gammatrade_external_errors_total", "External adapter errors", ["source"])


async def run(adapter: ExternalAdapter, channel_name: str = "") -> None:
    """Stream events from ``adapter`` and publish Protobuf ``ExternalData`` messages to Redis."""
    client = bus.connect()
    source_name = channel_name or adapter.name or type(adapter).__name__.lower()
    channel = bus.external(source_name)
    logger.info("Publishing external data from %s on %s", source_name, channel)
    delay = 1.0
    try:
        while True:
            try:
                async for event in adapter.stream():
                    delay = 1.0
                    await client.publish(channel, bus.external_to_pb(event))
                    EVENTS.labels(source_name).inc()
            except asyncio.CancelledError:
                raise
            except Exception as error:
                ERRORS.labels(source_name).inc()
                logger.warning(
                    "External adapter %s failed, retrying in %.0fs: %s",
                    source_name,
                    delay,
                    error or type(error).__name__,
                )
            await asyncio.sleep(delay)
            delay = min(2 * delay, 60.0)
    finally:
        await adapter.close()
        await client.aclose()
