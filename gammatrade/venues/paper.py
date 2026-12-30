"""An account that exists only here, for running the whole stack without a broker."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Sequence

from gammatrade.core.engine import Engine
from gammatrade.core.models import Bar, CostConfig, Order, OrderType, Report, RiskConfig, Side, Tick
from gammatrade.live.state import SessionState, SessionStore, TrackedOrder
from gammatrade.venues.base import Account, Venue, VenueOrder


class PaperVenue(Venue):
    """Fills orders at the prices of another venue. ``store`` keeps the account between runs."""

    name = "paper"
    trades = True

    def __init__(
        self,
        prices: Venue,
        symbols: Sequence[str],
        costs: CostConfig | None = None,
        store: SessionStore | None = None,
    ) -> None:
        self.prices = prices
        self.symbols = list(symbols)
        self._engine = Engine(costs, RiskConfig(allow_short=True))  # limits are the caller's job
        self._store = store
        self._orders: dict[str, VenueOrder] = {}
        self._task: asyncio.Task[None] | None = None
        self._last_heartbeat = 0.0

    def fetch_bars(self, symbol: str, timeframe: str, start_ms: int, end_ms: int) -> Sequence[Bar]:
        return self.prices.fetch_bars(symbol, timeframe, start_ms, end_ms)

    def stream(self, symbols: Sequence[str]) -> AsyncIterator[Tick]:
        return self.prices.stream(symbols)

    async def connect(self) -> None:
        state = self._store.open() if self._store else None
        if state:
            orders = [t.order for t in state.orders]
            self._engine.restore(state.portfolio, state.positions, orders)
            for o in orders:
                self._orders[o.client_order_id] = VenueOrder(
                    o.client_order_id,
                    o.client_order_id,
                    o.status,
                    o.filled_quantity,
                    o.average_price,
                    o.commission,
                )
        self._task = asyncio.create_task(self._follow_prices())

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        self._save()
        if self._store:
            self._store.close()
        await self.prices.close()

    async def _follow_prices(self) -> None:
        while True:
            try:
                async for tick in self.prices.stream(self.symbols):
                    self.on_tick(tick)
            except Exception:
                await asyncio.sleep(2)

    def on_tick(self, tick: Tick) -> None:
        reports = self._engine.on_tick(tick)
        for report in reports:
            self._book(report)
        if reports:
            self._save()
        if self._store and time.monotonic() - self._last_heartbeat > 5:
            self._last_heartbeat = time.monotonic()
            self._store.heartbeat()

    def supports(self, order: Order) -> bool:
        return True

    def stop_order_type(self, symbol: str, side: Side) -> OrderType | None:
        return OrderType.STOP

    async def account(self, symbols: Sequence[str]) -> Account:
        portfolio = self._engine.portfolio()
        held = [p for p in self._engine.positions() if p.is_open]
        return Account(
            portfolio.equity,
            portfolio.cash,
            positions={p.symbol: p.quantity for p in held},
            exposure=sum(abs(p.value) for p in held),
        )

    async def submit(self, order: Order) -> VenueOrder:
        self._book(self._engine.submit(order))
        self._save()
        return self._orders[order.client_order_id]

    async def cancel(self, order: Order, venue_order_id: str) -> None:
        report = self._engine.cancel(order.client_order_id)
        if report:
            self._book(report)
            self._save()

    async def find_order(self, order: Order, venue_order_id: str) -> VenueOrder | None:
        return self._orders.get(order.client_order_id)

    def _book(self, report: Report) -> None:
        before = self._orders.get(report.client_order_id)
        self._orders[report.client_order_id] = VenueOrder(
            report.client_order_id,
            report.client_order_id,
            report.status,
            report.filled_quantity,
            report.average_price,
            (before.commission if before else 0.0) + (report.commission if report.last_quantity else 0.0),
            message=report.message,
        )
        if len(self._orders) > 10_000:
            done = [k for k, v in self._orders.items() if v.status.is_final]
            for key in done[:5_000]:
                del self._orders[key]

    def _save(self) -> None:
        if self._store:
            orders = [TrackedOrder(o) for o in self._engine.open_orders()]
            self._store.save(SessionState(self._engine.portfolio(), self._engine.positions(), orders))

    def describe(self) -> str:
        return f"a simulated account at {self.prices.name} prices"
