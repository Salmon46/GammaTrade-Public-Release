"""Stocks, currencies and crypto through Interactive Brokers.

Needs ``pip install "gammatrade[ib]"`` and a running Trader Workstation or IB Gateway with API
access turned on.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import os
import random
import sys
import time
from collections.abc import AsyncIterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from gammatrade.core.models import Bar, Order, OrderStatus, OrderType, Side, Tick, timeframe_ms
from gammatrade.venues.base import Account, Venue, VenueError, VenueOrder, rejected, split_pair

try:
    import ib_async
except ImportError as error:
    raise VenueError('Interactive Brokers needs another package: pip install "gammatrade[ib]"') from error

logger = logging.getLogger("gammatrade")
_IB_HAS_POST_ONLY = hasattr(ib_async.Order(), "postOnly")

# timeframe -> (IB's name for it, how much to ask for at once)
BAR_SIZE = {
    "1m": ("1 min", "1 D"),
    "5m": ("5 mins", "1 W"),
    "15m": ("15 mins", "2 W"),
    "30m": ("30 mins", "1 M"),
    "1h": ("1 hour", "1 M"),
    "4h": ("4 hours", "6 M"),
    "1d": ("1 day", "1 Y"),
}
STATUS = {
    "Filled": OrderStatus.FILLED,
    "Cancelled": OrderStatus.CANCELLED,
    "ApiCancelled": OrderStatus.CANCELLED,
    "Inactive": OrderStatus.REJECTED,
}
CURRENCIES = {"USD", "EUR", "GBP", "JPY", "CHF", "AUD", "CAD", "NZD", "SEK", "NOK", "HKD", "SGD", "MXN"}


class InteractiveBrokersVenue(Venue):
    """Connects to IB_HOST and IB_PORT, by default 127.0.0.1 and TWS's port.

    TWS listens on 7497 for paper and 7496 for live accounts, IB Gateway on 4002 and 4001.
    IB_CLIENT_ID (default 17) has to differ between programs that trade at the same time.
    """

    name = "ib"
    trades = True

    def __init__(self, paper: bool = True) -> None:
        self.paper = paper
        self.host = os.getenv("IB_HOST", "127.0.0.1")
        self.port = int(os.getenv("IB_PORT", "7497" if paper else "7496"))
        self.client_id = int(os.getenv("IB_CLIENT_ID", "17"))
        self._trading = False
        self._ib: Any = None
        self._contracts: dict[str, Any] = {}
        self._ticks: dict[str, float] = {}

    # Market data

    def fetch_bars(self, symbol: str, timeframe: str, start_ms: int, end_ms: int) -> Sequence[Bar]:
        def download() -> list[Bar]:
            return asyncio.run(self._history(symbol, timeframe, start_ms, end_ms))

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return download()
        with ThreadPoolExecutor(1) as other:  # a notebook already runs an event loop in this thread
            return other.submit(download).result()

    async def _history(self, symbol: str, timeframe: str, start_ms: int, end_ms: int) -> list[Bar]:
        length = timeframe_ms(timeframe)
        size, duration = BAR_SIZE[timeframe]
        # Its own connection, because live sessions call this from another thread
        ib = await self._login(_any_client_id())
        try:
            contract = await self._qualify(ib, symbol)
            problems: list[str] = []

            def note(number: int, code: int, text: str, about: Any) -> None:
                if number >= 0 and "returned no data" not in text:  # a quiet period is no problem
                    problems.append(text)

            ib.errorEvent += note
            bars: dict[int, Bar] = {}
            until = end_ms
            while until > start_ms:
                rows = await ib.reqHistoricalDataAsync(
                    contract,
                    endDateTime=datetime.fromtimestamp(until / 1000, UTC),
                    durationStr=duration,
                    barSizeSetting=size,
                    whatToShow="TRADES" if contract.secType == "STK" else "MIDPOINT",
                    useRTH=contract.secType == "STK",
                    formatDate=2,
                )
                if not rows:
                    break
                for row in rows:
                    closed = _milliseconds(row.date) + length
                    if start_ms < closed <= end_ms:
                        volume = _known(row.volume)
                        first, high, low, last = map(float, (row.open, row.high, row.low, row.close))
                        bars[closed] = Bar(symbol, closed, first, high, low, last, volume)
                earliest = _milliseconds(rows[0].date)
                if earliest >= until:
                    break
                until = earliest
            if not bars and problems:
                raise VenueError(f"Interactive Brokers has no bars for {symbol}: {problems[-1]}")
            return [bars[t] for t in sorted(bars)]
        finally:
            _disconnect(ib)

    async def stream(self, symbols: Sequence[str]) -> AsyncIterator[Tick]:
        ib = await self._open()
        ib.reqMarketDataType(3)  # delayed prices, for accounts without a data subscription
        tickers = {}
        for symbol in symbols:
            tickers[symbol] = ib.reqMktData(await self._contract(symbol))
        last: dict[str, tuple[float, float]] = {}
        started, warned, told = time.monotonic(), False, False
        try:
            while ib.isConnected():
                for symbol, ticker in tickers.items():
                    price, size = _known(ticker.marketPrice()), _known(ticker.volume)
                    if price <= 0 or last.get(symbol) == (price, size):
                        continue
                    traded = max(0.0, size - last[symbol][1]) if symbol in last else 0.0
                    last[symbol] = (price, size)
                    stamp = int((ticker.time or datetime.now(UTC)).timestamp() * 1000)
                    yield Tick(symbol, price, stamp, _known(ticker.bid), _known(ticker.ask), traded)
                late = [s for s in last if tickers[s].marketDataType in (3, 4)]
                if late and not told:
                    told = True
                    logger.warning(
                        "The prices for %s are about 15 minutes late, because the account has no subscription to "
                        "live ones. Orders fill at the current price, which can be different",
                        ", ".join(late),
                    )
                if not warned and time.monotonic() - started > 30:
                    warned = True
                    if missing := [s for s in symbols if s not in last]:
                        logger.warning(
                            "Interactive Brokers sends no prices for %s. The market can be closed, or the account "
                            "has no market data for it. Use --source to take prices from elsewhere",
                            ", ".join(missing),
                        )
                await asyncio.sleep(0.25)
        finally:
            for symbol in symbols:
                if ib.isConnected():
                    ib.cancelMktData(self._contracts[symbol])
        raise ConnectionError("The connection to Interactive Brokers was lost")

    # Trading

    async def connect(self) -> None:
        if self._ib is not None and not self._trading:
            await self.close()  # opened for prices, under another id
        self._trading = True
        ib = await self._open()
        account = ib.managedAccounts()[0]
        # Paper accounts start with a D
        if account.startswith("D") != self.paper:
            await self.close()
            kind = "paper" if self.paper else "live"
            raise VenueError(f"Port {self.port} is not a {kind} account. Set IB_PORT to the right one")

    async def close(self) -> None:
        if self._ib is not None:
            _disconnect(self._ib)
            self._ib = None
            self._contracts.clear()

    def supports(self, order: Order) -> bool:
        if order.post_only:
            return order.type is OrderType.LIMIT and _IB_HAS_POST_ONLY
        return not _is_crypto(order.symbol) or order.type in (OrderType.MARKET, OrderType.LIMIT)

    def stop_order_type(self, symbol: str, side: Side) -> OrderType | None:
        return None if _is_crypto(symbol) else OrderType.STOP

    def expires_day_orders(self, symbol: str) -> bool:
        return True

    async def account(self, symbols: Sequence[str]) -> Account:
        ib = await self._open()
        rows = await ib.accountSummaryAsync()
        values = {row.tag: row for row in rows}
        equity = values["NetLiquidation"]
        exposure = float(values["GrossPositionValue"].value)
        held = {p.contract.conId: float(p.position) for p in ib.positions()}
        # IB's positions in currencies are "virtual" and can miss trades. The balance is what counts
        balance = {r.currency: float(r.value) for r in rows if r.tag == "$LEDGER-CashBalance"}
        rate = {r.currency: float(r.value) for r in rows if r.tag == "$LEDGER-ExchangeRate"}
        positions = {}
        for symbol in symbols:
            contract = await self._contract(symbol)
            pair = split_pair(symbol)
            if pair and pair[1] != equity.currency:
                raise VenueError(
                    f"{symbol} is quoted in {pair[1]}, but the account is in {equity.currency}. "
                    f"Only pairs that end in {equity.currency} can be traded"
                )
            if contract.secType == "CASH" and pair:
                positions[symbol] = balance.get(pair[0], 0.0)
                exposure += abs(positions[symbol]) * rate.get(pair[0], 0.0)
            else:
                positions[symbol] = held.get(contract.conId, 0.0)
        return Account(
            float(equity.value),
            float(values["TotalCashValue"].value),
            equity.currency,
            positions,
            exposure=exposure,
        )

    async def submit(self, order: Order) -> VenueOrder:
        ib = await self._open()
        contract = await self._contract(order.symbol)
        crypto = _is_crypto(order.symbol)
        # Only crypto is sold in fractions; Any avoids mypy mismatch between ib_async v2 (float) and v3 (Decimal)
        quantity: Any = Decimal(str(order.quantity)) if crypto else Decimal(int(order.quantity + 1e-9))
        if not quantity:
            return rejected(order, "Interactive Brokers trades whole shares and units only")
        limit, tif = order.limit_price, order.time_in_force.name
        if crypto and order.type is OrderType.MARKET:
            # Market orders for crypto take an amount of money, so use a limit that fills at once
            (ticker,) = await ib.reqTickersAsync(contract)
            price = _known(ticker.marketPrice())
            if not price:
                return rejected(order, f"Interactive Brokers has no price for {order.symbol}")
            limit, tif = price * (1 + 0.01 * order.side.sign), "IOC"
        kind = {
            OrderType.MARKET: "MKT",
            OrderType.LIMIT: "LMT",
            OrderType.STOP: "STP",
            OrderType.STOP_LIMIT: "STP LMT",
        }[order.type if not limit or order.limit_price else OrderType.LIMIT]
        request: Any = ib_async.Order(
            action=order.side.name,
            orderType=kind,
            totalQuantity=quantity,
            tif=tif,
            orderRef=order.client_order_id,
        )
        if order.post_only:
            if kind != "LMT":
                return rejected(order, "post_only requires a limit order")
            if not _IB_HAS_POST_ONLY:
                return rejected(order, "post_only requires ib_async>=3 (Python 3.11.4+)")
            request.postOnly = True
        if limit:
            request.lmtPrice = await self._on_tick(order.symbol, limit)
        if order.stop_price:
            request.auxPrice = await self._on_tick(order.symbol, order.stop_price)
        trade = ib.placeOrder(contract, request)
        for _ in range(20):  # refusals arrive within a second or two
            await asyncio.sleep(0.1)
            if trade.orderStatus.status not in ("PendingSubmit", "ApiPending", ""):
                break
        return self._parse(order, trade)

    async def cancel(self, order: Order, venue_order_id: str) -> None:
        trade = self._find(order)
        if trade is not None and not trade.isDone():
            self._ib.cancelOrder(trade.order)

    async def find_order(self, order: Order, venue_order_id: str) -> VenueOrder | None:
        ib = await self._open()
        trade = self._find(order)
        if trade is None:
            # Sent by an earlier run
            await ib.reqAllOpenOrdersAsync()
            await ib.reqCompletedOrdersAsync(apiOnly=False)
            await ib.reqExecutionsAsync()
            trade = self._find(order)
        return None if trade is None else self._parse(order, trade)

    async def order_changes(self, symbols: Sequence[str]) -> AsyncIterator[str]:
        ib = await self._open()
        queue: asyncio.Queue[str] = asyncio.Queue()

        def heard(trade: Any, *_: Any) -> None:
            queue.put_nowait(trade.order.orderRef)

        events = (ib.orderStatusEvent, ib.commissionReportEvent)
        for event in events:
            event += heard
        try:
            while ib.isConnected():
                with contextlib.suppress(TimeoutError):
                    yield await asyncio.wait_for(queue.get(), 1)
        finally:
            for event in events:
                event -= heard
        raise ConnectionError("The connection to Interactive Brokers was lost")

    def _find(self, order: Order) -> Any:
        trades = self._ib.trades() if self._ib is not None else []
        return next((t for t in trades if t.order.orderRef == order.client_order_id), None)

    @staticmethod
    def _parse(order: Order, trade: Any) -> VenueOrder:
        fills = trade.fills
        filled = sum(_known(f.execution.shares) for f in fills)
        value = sum(_known(f.execution.shares) * _known(f.execution.price) for f in fills)
        commission = sum(_commission(f.commissionReport) for f in fills)
        status = STATUS.get(trade.orderStatus.status, OrderStatus.SUBMITTED)
        if status is OrderStatus.FILLED and filled < _known(trade.order.totalQuantity) * (1 - 1e-6):
            status = OrderStatus.SUBMITTED  # the last executions are still on their way
        # The commission comes a moment after the execution
        waiting = [f.time for f in fills if not f.commissionReport.execId]
        if status.is_final and waiting and datetime.now(UTC) - max(waiting) < timedelta(seconds=10):
            status = OrderStatus.SUBMITTED
        if not filled and any(_refusal(entry) for entry in trade.log):
            status = OrderStatus.REJECTED
        if status is OrderStatus.SUBMITTED and filled:
            status = OrderStatus.PARTIAL_FILL
        # Entries without a code tell the status, 202 is a cancellation and 399 a remark
        problems = [entry.message for entry in trade.log if entry.errorCode not in (0, 202, 399)]
        message = problems[-1] if problems else ""
        if any(entry.errorCode == 354 for entry in trade.log):
            message = (
                "TWS doesn't send orders without market data. Turn on 'Bypass Order Precautions for API Orders' "
                "under Global Configuration, API, Precautions"
            )
        if status is OrderStatus.REJECTED and not filled:
            return rejected(order, message or "refused by Interactive Brokers")
        average = value / filled if filled else 0.0
        number = str(trade.order.permId or trade.order.orderId)
        return VenueOrder(order.client_order_id, number, status, filled, average, commission, message=message)

    async def _open(self) -> Any:
        if self._ib is None or not self._ib.isConnected():
            self._contracts.clear()
            self._ticks.clear()
            # Only the client that placed an order can cancel it, so trading always uses the same id
            self._ib = await self._login(self.client_id if self._trading else _any_client_id())
        return self._ib

    async def _login(self, client_id: int) -> Any:
        try:
            ib = ib_async.IB()
        except TypeError as error:
            if "__weakref__" in str(error):
                ver = ".".join(map(str, sys.version_info[:3]))
                raise VenueError(
                    f"ib_async/aeventkit is incompatible with Python {ver} (CPython __weakref__ slot bug). "
                    "Upgrade to Python 3.11.4+ or install ib_async<3."
                ) from error
            raise
        codes: list[int] = []
        ib.errorEvent += lambda number, code, text, about: codes.append(code)
        try:
            await ib.connectAsync(self.host, self.port, clientId=client_id, timeout=10)
        except (OSError, TimeoutError) as error:
            if 326 in codes:
                raise ConnectionError(
                    f"Another program is connected to Interactive Brokers as client {client_id}. Set IB_CLIENT_ID "
                    "to another number for one of them, and keep it, because orders belong to that number"
                ) from error
            raise ConnectionError(
                f"Can't reach Interactive Brokers at {self.host}:{self.port}. Start TWS or IB Gateway and turn "
                "on API access"
            ) from error
        return ib

    async def _contract(self, symbol: str) -> Any:
        if symbol not in self._contracts:
            self._contracts[symbol] = await self._qualify(self._ib, symbol)
        return self._contracts[symbol]

    async def _on_tick(self, symbol: str, price: float) -> Decimal:
        """IB refuses prices between two steps of the contract."""
        if symbol not in self._ticks:
            details = await self._ib.reqContractDetailsAsync(await self._contract(symbol))
            self._ticks[symbol] = _known(details[0].minTick) if details else 0.0
        step = self._ticks[symbol] or 0.01
        if split_pair(symbol) is None and price >= 1:
            step = max(step, 0.01)  # US stocks, whatever the smallest step of the contract is
        size = Decimal(str(step))
        return (Decimal(str(price)) / size).to_integral_value() * size

    @staticmethod
    async def _qualify(ib: Any, symbol: str) -> Any:
        pair = split_pair(symbol)
        if pair is None:
            contract: Any = ib_async.Stock(symbol, "SMART", "USD")
        elif set(pair) <= CURRENCIES:
            contract = ib_async.Forex("".join(pair))
        else:
            contract = ib_async.Crypto(pair[0], "PAXOS", pair[1])
        found = await ib.qualifyContractsAsync(contract)
        if not found or found[0] is None:
            raise VenueError(f"Interactive Brokers doesn't know {symbol}")
        return found[0]

    def describe(self) -> str:
        return f"ib ({'paper account' if self.paper else 'REAL MONEY'}, {self.host}:{self.port})"


def _any_client_id() -> int:
    return random.randint(10_000, 2_000_000_000)


def _disconnect(ib: Any) -> None:
    ib.client.conn.hasData.clear()  # what still arrives would only cause errors in the client library
    ib.disconnect()


def _known(value: Any) -> float:
    """IB uses None, NaN, -1 and a huge number for "unknown"."""
    number = float(value) if value is not None else 0.0
    return 0.0 if math.isnan(number) or number < 0 or number > 1e300 else number


def _commission(report: Any) -> float:
    """Read commission from ib_async v3 (commissionAndFees) or v2 (commission)."""
    if hasattr(report, "commissionAndFees"):
        return _known(report.commissionAndFees)
    return _known(getattr(report, "commission", 0.0))


def _is_crypto(symbol: str) -> bool:
    pair = split_pair(symbol)
    return pair is not None and not set(pair) <= CURRENCIES


def _refusal(entry: Any) -> bool:
    """202 confirms a cancellation. The other cancellations with a code are refusals.

    110 is a price between two steps. The client library takes it for a warning, but the order is dead.
    """
    return entry.errorCode == 110 or (entry.status == "Cancelled" and entry.errorCode not in (0, 202))


def _milliseconds(date: Any) -> int:
    if isinstance(date, datetime):
        return int(date.timestamp() * 1000)
    return int(datetime(date.year, date.month, date.day, tzinfo=UTC).timestamp() * 1000)
