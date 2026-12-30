"""US stocks and crypto through Alpaca. Needs ``pip install "gammatrade[alpaca]"``."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime
from typing import Any

from gammatrade.core.models import Bar, Order, OrderStatus, OrderType, Side, Tick, TimeInForce, timeframe_ms
from gammatrade.venues.base import Account, Venue, VenueError, VenueOrder, in_thread, rejected, until_done

try:
    from alpaca.common.exceptions import APIError
    from alpaca.data.enums import Adjustment, DataFeed
    from alpaca.data.historical import CryptoHistoricalDataClient, StockHistoricalDataClient
    from alpaca.data.live import CryptoDataStream, StockDataStream
    from alpaca.data.requests import CryptoBarsRequest, StockBarsRequest
    from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
    from alpaca.trading import enums, requests
    from alpaca.trading.client import TradingClient
    from alpaca.trading.stream import TradingStream
except ImportError as error:
    raise VenueError('Alpaca needs another package: pip install "gammatrade[alpaca]"') from error

UNITS = {"m": TimeFrameUnit.Minute, "h": TimeFrameUnit.Hour, "d": TimeFrameUnit.Day}

STATUS = {
    "partially_filled": OrderStatus.PARTIAL_FILL,
    "filled": OrderStatus.FILLED,
    "canceled": OrderStatus.CANCELLED,
    "replaced": OrderStatus.CANCELLED,
    "expired": OrderStatus.EXPIRED,
    "rejected": OrderStatus.REJECTED,
}


def is_crypto(symbol: str) -> bool:
    return "/" in symbol


class AlpacaVenue(Venue):
    """Crypto history needs no account. Everything else uses ALPACA_API_KEY and ALPACA_API_SECRET.

    ALPACA_DATA_FEED picks the stock feed: ``iex`` (free, the default) or ``sip``.
    ALPACA_CRYPTO_FEE_BPS is your crypto fee, 25 unless you trade a lot. Alpaca doesn't
    report it with the order.
    """

    name = "alpaca"
    trades = True

    def __init__(self, paper: bool = True) -> None:
        self.paper = paper
        self._key = os.getenv("ALPACA_API_KEY") or None
        self._secret = os.getenv("ALPACA_API_SECRET") or None
        self._feed = DataFeed(os.getenv("ALPACA_DATA_FEED", "iex"))
        self._crypto_fee = float(os.getenv("ALPACA_CRYPTO_FEE_BPS", "25")) / 10_000
        self._client: Any = None

    # Market data

    def fetch_bars(self, symbol: str, timeframe: str, start_ms: int, end_ms: int) -> Sequence[Bar]:
        length = timeframe_ms(timeframe)
        found: Any
        request: dict[str, Any] = {
            "symbol_or_symbols": symbol,
            "timeframe": TimeFrame(int(timeframe[:-1]), UNITS[timeframe[-1]]),
            # Alpaca stamps bars with their start
            "start": datetime.fromtimestamp((start_ms - length + 1) / 1000, UTC),
            "end": datetime.fromtimestamp((end_ms - length) / 1000, UTC),
        }
        daily_stocks = timeframe == "1d" and not is_crypto(symbol)
        if daily_stocks:
            # These start at midnight in New York. Like everywhere else, a day ends at 00:00 UTC here.
            request["end"] = datetime.fromtimestamp((end_ms - 1) / 1000, UTC)
        try:
            if is_crypto(symbol):
                crypto = CryptoHistoricalDataClient(self._key, self._secret)
                found = crypto.get_crypto_bars(CryptoBarsRequest(**request))
            else:
                self._require_keys()
                stocks = StockHistoricalDataClient(self._key, self._secret)
                found = stocks.get_stock_bars(
                    StockBarsRequest(**request, feed=self._feed, adjustment=Adjustment.SPLIT)
                )
        except APIError as error:
            raise VenueError(f"Alpaca: {error}") from error
        bars = []
        for b in found.data.get(symbol, []):
            opened = int(b.timestamp.timestamp() * 1000)
            if daily_stocks:
                opened = opened // length * length
            if start_ms < opened + length <= end_ms:
                bars.append(Bar(symbol, opened + length, b.open, b.high, b.low, b.close, b.volume))
        return bars

    def adjusts(self, symbol: str) -> bool:
        return not is_crypto(symbol)

    async def stream(self, symbols: Sequence[str]) -> AsyncIterator[Tick]:
        self._require_keys()
        queue: asyncio.Queue[Tick] = asyncio.Queue()

        async def on_trade(trade: Any) -> None:
            stamp = int(trade.timestamp.timestamp() * 1000)
            queue.put_nowait(Tick(trade.symbol, trade.price, stamp, volume=trade.size))

        last_quote: dict[str, int] = {}

        async def on_quote(quote: Any) -> None:
            stamp = int(quote.timestamp.timestamp() * 1000)
            if stamp - last_quote.get(quote.symbol, 0) >= 200 and quote.bid_price and quote.ask_price:
                last_quote[quote.symbol] = stamp
                middle = (quote.bid_price + quote.ask_price) / 2
                queue.put_nowait(Tick(quote.symbol, middle, stamp, quote.bid_price, quote.ask_price))

        streams: list[Any] = []
        crypto, stocks = [s for s in symbols if is_crypto(s)], [s for s in symbols if not is_crypto(s)]
        if crypto:
            streams.append(CryptoDataStream(self._key or "", self._secret or ""))
            streams[-1].subscribe_trades(on_trade, *crypto)
            # Minutes can pass without a crypto trade on Alpaca. Its own bars use quotes too.
            streams[-1].subscribe_quotes(on_quote, *crypto)
        if stocks:
            streams.append(StockDataStream(self._key or "", self._secret or "", feed=self._feed))
            streams[-1].subscribe_trades(on_trade, *stocks)
        # run() would start an event loop of its own
        tasks = [asyncio.create_task(stream._run_forever()) for stream in streams]
        tasks += [asyncio.create_task(_reconnects(stream)) for stream in streams]
        try:
            async for tick in until_done(queue, tasks):
                yield tick
        finally:
            for stream in streams:
                await stream.close()

    # Trading

    async def connect(self) -> None:
        self._require_keys()
        self._client = TradingClient(self._key, self._secret, paper=self.paper)
        try:
            account = await in_thread(self._client.get_account)
        except APIError as error:
            kind = "paper" if self.paper else "live"
            raise VenueError(f"Alpaca refused the API key for a {kind} account: {error}") from error
        if account.trading_blocked or account.account_blocked:
            raise VenueError("Alpaca has blocked trading on this account")

    def supports(self, order: Order) -> bool:
        if order.post_only:
            return False
        # Crypto has stop-limit orders, but no plain stops
        return order.type is not OrderType.STOP or not is_crypto(order.symbol)

    def stop_order_type(self, symbol: str, side: Side) -> OrderType | None:
        return OrderType.STOP_LIMIT if is_crypto(symbol) else OrderType.STOP

    def keeps_stop(self, symbol: str, quantity: float) -> bool:
        return is_crypto(symbol) or quantity >= 1  # orders for less than a share end with the day

    def expires_day_orders(self, symbol: str) -> bool:
        return not is_crypto(symbol)

    async def account(self, symbols: Sequence[str]) -> Account:
        account = await in_thread(self._client.get_account)
        return Account(
            equity=float(account.equity),
            cash=float(account.cash),
            positions=await self._positions(symbols),
            exposure=float(account.long_market_value or 0) + abs(float(account.short_market_value or 0)),
            day_start_equity=float(account.last_equity or 0),
        )

    async def _positions(self, symbols: Sequence[str]) -> dict[str, float]:
        ours = {s.replace("/", ""): s for s in symbols}
        positions = {}
        for p in await in_thread(self._client.get_all_positions):
            symbol = p.symbol
            if p.asset_class == enums.AssetClass.CRYPTO and "/" not in symbol:
                quote = next((q for q in ("USDT", "USDC", "USD", "BTC") if symbol.endswith(q)), "USD")
                symbol = ours.get(symbol, f"{symbol.removesuffix(quote)}/{quote}")  # BTCUSD
            positions[symbol] = float(p.qty)
        return positions

    async def submit(self, order: Order) -> VenueOrder:
        if order.post_only:
            return rejected(order, "Alpaca does not support post_only orders")
        quantity = order.quantity
        if is_crypto(order.symbol) and order.side is Side.SELL:
            # The fee estimate can be off by a little, and selling more than is there is refused
            held = (await self._positions([order.symbol])).get(order.symbol, 0.0)
            if 0.99 * quantity <= held < quantity:
                quantity = held
        if order.reduce_only and order.stop_price and not is_crypto(order.symbol) and quantity >= 1:
            # A stop loss for whole shares can wait for longer than a day. The session watches the rest.
            quantity = int(quantity)
        fields: dict[str, Any] = {
            "symbol": order.symbol,
            "qty": round(quantity, 9),
            "side": enums.OrderSide(order.side.name.lower()),
            "time_in_force": self._time_in_force(order, quantity),
            "client_order_id": order.client_order_id,
        }
        kinds: dict[OrderType, Any] = {
            OrderType.MARKET: requests.MarketOrderRequest,
            OrderType.LIMIT: requests.LimitOrderRequest,
            OrderType.STOP: requests.StopOrderRequest,
            OrderType.STOP_LIMIT: requests.StopLimitOrderRequest,
        }
        if order.limit_price:
            fields["limit_price"] = _price(order.limit_price, order.symbol)
        if order.stop_price:
            fields["stop_price"] = _price(order.stop_price, order.symbol)
        try:
            answer = await in_thread(self._client.submit_order, kinds[order.type](**fields))
        except APIError as error:
            if error.status_code == 422 and "client_order_id" in str(error):
                # The library repeats a request that timed out, so the first one arrived
                found = await self.find_order(order, "")
                if found is not None:
                    return found
            if error.status_code is not None and 400 <= error.status_code < 500 and error.status_code != 429:
                return rejected(order, error.message)
            raise
        return self._parse(order, answer)

    @staticmethod
    def _time_in_force(order: Order, quantity: float) -> enums.TimeInForce:
        wanted = order.time_in_force
        if is_crypto(order.symbol):
            # Crypto has no day or fill-or-kill orders
            wanted = {TimeInForce.DAY: TimeInForce.GTC, TimeInForce.FOK: TimeInForce.IOC}.get(wanted, wanted)
        elif quantity != int(quantity):
            wanted = TimeInForce.DAY  # the only choice for fractional shares
        return enums.TimeInForce(wanted.name.lower())

    async def cancel(self, order: Order, venue_order_id: str) -> None:
        try:
            await in_thread(self._client.cancel_order_by_id, venue_order_id)
        except APIError as error:
            if error.status_code not in (404, 422):  # 422: already done
                raise

    async def find_order(self, order: Order, venue_order_id: str) -> VenueOrder | None:
        try:
            answer = await in_thread(self._client.get_order_by_client_id, order.client_order_id)
        except APIError as error:
            if error.status_code == 404:
                return None
            raise
        return self._parse(order, answer)

    async def order_changes(self, symbols: Sequence[str]) -> AsyncIterator[str]:
        self._require_keys()
        queue: asyncio.Queue[str] = asyncio.Queue()

        async def on_update(update: Any) -> None:
            queue.put_nowait(update.order.client_order_id)

        stream: Any = TradingStream(self._key or "", self._secret or "", paper=self.paper)
        stream.subscribe_trade_updates(on_update)
        task = asyncio.create_task(stream._run_forever())
        try:
            async for client_order_id in until_done(queue, [task]):
                yield client_order_id
        finally:
            await stream.close()

    def _parse(self, order: Order, answer: Any) -> VenueOrder:
        filled = float(answer.filled_qty or 0)
        average = float(answer.filled_avg_price or 0)
        commission = fee_quantity = 0.0
        if is_crypto(order.symbol):
            if order.side is Side.BUY:
                fee_quantity = filled * self._crypto_fee
            else:
                commission = filled * average * self._crypto_fee
        return VenueOrder(
            order.client_order_id,
            str(answer.id),
            STATUS.get(answer.status.value, OrderStatus.SUBMITTED),
            filled,
            average,
            commission,
            fee_quantity,
        )

    def _require_keys(self) -> None:
        if not self._key or not self._secret:
            raise VenueError("Set ALPACA_API_KEY and ALPACA_API_SECRET. A free paper account has both")

    def describe(self) -> str:
        return f"alpaca ({'paper account' if self.paper else 'REAL MONEY'})"


async def _reconnects(stream: Any) -> None:
    """Returns when the library opens a second connection. It doesn't say that prices were missed."""
    connect, connections, again = stream._start_ws, 0, asyncio.Event()

    async def counted() -> None:
        nonlocal connections
        connections += 1
        if connections > 1:
            again.set()
        await connect()

    stream._start_ws = counted
    await again.wait()


def _price(value: float, symbol: str) -> float:
    """Stocks above $1 trade in cents."""
    return round(value, 9 if is_crypto(symbol) else 2 if value >= 1 else 4)
