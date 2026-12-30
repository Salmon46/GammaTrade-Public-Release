"""Base classes for market data, external data, and execution adapters."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from typing import Any, ClassVar

from gammatrade.core.models import Bar, DataEvent, Order, OrderType, Side, Tick
from gammatrade.plugins import Configurable


class MarketAdapter:
    """Source of historical bars and live trade or quote ticks."""

    name: ClassVar[str] = ""

    def adjusts(self, symbol: str) -> bool:
        """Whether old bars change after splits or dividends."""
        return False

    def history_ms(self, timeframe: str) -> int | None:
        """How far back past bars go, in milliseconds, or None if there is no limit."""
        return None

    def fetch_bars(self, symbol: str, timeframe: str, start_ms: int, end_ms: int) -> Sequence[Bar]:
        """Completed bars closing in ``(start_ms, end_ms]``, oldest first."""
        raise NotImplementedError

    async def stream(self, symbols: Sequence[str]) -> AsyncIterator[Tick]:
        """Live ticks for ``symbols`` until closed or disconnected."""
        raise NotImplementedError
        yield  # pragma: no cover

    async def close(self) -> None:
        """Close open connections or files."""


class ExternalAdapter(Configurable):
    """Non-price data feed (weather, macro series, sentiment, or custom CSV/JSONL).

    Implement ``fetch()`` to poll every ``interval`` seconds, or override ``stream()`` for a push
    feed. Override ``fetch_events()`` to replay historical observations in backtests and AlphaVerify.
    """

    _is_base: ClassVar[bool] = True
    _not_parameters: ClassVar[tuple[str, ...]] = ("name",)
    name: ClassVar[str] = ""
    interval: float = 60.0

    async def fetch(self) -> DataEvent | None:
        """Read the latest observation, or return None if nothing changed."""
        raise NotImplementedError

    async def stream(self) -> AsyncIterator[DataEvent]:
        """Live `DataEvent` stream."""
        while True:
            event = await self.fetch()
            if event is not None:
                yield event
            await asyncio.sleep(self.interval)

    def fetch_events(self, start_ms: int, end_ms: int) -> Sequence[DataEvent]:
        """Historical `DataEvent` records in ``[start_ms, end_ms]``, ordered by time."""
        return ()

    def events_since(self, start_ms: int) -> int:
        """From when a backtest that begins at ``start_ms`` reads events.

        Earlier ones tell the strategy what was known before the first bar. By default that is a year
        of them, so that an adapter for a web service doesn't download everything it has.
        """
        return start_ms - 365 * 86_400_000

    async def close(self) -> None:
        """Close open connections or files."""


class ExecutionAdapter:
    """Broker or exchange connection that holds an account and executes orders."""

    name: ClassVar[str] = ""
    trades: ClassVar[bool] = False

    async def connect(self) -> None:
        """Open and authenticate the connection."""

    async def close(self) -> None:
        """Close open connections."""

    def supports(self, order: Order) -> bool:
        """Whether the venue accepts this order type. Unsupported stops are watched locally."""
        return order.type in (OrderType.MARKET, OrderType.LIMIT)

    def stop_order_type(self, symbol: str, side: Side) -> OrderType | None:
        """Order type used for server-side stop losses (STOP, STOP_LIMIT, or None)."""
        return None

    def keeps_stop(self, symbol: str, quantity: float) -> bool:
        """Whether a stop loss stays open across sessions rather than expiring at day end."""
        return True

    def expires_day_orders(self, symbol: str) -> bool:
        """Whether the venue expires DAY orders itself instead of relying on the session."""
        return False

    def accepts(self, order: Order) -> bool:
        """Whether ``submit`` can take this order."""
        is_stop_loss = order.reduce_only and order.type is self.stop_order_type(order.symbol, order.side)
        return is_stop_loss or self.supports(order)

    async def account(self, symbols: Sequence[str]) -> Any:
        """Current equity, cash, exposure, and positions."""
        raise NotImplementedError

    async def submit(self, order: Order) -> Any:
        """Send an order to the venue."""
        raise NotImplementedError

    async def cancel(self, order: Order, venue_order_id: str) -> None:
        """Cancel an open order."""
        raise NotImplementedError

    async def find_order(self, order: Order, venue_order_id: str) -> Any:
        """Current state of an order, or None if the venue has never seen it."""
        raise NotImplementedError

    async def order_changes(self, symbols: Sequence[str]) -> AsyncIterator[str]:
        """Yield client or venue order IDs as orders change state."""
        raise NotImplementedError
        yield  # pragma: no cover

    def describe(self) -> str:
        """Short description of the venue or account."""
        return self.name
