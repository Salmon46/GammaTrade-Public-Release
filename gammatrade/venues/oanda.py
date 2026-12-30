"""Currencies, metals and indices through OANDA's v20 REST API."""

from __future__ import annotations

import contextlib
import json
import math
import os
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime
from typing import Any

import aiohttp

from gammatrade.core.models import Bar, Order, OrderStatus, OrderType, Side, Tick, TimeInForce, timeframe_ms
from gammatrade.venues.base import Account, Venue, VenueError, VenueOrder, rejected

GRANULARITY = {"1m": "M1", "5m": "M5", "15m": "M15", "30m": "M30", "1h": "H1", "4h": "H4", "1d": "D"}
STATUS = {
    "PENDING": OrderStatus.SUBMITTED,
    "TRIGGERED": OrderStatus.SUBMITTED,
    "FILLED": OrderStatus.FILLED,
    "CANCELLED": OrderStatus.CANCELLED,
}


class NotFound(VenueError):
    pass


class OandaVenue(Venue):
    """Uses OANDA_API_TOKEN and OANDA_ACCOUNT_ID. Symbols are written EUR/USD.

    Trades in units of the first currency, so quantities are rounded to whole units. Only pairs
    quoted in the account's own currency are supported.
    """

    name = "oanda"
    trades = True

    def __init__(self, practice: bool = True) -> None:
        self.practice = practice
        kind = "practice" if practice else "trade"
        self.api = f"https://api-fx{kind}.oanda.com"
        self.stream_api = f"https://stream-fx{kind}.oanda.com"
        self._token = os.getenv("OANDA_API_TOKEN", "")
        self._account = os.getenv("OANDA_ACCOUNT_ID", "")
        self._session: aiohttp.ClientSession | None = None
        self._currency = ""
        self._instruments: dict[str, dict[str, Any]] = {}

    # Market data

    def fetch_bars(self, symbol: str, timeframe: str, start_ms: int, end_ms: int) -> Sequence[Bar]:
        import urllib.error
        import urllib.parse
        import urllib.request

        self._require_token()
        length = timeframe_ms(timeframe)
        bars: list[Bar] = []
        begin = start_ms - length
        while begin + length < end_ms:
            query = urllib.parse.urlencode(
                {
                    "granularity": GRANULARITY[timeframe],
                    "price": "M",
                    "from": _time(begin),
                    "count": 5000,
                    "dailyAlignment": 0,
                    "alignmentTimezone": "UTC",
                }
            )
            request = urllib.request.Request(
                f"{self.api}/v3/instruments/{_instrument(symbol)}/candles?{query}", headers=self._headers()
            )
            try:
                with urllib.request.urlopen(request, timeout=30) as answer:
                    candles = json.load(answer)["candles"]
            except urllib.error.HTTPError as error:
                raise VenueError(f"OANDA: {error.read().decode(errors='replace')[:300]}") from error
            page = []
            for c in candles:
                if c["complete"]:
                    o, h, l, close = (float(c["mid"][key]) for key in "ohlc")  # noqa: E741
                    page.append(
                        Bar(symbol, _milliseconds(c["time"]) + length, o, h, l, close, float(c["volume"]))
                    )
            bars += [b for b in page if start_ms < b.timestamp_ms <= end_ms]
            if len(candles) < 5000 or not page:
                break
            begin = page[-1].timestamp_ms
        return bars

    async def stream(self, symbols: Sequence[str]) -> AsyncIterator[Tick]:
        session = self._open()
        url = f"{self.stream_api}/v3/accounts/{self._account}/pricing/stream"
        params = {"instruments": ",".join(map(_instrument, symbols))}
        # A heartbeat arrives every 5 seconds, so silence means the connection is gone
        timeout = aiohttp.ClientTimeout(total=None, sock_read=20)
        async with session.get(url, params=params, timeout=timeout) as answer:
            await self._check(answer)
            async for line in answer.content:
                message = json.loads(line)
                if message.get("type") == "PRICE" and message["bids"] and message["asks"]:
                    bid, ask = float(message["bids"][0]["price"]), float(message["asks"][0]["price"])
                    symbol = message["instrument"].replace("_", "/")
                    yield Tick(symbol, (bid + ask) / 2, _milliseconds(message["time"]), bid, ask)
        raise ConnectionError("OANDA closed the price stream")

    # Trading

    async def connect(self) -> None:
        if not self._account:
            raise VenueError("Set OANDA_ACCOUNT_ID")
        self._currency = (await self._call("GET", "summary"))["account"]["currency"]

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    def supports(self, order: Order) -> bool:
        if order.post_only:
            return False
        return order.type in (OrderType.MARKET, OrderType.LIMIT, OrderType.STOP)

    def stop_order_type(self, symbol: str, side: Side) -> OrderType | None:
        return OrderType.STOP

    def expires_day_orders(self, symbol: str) -> bool:
        return True

    async def account(self, symbols: Sequence[str]) -> Account:
        for symbol in symbols:
            if symbol.split("/")[-1] != self._currency:
                raise VenueError(
                    f"The account is in {self._currency}, so it can only trade pairs ending in it"
                )
        summary = (await self._call("GET", "summary"))["account"]
        found = (await self._call("GET", "openPositions"))["positions"]
        positions = {
            p["instrument"].replace("_", "/"): float(p["long"]["units"]) + float(p["short"]["units"])
            for p in found
        }
        return Account(
            float(summary["NAV"]),
            float(summary["balance"]),
            self._currency,
            positions,
            exposure=float(summary["positionValue"]),
        )

    async def submit(self, order: Order) -> VenueOrder:
        if order.post_only:
            return rejected(order, "OANDA does not support post_only orders")
        details = await self._details(order.symbol)
        places = int(details["tradeUnitsPrecision"])
        units = math.floor(order.quantity * 10**places + 1e-6) / 10**places
        if units < float(details["minimumTradeSize"]):
            return rejected(order, f"OANDA trades at least {details['minimumTradeSize']} units")
        body: dict[str, Any] = {
            "type": order.type.name,
            "instrument": _instrument(order.symbol),
            "units": f"{units * order.side.sign:.{places}f}",
            "positionFill": "REDUCE_ONLY" if order.reduce_only else "DEFAULT",
            "clientExtensions": {"id": order.client_order_id},
            "timeInForce": order.time_in_force.name if order.time_in_force is not TimeInForce.DAY else "GFD",
        }
        if order.type is OrderType.MARKET:
            body["timeInForce"] = "IOC" if order.time_in_force is TimeInForce.IOC else "FOK"
        else:
            price = order.limit_price if order.type is OrderType.LIMIT else order.stop_price
            body["price"] = f"{price:.{int(details['displayPrecision'])}f}"
        try:
            answer = await self._call("POST", "orders", {"order": body})
        except VenueError as error:
            return rejected(order, str(error))
        if "orderCancelTransaction" in answer:
            return rejected(order, answer["orderCancelTransaction"]["reason"])
        created = answer["orderCreateTransaction"]["id"]
        fill = answer.get("orderFillTransaction")
        if not fill:
            return VenueOrder(order.client_order_id, created, OrderStatus.SUBMITTED)
        return VenueOrder(order.client_order_id, created, OrderStatus.FILLED, *_fill(fill))

    async def cancel(self, order: Order, venue_order_id: str) -> None:
        # A refusal means it is already done, which find_order() will tell
        with contextlib.suppress(VenueError):
            await self._call("PUT", f"orders/{venue_order_id}/cancel")

    async def order_changes(self, symbols: Sequence[str]) -> AsyncIterator[str]:
        url = f"{self.stream_api}/v3/accounts/{self._account}/transactions/stream"
        timeout = aiohttp.ClientTimeout(total=None, sock_read=20)  # with a heartbeat every 5 seconds
        async with self._open().get(url, timeout=timeout) as answer:
            await self._check(answer)
            async for line in answer.content:
                if order_id := json.loads(line).get("orderID"):  # fills and cancellations have one
                    yield str(order_id)
        raise ConnectionError("OANDA closed the stream")

    async def find_order(self, order: Order, venue_order_id: str) -> VenueOrder | None:
        try:
            found = (await self._call("GET", f"orders/{venue_order_id or '@' + order.client_order_id}"))[
                "order"
            ]
        except NotFound:
            return None
        status = STATUS[found["state"]]
        if status is not OrderStatus.FILLED:
            return VenueOrder(order.client_order_id, found["id"], status)
        fill = (await self._call("GET", f"transactions/{found['fillingTransactionID']}"))["transaction"]
        return VenueOrder(order.client_order_id, found["id"], status, *_fill(fill))

    async def _details(self, symbol: str) -> dict[str, Any]:
        """How many decimals prices and quantities have. It differs a lot between instruments."""
        name = _instrument(symbol)
        if name not in self._instruments:
            found = (await self._call("GET", f"instruments?instruments={name}"))["instruments"]
            if not found:
                raise VenueError(f"The account can't trade {symbol}")
            self._instruments[name] = found[0]
        return self._instruments[name]

    def _open(self) -> aiohttp.ClientSession:
        self._require_token()
        if self._session is None:
            self._session = aiohttp.ClientSession(headers=self._headers())
        return self._session

    async def _call(self, method: str, path: str, body: Any = None) -> dict[str, Any]:
        url = f"{self.api}/v3/accounts/{self._account}/{path}"
        timeout = aiohttp.ClientTimeout(total=15)
        async with self._open().request(method, url, json=body, timeout=timeout) as answer:
            await self._check(answer)
            return await answer.json()

    @staticmethod
    async def _check(answer: aiohttp.ClientResponse) -> None:
        if answer.status == 429 or answer.status >= 500:
            raise ConnectionError(f"OANDA answered {answer.status}")
        if answer.status >= 400:
            text = await answer.text()
            with contextlib.suppress(ValueError, KeyError):
                text = json.loads(text)["errorMessage"]
            raise (NotFound if answer.status == 404 else VenueError)(f"OANDA: {text[:300]}")

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}", "Accept-Datetime-Format": "RFC3339"}

    def _require_token(self) -> None:
        if not self._token:
            raise VenueError("Set OANDA_API_TOKEN. A free practice account has one")

    def describe(self) -> str:
        return f"oanda ({'practice account' if self.practice else 'REAL MONEY'})"


def _fill(transaction: dict[str, Any]) -> tuple[float, float, float]:
    """Quantity, average price and commission."""
    quantity = abs(float(transaction["units"]))
    price = float(transaction.get("fullVWAP") or transaction["price"])
    return quantity, price, float(transaction.get("commission") or 0)


def _instrument(symbol: str) -> str:
    return symbol.replace("/", "_")


def _time(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _milliseconds(text: str) -> int:
    seconds, _, fraction = text.rstrip("Z").partition(".")
    whole = int(datetime.fromisoformat(seconds).replace(tzinfo=UTC).timestamp())
    return whole * 1000 + int((fraction + "000")[:3])
