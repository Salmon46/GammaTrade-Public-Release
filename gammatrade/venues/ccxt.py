"""Crypto exchanges through CCXT: Binance, Kraken, Coinbase, Bybit, OKX and about 100 more."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import time
from collections.abc import AsyncIterator, Sequence
from typing import Any

import ccxt
import ccxt.async_support
import ccxt.pro

from gammatrade.core.models import (
    Bar,
    BookLevel,
    Order,
    OrderBook,
    OrderStatus,
    OrderType,
    Side,
    Tick,
    TimeInForce,
    timeframe_ms,
)
from gammatrade.data.bars import aggregate
from gammatrade.venues.base import Account, Venue, VenueError, VenueOrder, rejected, until_done

STATUS = {
    "open": OrderStatus.SUBMITTED,
    "closed": OrderStatus.FILLED,
    "canceled": OrderStatus.CANCELLED,
    "canceling": OrderStatus.SUBMITTED,
    "expired": OrderStatus.EXPIRED,
    "rejected": OrderStatus.REJECTED,
}

# Errors after which the order can't have been placed
REFUSED = (
    ccxt.AuthenticationError,
    ccxt.BadRequest,
    ccxt.InsufficientFunds,
    ccxt.InvalidOrder,
    ccxt.NotSupported,
)

# CCXT setting -> ending of the environment variable, as in KRAKEN_API_KEY
CREDENTIALS = {
    "apiKey": "API_KEY",
    "secret": "API_SECRET",
    "password": "API_PASSWORD",
    "uid": "API_UID",
    "walletAddress": "WALLET_ADDRESS",
    "privateKey": "PRIVATE_KEY",
}


# Gemini has no market orders, and Bitstamp can't look up an order after a lost answer
LACKING = {"bitstamp", "gemini"}


def exchange_names() -> list[str]:
    return sorted(set(ccxt.exchanges) - LACKING)


# Exchanges where a stop loss can wait and is then found and cancelled like any other order. Many
# others keep them apart, under other ids.
STOP_LOSSES = {
    "binance": OrderType.STOP_LIMIT,
    "binanceus": OrderType.STOP_LIMIT,
    "coinbase": OrderType.STOP_LIMIT,
    "kraken": OrderType.STOP,
}


# What the setting for our own id is called, where it isn't clientOrderId
CLIENT_ID = {"coinbase": "client_order_id", "cryptocom": "client_oid"}

# Exchanges that find an order by our own id
FINDS_BY_CLIENT_ID = ("bitget", "kucoin", "mexc", "okx")


class CcxtVenue(Venue):
    """Spot trading on any exchange CCXT knows. Prices need no account."""

    trades = True

    def __init__(self, exchange: str, sandbox: bool = True) -> None:
        self.name = exchange  # type: ignore[misc]
        self.sandbox = sandbox
        self._sync: Any = None
        self._client: Any = None

    # Market data

    def fetch_bars(self, symbol: str, timeframe: str, start_ms: int, end_ms: int) -> Sequence[Bar]:
        if self._sync is None:
            self._sync = getattr(ccxt, self.name)({"enableRateLimit": True})
        client = self._sync
        if not client.has.get("fetchOHLCV"):
            raise VenueError(f"{self.name} has no historical bars")
        try:
            if symbol not in self._patiently(client.load_markets):
                raise VenueError(self._unknown(symbol, client))
            wanted = timeframe
            available = client.timeframes or {}
            if timeframe not in available:
                # Build it from shorter bars
                shorter = [t for t in ("1h", "30m", "15m", "5m", "1m") if t in available]
                shorter = [t for t in shorter if timeframe_ms(t) < timeframe_ms(wanted)]
                if not shorter:
                    raise VenueError(f"{self.name} has no {timeframe} bars")
                timeframe = shorter[0]
                start_ms = start_ms // timeframe_ms(wanted) * timeframe_ms(wanted)
            bars = self._download(client, symbol, timeframe, start_ms, end_ms)
        except ccxt.NetworkError as error:
            raise self._network_error(error) from error
        except ccxt.BaseError as error:
            raise VenueError(f"{self.name}: {error}") from error
        return bars if timeframe == wanted else aggregate(bars, wanted)

    def _download(self, client: Any, symbol: str, timeframe: str, start_ms: int, end_ms: int) -> list[Bar]:
        length = timeframe_ms(timeframe)
        try:
            page = client.features["spot"]["fetchOHLCV"]["limit"] or 300
        except (KeyError, TypeError):
            page = 300
        bars: dict[int, Bar] = {}
        since = start_ms // length * length
        while since < end_ms:
            rows = self._patiently(
                client.fetch_ohlcv, symbol, timeframe, since - 1, page
            )  # some exclude since
            newest = since
            for opened, first, high, low, last, volume in rows:
                newest = max(newest, opened)
                if start_ms < opened + length <= end_ms and None not in (first, high, low, last):
                    bars[opened] = Bar(symbol, opened + length, first, high, low, last, volume or 0.0)
            # An empty page can be a time without trades, or before the coin was listed
            since = newest + length if newest > since or rows else since + page * length
        found = [bars[t] for t in sorted(bars)]
        if found and found[0].timestamp_ms > start_ms + page * length and self._only_recent(client):
            raise VenueError(
                f"{self.name} only serves its latest {page} {timeframe} bars. Use a longer timeframe, a later "
                "start, or another source"
            )
        return found

    @staticmethod
    def _patiently(function: Any, *args: Any) -> Any:
        """Call again after a while if the exchange is busy or the network has a hiccup."""
        for delay in (1, 2, 4, 8, 16):
            try:
                return function(*args)
            except ccxt.NetworkError as error:
                if " 451 " in str(error) or " 403 " in str(error):
                    raise
                time.sleep(delay)
        return function(*args)

    def _network_error(self, error: Exception) -> Exception:
        if " 451 " in str(error) or " 403 " in str(error):
            return VenueError(
                f"{self.name} doesn't serve your location. Another exchange has the same markets"
            )
        return ConnectionError(f"{self.name}: {error}")

    @staticmethod
    def _only_recent(client: Any) -> bool:
        return client.id in ("kraken", "krakenfutures")

    def history_ms(self, timeframe: str) -> int | None:
        return 720 * timeframe_ms(timeframe) if self.name in ("kraken", "krakenfutures") else None

    def _unknown(self, symbol: str, client: Any) -> str:
        base = symbol.split("/")[0]
        similar = [s for s, m in client.markets.items() if m.get("spot") and m["base"] == base][:5]
        hint = f" Did you mean {', '.join(similar)}?" if similar else ""
        return f"{self.name} has no market {symbol}.{hint}"

    async def stream(self, symbols: Sequence[str]) -> AsyncIterator[Tick]:
        client = await self._open()
        for symbol in symbols:
            if symbol not in client.markets:
                raise VenueError(self._unknown(symbol, client))
        queue: asyncio.Queue[Tick] = asyncio.Queue()

        async def watch(symbol: str) -> None:
            while True:
                for trade in await client.watch_trades(symbol):
                    queue.put_nowait(
                        Tick(
                            symbol,
                            float(trade["price"]),
                            int(trade["timestamp"]),
                            volume=float(trade["amount"]),
                        )
                    )

        async def poll(symbol: str) -> None:
            while True:
                ticker = await client.fetch_ticker(symbol)
                if ticker["last"]:
                    stamp = ticker["timestamp"] or int(time.time() * 1000)
                    bid, ask = float(ticker["bid"] or 0), float(ticker["ask"] or 0)
                    queue.put_nowait(Tick(symbol, float(ticker["last"]), stamp, bid, ask))
                await asyncio.sleep(2)

        follow = watch if client.has.get("watchTrades") else poll
        tasks = [asyncio.create_task(follow(symbol)) for symbol in symbols]
        async for tick in until_done(queue, tasks):
            yield tick

    _BOOK_DEPTHS: dict[str, tuple[int, ...]] = {
        "kraken": (10, 25, 100, 500, 1000),
        "krakenfutures": (10, 25, 100, 500, 1000),
        "bybit": (1, 50, 200),
        "kucoin": (5, 50),
        "okx": (1, 5, 400),
        "bitget": (1, 5, 15, 50),
        "binance": (5, 10, 20, 50, 100, 500, 1000),
        "binanceus": (5, 10, 20, 50, 100, 500, 1000),
        "gate": (5, 10, 20, 50, 100),
    }

    def _book_limit(self, depth: int) -> int:
        allowed = self._BOOK_DEPTHS.get(self.name)
        if not allowed:
            return depth
        for candidate in allowed:
            if candidate >= depth:
                return candidate
        return allowed[-1]

    async def stream_order_books(self, symbols: Sequence[str], depth: int = 20) -> AsyncIterator[OrderBook]:
        """Stream live L2 order-book snapshots via ``watch_order_book`` (with REST fallback)."""
        client = await self._open()
        for symbol in symbols:
            if symbol not in client.markets:
                raise VenueError(self._unknown(symbol, client))
        queue: asyncio.Queue[OrderBook] = asyncio.Queue()
        limit = self._book_limit(depth)

        def _convert(symbol: str, raw: dict[str, Any]) -> OrderBook:
            ts = int(raw.get("timestamp") or time.time() * 1000)
            seq = int(raw.get("nonce") or 0)
            bids = tuple(BookLevel(float(p), float(q)) for p, q in (raw.get("bids") or [])[:depth])
            asks = tuple(BookLevel(float(p), float(q)) for p, q in (raw.get("asks") or [])[:depth])
            return OrderBook(symbol=symbol, timestamp_ms=ts, bids=bids, asks=asks, sequence=seq)

        async def watch_book(symbol: str) -> None:
            while True:
                raw = await client.watch_order_book(symbol, limit=limit)
                queue.put_nowait(_convert(symbol, raw))

        async def poll_book(symbol: str) -> None:
            while True:
                raw = await client.fetch_order_book(symbol, limit=limit)
                queue.put_nowait(_convert(symbol, raw))
                await asyncio.sleep(1.0)

        follow = watch_book if client.has.get("watchOrderBook") else poll_book
        tasks = [asyncio.create_task(follow(symbol)) for symbol in symbols]
        async for book in until_done(queue, tasks):
            yield book

    async def _open(self, trading: bool = False) -> Any:
        if self._client is None:
            library = ccxt.pro if self.name in ccxt.pro.exchanges else ccxt.async_support
            settings: dict[str, Any] = {"enableRateLimit": True}
            if trading:
                settings |= self._credentials()
            client = getattr(library, self.name)(settings)
            # Exchanges refuse requests from a computer whose clock is a second ahead
            client.options["adjustForTimeDifference"] = True
            if trading and self.sandbox:
                try:
                    client.set_sandbox_mode(True)
                except ccxt.NotSupported as error:
                    await client.close()
                    raise VenueError(
                        f"{self.name} has no test network. Try the strategy with `gammatrade paper` first, "
                        "then use --real-money"
                    ) from error
            try:
                await client.load_markets()
            except ccxt.NetworkError as error:
                await client.close()
                raise self._network_error(error) from error
            self._client = client
        return self._client

    # Trading

    def _credentials(self) -> dict[str, str]:
        prefix = self.name.upper()
        found = {
            setting: value.replace("\\n", "\n")  # private keys, written on one line
            for setting, ending in CREDENTIALS.items()
            if (value := os.getenv(f"{prefix}_{ending}"))
        }
        required = getattr(ccxt, self.name)().requiredCredentials
        missing = [
            f"{prefix}_{ending}"
            for setting, ending in CREDENTIALS.items()
            if required.get(setting) and setting not in found
        ]
        if missing:
            raise VenueError(f"Set {' and '.join(missing)} to trade on {self.name}")
        return found

    async def connect(self) -> None:
        try:
            client = await self._open(trading=True)
            await client.fetch_balance()
        except ccxt.AuthenticationError as error:
            raise VenueError(f"{self.name} refused the API key: {error}") from error

    async def close(self) -> None:
        if self._client is not None:
            client, self._client = self._client, None
            await client.close()

    def supports(self, order: Order) -> bool:
        if order.post_only:
            return order.type is OrderType.LIMIT
        if order.type is OrderType.MARKET:
            return bool(self._client.has.get("createMarketOrder"))
        return order.type is OrderType.LIMIT

    def stop_order_type(self, symbol: str, side: Side) -> OrderType | None:
        return STOP_LOSSES.get(self.name) if side is Side.SELL else None

    async def account(self, symbols: Sequence[str]) -> Account:
        client = await self._open(trading=True)
        totals = (await client.fetch_balance())["total"]
        markets = [client.market(symbol) for symbol in symbols]
        quotes = {market["quote"] for market in markets}
        if len(quotes) != 1:
            raise VenueError(f"All symbols need the same quote currency, not {', '.join(sorted(quotes))}")
        quote = quotes.pop()
        cash = equity = float(totals.get(quote) or 0)
        positions = {}
        for market in markets:
            quantity = float(totals.get(market["base"]) or 0)
            positions[market["symbol"]] = quantity
            if quantity:
                equity += quantity * float((await client.fetch_ticker(market["symbol"]))["last"])
        return Account(equity, cash, quote, positions, exposure=equity - cash)

    async def submit(self, order: Order) -> VenueOrder:
        client = await self._open(trading=True)
        params: dict[str, Any] = {CLIENT_ID.get(self.name, "clientOrderId"): self._venue_client_id(order)}
        if order.time_in_force in (TimeInForce.IOC, TimeInForce.FOK) and order.type is OrderType.LIMIT:
            params["timeInForce"] = order.time_in_force.name
        if order.post_only:
            if order.type is not OrderType.LIMIT:
                return rejected(order, "post_only requires a limit order")
            params["postOnly"] = True
        price = order.limit_price or None
        try:
            market = client.market(order.symbol)
            if not market.get("spot"):
                return rejected(order, "only spot markets are supported")
            if (
                order.type is OrderType.MARKET
                and order.side is Side.BUY
                and client.options.get("createMarketBuyOrderRequiresPrice")
            ):
                # These exchanges take the amount to spend instead of the quantity
                price = float((await client.fetch_ticker(order.symbol))["last"])
            if order.stop_price:
                params["stopLossPrice"] = float(client.price_to_precision(order.symbol, order.stop_price))
            answer = await client.create_order(
                order.symbol,
                "limit" if order.limit_price else "market",
                order.side.name.lower(),
                float(client.amount_to_precision(order.symbol, order.quantity)),
                float(client.price_to_precision(order.symbol, price)) if price else None,
                params,
            )
        except REFUSED as error:
            return rejected(order, str(error))
        except ccxt.DDoSProtection as error:
            # CCXT takes this for a passing problem at Binance, but the key isn't allowed to trade
            if '"code":-2015' in str(error):
                return rejected(order, str(error))
            raise
        return self._parse(order, answer)

    async def cancel(self, order: Order, venue_order_id: str) -> None:
        client = await self._open(trading=True)
        # Not found means it is already done, which find_order() will tell
        with contextlib.suppress(ccxt.OrderNotFound):
            await client.cancel_order(venue_order_id, order.symbol)

    async def find_order(self, order: Order, venue_order_id: str) -> VenueOrder | None:
        client = await self._open(trading=True)
        answer = None
        params: dict[str, Any] = {}
        with contextlib.suppress(ccxt.OrderNotFound):
            if venue_order_id and client.has.get("fetchOrder"):
                # Bybit only finds the last 500 orders this way, and CCXT wants to hear that we know
                if self.name == "bybit":
                    params["acknowledged"] = True
                answer = await client.fetch_order(venue_order_id, order.symbol, params)
            elif self.name in FINDS_BY_CLIENT_ID:
                params["clientOrderId"] = self._venue_client_id(order)
                try:
                    answer = await client.fetch_order("", order.symbol, params)
                except ccxt.ExchangeError as error:
                    if "not exist" not in str(error):  # MEXC's way to say that it wasn't found
                        raise
        if answer is None:
            answer = await self._search(client, order, venue_order_id)
        if answer is None:
            return None
        found = self._parse(order, answer, venue_order_id)
        if found.status.is_final and found.filled_quantity and not (found.commission or found.fee_quantity):
            answer = {**answer, "fees": await self._fees(client, order, found.venue_order_id)}
            found = self._parse(order, answer, venue_order_id)
        return found

    async def order_changes(self, symbols: Sequence[str]) -> AsyncIterator[str]:
        client = await self._open(trading=True)
        if not client.has.get("watchOrders"):
            raise VenueError(f"{self.name} doesn't announce changes to orders")
        queue: asyncio.Queue[str] = asyncio.Queue()

        async def watch(symbol: str) -> None:
            while True:
                try:
                    changed = await client.watch_orders(symbol)
                except (ccxt.NotSupported, ccxt.AuthenticationError) as error:
                    raise VenueError(str(error)) from error
                for order in changed:
                    queue.put_nowait(str(order["id"]))

        async for order_id in until_done(queue, [asyncio.create_task(watch(symbol)) for symbol in symbols]):
            yield order_id

    async def _search(self, client: Any, order: Order, venue_order_id: str) -> dict[str, Any] | None:
        """Look through recent orders, for when the answer to an order was lost."""
        since = order.created_ms - 60_000
        wanted = self._venue_client_id(order)
        saw_finished = False
        for method in ("fetchOpenOrders", "fetchOrders", "fetchClosedOrders", "fetchCanceledOrders"):
            # CCXT's emulated methods only know what this process has seen
            if client.has.get(method) is not True or (saw_finished and method == "fetchClosedOrders"):
                continue
            try:
                answers = await getattr(client, method)(order.symbol, since)
            except ccxt.NotSupported:
                continue
            for answer in answers:
                known_as = (answer.get("clientOrderId") or "").removeprefix("t-")  # Gate adds this
                if (venue_order_id and answer["id"] == venue_order_id) or known_as == wanted:
                    return answer
            saw_finished = saw_finished or method in ("fetchOrders", "fetchClosedOrders")
        if not saw_finished:
            raise VenueError(f"{self.name} can't say what became of an order. Check it there")
        return None

    async def _fees(self, client: Any, order: Order, venue_order_id: str) -> list[dict[str, Any]]:
        if not client.has.get("fetchMyTrades"):
            return []
        trades = await client.fetch_my_trades(order.symbol, order.created_ms - 60_000)
        return [t["fee"] for t in trades if t.get("order") == venue_order_id and t.get("fee")]

    def _venue_client_id(self, order: Order) -> str:
        # Both want 16 bytes as hex
        if self.name in ("hyperliquid", "kraken"):
            digest = hashlib.md5(order.client_order_id.encode(), usedforsecurity=False).hexdigest()
            return "0x" + digest if self.name == "hyperliquid" else digest
        if self.name == "gate":
            return hashlib.md5(order.client_order_id.encode(), usedforsecurity=False).hexdigest()[:28]
        return order.client_order_id

    def _parse(self, order: Order, answer: dict[str, Any], venue_order_id: str = "") -> VenueOrder:
        filled = float(answer.get("filled") or 0)
        status = STATUS.get(answer.get("status") or "open", OrderStatus.SUBMITTED)
        if status is OrderStatus.SUBMITTED and filled:
            status = OrderStatus.PARTIAL_FILL
        average = float(answer.get("average") or 0)
        if not average and filled and answer.get("cost"):
            average = float(answer["cost"]) / filled
        if filled and not average:
            # Without a price the fill can't be booked yet. A later answer will have it.
            filled, status = 0.0, OrderStatus.SUBMITTED

        base, quote = order.symbol.split(":")[0].split("/")
        commission = fee_quantity = 0.0
        for fee in answer.get("fees") or ([answer["fee"]] if answer.get("fee") else []):
            cost = float(fee.get("cost") or 0)
            if fee.get("currency") == base:
                if order.side is Side.BUY:
                    fee_quantity += cost
                else:
                    commission += cost * average
            elif fee.get("currency") in (quote, None):
                commission += cost
            # Fees in a third coin, such as BNB, don't touch this position or its cash
        return VenueOrder(
            order.client_order_id,
            str(answer.get("id") or venue_order_id),
            status,
            filled,
            average,
            commission,
            fee_quantity,
        )

    def describe(self) -> str:
        return f"{self.name} ({'test network' if self.sandbox else 'REAL MONEY'})"
