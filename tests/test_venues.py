"""Venues with their network calls replaced by recorded answers."""

import asyncio
import json
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import ccxt
import pytest

from gammatrade.core.models import Order, OrderStatus, OrderType, Side, Tick, TimeInForce
from gammatrade.venues import VenueError, create_venue, venue_names
from gammatrade.venues.base import split_pair
from gammatrade.venues.ccxt import CcxtVenue
from gammatrade.venues.oanda import NotFound
from gammatrade.venues.paper import PaperVenue

BTC = "BTC/USD"
HOUR = 3_600_000


def order(side: Side = Side.BUY, quantity: float = 1.0, symbol: str = BTC, **fields) -> Order:
    return Order("id1", symbol, side, quantity, **fields)


def test_names():
    assert {"alpaca", "ib", "oanda", "yahoo"} <= set(venue_names()["built_in"])
    assert {"binance", "coinbase", "kraken"} <= set(venue_names()["ccxt"])
    with pytest.raises(ValueError, match="No venue called"):
        create_venue("nowhere")
    with pytest.raises(ValueError, match="No venue called"):
        create_venue("gemini")  # lacks what a session needs


def test_split_pair():
    assert split_pair("BTC/USDT:USDT") == ("BTC", "USDT")
    assert split_pair("AAPL") is None


# CCXT


@pytest.mark.parametrize(
    ("side", "answer", "expected"),
    [
        (Side.BUY, {"status": "open", "filled": 0}, (OrderStatus.SUBMITTED, 0, 0, 0, 0)),
        (
            Side.BUY,
            {"status": "open", "filled": 0.4, "average": 100},
            (OrderStatus.PARTIAL_FILL, 0.4, 100, 0, 0),
        ),
        (
            Side.BUY,
            {"status": "closed", "filled": 1, "cost": 100, "fee": {"cost": 0.5, "currency": "USD"}},
            (OrderStatus.FILLED, 1, 100, 0.5, 0),
        ),
        (
            Side.BUY,
            {"status": "closed", "filled": 1, "average": 100, "fees": [{"cost": 0.001, "currency": "BTC"}]},
            (OrderStatus.FILLED, 1, 100, 0, 0.001),
        ),
        (
            Side.SELL,
            {"status": "canceled", "filled": 0.5, "average": 100, "fees": [{"cost": 1, "currency": "BNB"}]},
            (OrderStatus.CANCELLED, 0.5, 100, 0, 0),
        ),
        # Filled, but the price isn't known yet: ask again
        (Side.BUY, {"status": "closed", "filled": 1}, (OrderStatus.SUBMITTED, 0, 0, 0, 0)),
    ],
)
def test_ccxt_answers(side, answer, expected):
    found = CcxtVenue("binance")._parse(order(side), {"id": "7", **answer})
    assert found.venue_order_id == "7"
    assert (
        found.status,
        found.filled_quantity,
        found.average_price,
        found.commission,
        found.fee_quantity,
    ) == expected


class FakeExchange:
    """The part of CCXT that placing orders uses."""

    options = {"createMarketBuyOrderRequiresPrice": True}
    has = {"fetchOrder": True, "fetchOpenOrders": True, "fetchClosedOrders": True, "createMarketOrder": True}

    def __init__(self):
        self.calls = []
        self.error = None
        self.asked = []
        self.finished = [
            {
                "id": "9",
                "clientOrderId": "id1",
                "status": "closed",
                "filled": 1,
                "average": 100,
                "fee": {"cost": 1},
            }
        ]

    async def fetch_order(self, order_id, symbol, params):
        self.asked.append((order_id, params))
        return self.finished[0]

    def market(self, symbol):
        return {"spot": True, "symbol": symbol, "base": "BTC", "quote": "USD"}

    def amount_to_precision(self, symbol, amount):
        return f"{amount:.4f}"

    def price_to_precision(self, symbol, price):
        return f"{price:.2f}"

    async def fetch_ticker(self, symbol):
        return {"last": 100.0}

    async def create_order(self, *args):
        if self.error:
            raise self.error
        self.calls.append(args)
        return {"id": "9", "status": "open"}

    async def fetch_open_orders(self, symbol, since):
        return []

    async def fetch_closed_orders(self, symbol, since):
        return self.finished

    fetchOpenOrders = fetch_open_orders
    fetchClosedOrders = fetch_closed_orders


@pytest.fixture
def exchange():
    venue = CcxtVenue("bitget")
    venue._client = FakeExchange()
    return venue


async def test_ccxt_orders(exchange):
    answer = await exchange.submit(order(quantity=1.23456))
    assert (answer.status, answer.venue_order_id) == (OrderStatus.SUBMITTED, "9")
    await exchange.submit(
        order(Side.SELL, type=OrderType.LIMIT, limit_price=99.999, time_in_force=TimeInForce.IOC)
    )
    buy, sell = exchange._client.calls
    assert buy == (BTC, "market", "buy", 1.2346, 100.0, {"clientOrderId": "id1"})
    assert sell == (BTC, "limit", "sell", 1.0, 100.0, {"clientOrderId": "id1", "timeInForce": "IOC"})


@pytest.mark.parametrize(
    ("name", "kind", "expected"),
    [("coinbase", OrderType.STOP_LIMIT, ("limit", 85.5)), ("kraken", OrderType.STOP, ("market", None))],
)
async def test_ccxt_stop_losses(name, kind, expected):
    venue = CcxtVenue(name)
    venue._client = FakeExchange()
    assert venue.stop_order_type(BTC, Side.SELL) is kind
    limit = 85.5 if kind is OrderType.STOP_LIMIT else 0.0
    stop = order(Side.SELL, type=kind, stop_price=90.001, limit_price=limit, reduce_only=True)
    assert venue.accepts(stop)
    await venue.submit(stop)
    _, sent_type, side, _, price, params = venue._client.calls[0]
    assert (sent_type, side, price, params["stopLossPrice"]) == (expected[0], "sell", expected[1], 90.0)


def test_kraken_gets_ids_it_takes():
    # At most 18 characters, or 32 as hex. Ours for stop losses are neither
    long_id = Order("x1a2b3c4dt1798416365849n12", BTC, Side.SELL, 1.0)
    assert re.fullmatch("[0-9a-f]{32}", CcxtVenue("kraken")._venue_client_id(long_id))


async def test_ccxt_refusals_and_lost_answers(exchange):
    exchange._client.error = ccxt.InsufficientFunds("not enough")
    answer = await exchange.submit(order())
    assert (answer.status, answer.message) == (OrderStatus.REJECTED, "not enough")
    # What CCXT makes of a Binance key that may read but not trade
    exchange._client.error = ccxt.DDoSProtection('binance {"code":-2015,"msg":"Invalid permissions"}')
    assert (await exchange.submit(order())).status is OrderStatus.REJECTED
    # Nobody knows if this one arrived, so it must not look like a refusal
    exchange._client.error = ccxt.RequestTimeout("slow")
    with pytest.raises(ccxt.RequestTimeout):
        await exchange.submit(order())
    found = await exchange.find_order(order(), "")
    assert (found.status, found.filled_quantity) == (OrderStatus.FILLED, 1)


@pytest.mark.parametrize(
    ("name", "setting"),
    [("binance", "clientOrderId"), ("coinbase", "client_order_id"), ("cryptocom", "client_oid")],
)
async def test_ccxt_finds_an_order_whose_answer_was_lost(name, setting):
    venue = CcxtVenue(name)
    venue._client = client = FakeExchange()
    await venue.submit(order(type=OrderType.LIMIT, limit_price=100))
    assert client.calls[0][-1] == {setting: "id1"}
    assert (await venue.find_order(order(), "")).status is OrderStatus.FILLED
    client.finished = []
    assert await venue.find_order(order(), "") is None
    # Methods that CCXT emulates know nothing of an earlier run, so their silence proves nothing
    client.has = {"fetchOpenOrders": True, "fetchClosedOrders": "emulated"}
    with pytest.raises(VenueError, match="can't say"):
        await venue.find_order(order(), "")


async def test_ccxt_bybit_needs_a_confirmation():
    venue = CcxtVenue("bybit")
    venue._client = FakeExchange()
    await venue.find_order(order(), "9")
    assert venue._client.asked == [("9", {"acknowledged": True})]


def test_gate_ids_fit_with_their_prefix():
    assert len(CcxtVenue("gate")._venue_client_id(order())) == 28


async def test_ccxt_needs_keys_to_trade(monkeypatch):
    for name in ("KRAKEN_API_KEY", "KRAKEN_API_SECRET"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(VenueError, match="KRAKEN_API_KEY and KRAKEN_API_SECRET"):
        await CcxtVenue("kraken").connect()


class FakeHistory:
    id = "fake"
    has = {"fetchOHLCV": True}
    timeframes = {"1h": "1h"}
    features = {"spot": {"fetchOHLCV": {"limit": 10}}}
    markets = {BTC: {"spot": True, "base": "BTC"}}

    def load_markets(self):
        return self.markets

    def fetch_ohlcv(self, symbol, timeframe, since, limit):
        first = -(-since // HOUR)
        return [[h * HOUR, h, h + 1, h - 1, h, 1] for h in range(first, first + limit) if h not in (13, 14)]


def test_ccxt_history_comes_in_pages():
    venue = CcxtVenue("kraken")
    venue._sync = FakeHistory()
    bars = venue.fetch_bars(BTC, "1h", 0, 30 * HOUR)
    assert [b.timestamp_ms // HOUR for b in bars] == [h for h in range(1, 31) if h not in (14, 15)]
    # The exchange has no 4h bars, so they are made from 1h ones
    four = venue.fetch_bars(BTC, "4h", 0, 8 * HOUR)
    assert [(b.timestamp_ms // HOUR, b.open, b.close, b.volume) for b in four] == [(4, 0, 3, 4), (8, 4, 7, 4)]
    with pytest.raises(VenueError, match=r"no market BTC/XYZ. Did you mean BTC/USD\?"):
        venue.fetch_bars("BTC/XYZ", "1h", 0, HOUR)
    assert CcxtVenue("kraken")._book_limit(20) == 25
    assert CcxtVenue("bybit")._book_limit(20) == 50


# Alpaca


@pytest.fixture
def alpaca(monkeypatch):
    pytest.importorskip("alpaca")
    monkeypatch.setenv("ALPACA_API_KEY", "k")
    monkeypatch.setenv("ALPACA_API_SECRET", "s")
    monkeypatch.delenv("ALPACA_CRYPTO_FEE_BPS", raising=False)
    venue = create_venue("alpaca")
    sent = []

    def submit_order(request):
        sent.append(request)
        return SimpleNamespace(
            id="1",
            filled_qty=str(request.qty),
            filled_avg_price="100",
            status=SimpleNamespace(value="filled"),
        )

    position = SimpleNamespace(symbol="BTCUSD", asset_class="crypto", qty="0.9975")
    venue._client = SimpleNamespace(
        submit_order=submit_order, get_all_positions=lambda: [position], sent=sent
    )
    return venue


async def test_alpaca_keeps_a_fee_in_coins(alpaca):
    answer = await alpaca.submit(order(quantity=2))
    assert answer.fee_quantity == pytest.approx(0.005)
    assert answer.commission == 0
    assert (await alpaca.submit(order(symbol="AAPL"))).fee_quantity == 0


async def test_alpaca_never_sells_more_coins_than_there_are(alpaca):
    await alpaca.submit(order(Side.SELL, 0.998))
    assert float(alpaca._client.sent[-1].qty) == 0.9975
    await alpaca.submit(order(Side.SELL, 5))  # not a rounding matter, so Alpaca has to refuse it
    assert float(alpaca._client.sent[-1].qty) == 5


async def test_alpaca_order_details(alpaca):
    await alpaca.submit(order(symbol="AAPL", quantity=1.5))
    assert alpaca._client.sent[-1].time_in_force.value == "day"  # fractional shares
    await alpaca.submit(order(symbol="AAPL", type=OrderType.LIMIT, limit_price=187.6543))
    assert alpaca._client.sent[-1].limit_price == 187.65
    assert alpaca._client.sent[-1].time_in_force.value == "gtc"
    assert not alpaca.supports(order(type=OrderType.STOP))
    assert alpaca.supports(order(symbol="AAPL", type=OrderType.STOP))


async def test_alpaca_stop_loss_for_shares(alpaca):
    stop = {"symbol": "AAPL", "type": OrderType.STOP, "stop_price": 90, "reduce_only": True}
    await alpaca.submit(order(Side.SELL, 10.5, **stop))
    sent = alpaca._client.sent[-1]
    assert (sent.qty, sent.time_in_force.value) == (10, "gtc")
    assert alpaca.keeps_stop("AAPL", 10.5)
    assert not alpaca.keeps_stop("AAPL", 0.5)


async def test_alpaca_order_that_arrived_twice(alpaca):
    from alpaca.common.exceptions import APIError

    accepted = alpaca._client.submit_order(SimpleNamespace(qty=1))
    text = json.dumps({"code": 40010001, "message": "client_order_id must be unique"})
    http = SimpleNamespace(response=SimpleNamespace(status_code=422))

    def refuse(request):
        raise APIError(text, http)

    alpaca._client.submit_order = refuse
    alpaca._client.get_order_by_client_id = lambda client_order_id: accepted
    assert (await alpaca.submit(order())).status is OrderStatus.FILLED


async def test_alpaca_tells_about_a_second_connection():
    alpaca_venue = pytest.importorskip("gammatrade.venues.alpaca")

    async def connect():
        pass

    stream = SimpleNamespace(_start_ws=connect)
    waiting = asyncio.create_task(alpaca_venue._reconnects(stream))
    await asyncio.sleep(0)
    await stream._start_ws()
    await asyncio.sleep(0)
    assert not waiting.done()
    await stream._start_ws()
    await asyncio.wait_for(waiting, 1)


# OANDA


@pytest.fixture
def oanda(monkeypatch):
    monkeypatch.setenv("OANDA_API_TOKEN", "t")
    monkeypatch.setenv("OANDA_ACCOUNT_ID", "a")
    venue = create_venue("oanda")
    venue.calls = []
    details = {"displayPrecision": 5, "tradeUnitsPrecision": 0, "minimumTradeSize": "1"}
    venue.answers = {}
    venue._instruments = {"EUR_USD": details}

    async def call(method, path, body=None):
        venue.calls.append((method, path, body))
        answer = venue.answers[path]
        if isinstance(answer, Exception):
            raise answer
        return json.loads(json.dumps(answer))

    venue._call = call
    return venue


EUR = "EUR/USD"
FILL = {"units": "-100", "price": "1.1", "commission": "0.2"}


async def test_oanda_orders(oanda):
    oanda.answers["orders"] = {"orderCreateTransaction": {"id": "5"}, "orderFillTransaction": FILL}
    answer = await oanda.submit(order(Side.SELL, 100.7, EUR))
    assert (answer.status, answer.venue_order_id, answer.filled_quantity) == (OrderStatus.FILLED, "5", 100)
    sent = oanda.calls[0][2]["order"]
    assert (sent["units"], sent["instrument"], sent["timeInForce"]) == ("-100", "EUR_USD", "FOK")

    oanda.answers["orders"] = {"orderCancelTransaction": {"reason": "INSUFFICIENT_MARGIN"}}
    assert (await oanda.submit(order(symbol=EUR, quantity=10))).message == "INSUFFICIENT_MARGIN"
    assert (await oanda.submit(order(symbol=EUR, quantity=0.5))).status is OrderStatus.REJECTED


async def test_oanda_uses_the_decimals_of_each_instrument(oanda):
    details = {"displayPrecision": 1, "tradeUnitsPrecision": 2, "minimumTradeSize": "0.01"}
    oanda.answers = {
        "instruments?instruments=NAS100_USD": {"instruments": [details]},
        "orders": {"orderCreateTransaction": {"id": "5"}},
    }
    await oanda.submit(order(Side.SELL, 0.259, "NAS100/USD", type=OrderType.LIMIT, limit_price=20123.46))
    sent = oanda.calls[-1][2]["order"]
    assert (sent["units"], sent["price"]) == ("-0.25", "20123.5")


async def test_oanda_finds_an_order_by_our_id(oanda):
    oanda.answers = {
        "orders/@id1": {"order": {"id": "5", "state": "FILLED", "fillingTransactionID": "6"}},
        "transactions/6": {"transaction": FILL},
    }
    assert (await oanda.find_order(order(symbol=EUR), "")).average_price == 1.1
    oanda.answers["orders/@id1"] = NotFound("not found")
    assert await oanda.find_order(order(symbol=EUR), "") is None
    oanda.answers["orders/@id1"] = VenueError("token expired")  # says nothing about the order
    with pytest.raises(VenueError):
        await oanda.find_order(order(symbol=EUR), "")


# Interactive Brokers


def _ib_commission(lib, commission):
    if commission is None:
        return lib.CommissionReport()
    if hasattr(lib.CommissionReport(), "commissionAndFees"):
        return lib.CommissionReport(execId="e", commissionAndFees=commission)
    return lib.CommissionReport(execId="e", commission=commission)


def ib_trade(status, *fills, log=(), quantity=10, seconds_ago=0):
    """What the client library hands out, with its own classes."""
    lib = pytest.importorskip("ib_async")
    at = datetime.now(UTC) - timedelta(seconds=seconds_ago)
    return lib.Trade(
        contract=lib.Stock("AAPL", "SMART", "USD"),
        order=lib.Order(orderId=1, permId=3, totalQuantity=Decimal(quantity), orderRef="id1"),
        orderStatus=lib.OrderStatus(status=status),
        fills=[
            lib.Fill(
                lib.Stock("AAPL", "SMART", "USD"),
                lib.Execution(shares=Decimal(shares), price=price),
                _ib_commission(lib, commission),
                at,
            )
            for shares, price, commission in fills
        ],
        log=[lib.TradeLogEntry(at, entry_status, text, code) for entry_status, text, code in log],
    )


def test_ib_adds_up_executions():
    pytest.importorskip("ib_async")
    from gammatrade.venues.ib import InteractiveBrokersVenue

    def parse(*args, **kwargs):
        return InteractiveBrokersVenue._parse(order(quantity=10, symbol="AAPL"), ib_trade(*args, **kwargs))

    done = parse("Filled", (4, 100.0, 0.5), (6, 110.0, 0.5))
    assert (done.status, done.filled_quantity, done.average_price, done.commission) == (
        OrderStatus.FILLED,
        10,
        106,
        1,
    )
    # The status can arrive before the last execution does, and an execution before its commission
    assert parse("Filled", (4, 100.0, 0.5)).status is OrderStatus.PARTIAL_FILL
    assert parse("Filled", (10, 100.0, None)).status is OrderStatus.PARTIAL_FILL
    assert parse("Filled", (10, 100.0, None), seconds_ago=60).status is OrderStatus.FILLED
    assert parse("Inactive").status is OrderStatus.REJECTED
    refused = parse("Cancelled", log=[("Cancelled", "no buying power", 201)])
    assert (refused.status, refused.message) == (OrderStatus.REJECTED, "no buying power")
    blocked = parse("Cancelled", log=[("Cancelled", "without having market data", 354)])
    assert (blocked.status, "Precautions" in blocked.message) == (OrderStatus.REJECTED, True)
    assert parse("Cancelled", log=[("Cancelled", "", 202)]).status is OrderStatus.CANCELLED


async def test_ib_v2_commission_and_post_only_compat(monkeypatch):
    pytest.importorskip("ib_async")
    from gammatrade.venues import ib as ib_mod

    now = datetime.now(UTC)
    v2_trade = SimpleNamespace(
        order=SimpleNamespace(orderId=1, permId=3, totalQuantity=10.0, orderRef="id1"),
        orderStatus=SimpleNamespace(status="Filled"),
        fills=[
            SimpleNamespace(
                execution=SimpleNamespace(shares=10.0, price=100.0),
                commissionReport=SimpleNamespace(execId="e", commission=1.25),
                time=now,
            )
        ],
        log=[],
    )
    parsed = ib_mod.InteractiveBrokersVenue._parse(order(quantity=10, symbol="AAPL"), v2_trade)
    assert parsed.commission == pytest.approx(1.25)

    venue = create_venue("ib")
    venue._ib = FakeIB()
    monkeypatch.setattr(ib_mod, "_IB_HAS_POST_ONLY", False)
    po = order(symbol="AAPL", quantity=1, type=OrderType.LIMIT, limit_price=100.0, post_only=True)
    assert not venue.supports(po)
    ans = await venue.submit(po)
    assert ans.status is OrderStatus.REJECTED
    assert "ib_async>=3" in ans.message


class FakeIB:
    """The calls that placing an order makes."""

    def __init__(self, price=100.0, tick=0.01):
        self.price, self.tick, self.placed = price, tick, []

    def isConnected(self):
        return True

    async def qualifyContractsAsync(self, contract):
        return [contract]

    async def reqContractDetailsAsync(self, contract):
        return [SimpleNamespace(minTick=self.tick)]

    async def reqTickersAsync(self, contract):
        return [SimpleNamespace(marketPrice=lambda: self.price)]

    def placeOrder(self, contract, request):
        self.placed.append(request)
        return ib_trade("Submitted")


async def test_ib_orders():
    pytest.importorskip("ib_async")
    venue = create_venue("ib")
    venue._ib = ib = FakeIB(tick=0.0001)
    assert (await venue.submit(order(symbol="AAPL", quantity=0.5))).status is OrderStatus.REJECTED
    limit = {"type": OrderType.LIMIT, "limit_price": 187.6543}
    assert (await venue.submit(order(symbol="AAPL", quantity=3.7, **limit))).venue_order_id == "3"
    sent = ib.placed[-1]
    assert (sent.totalQuantity, sent.orderType, sent.lmtPrice) == (3, "LMT", Decimal("187.65"))

    # Crypto has no market orders for a quantity
    ib.tick = 0.25
    await venue.submit(order(quantity=0.01))
    sent = ib.placed[-1]
    assert (sent.totalQuantity, sent.orderType, sent.tif) == (Decimal("0.01"), "LMT", "IOC")
    assert sent.lmtPrice == 101
    assert venue.stop_order_type(BTC, Side.SELL) is None


async def test_ib_counts_currencies_by_their_balance():
    """Its list of positions showed -1000 EUR on a paper account, after buying and selling 1000."""
    ib_async = pytest.importorskip("ib_async")
    venue = create_venue("ib")
    venue._ib = ib = FakeIB()

    def row(tag, value, currency="USD"):
        return ib_async.AccountValue("DU1", tag, value, currency, "")

    async def summary():
        return [
            row("NetLiquidation", "10000"),
            row("TotalCashValue", "9000"),
            row("GrossPositionValue", "500"),
            row("$LEDGER-CashBalance", "1000.00", "EUR"),
            row("$LEDGER-ExchangeRate", "1.1", "EUR"),
        ]

    euro = ib_async.Forex("EURUSD", conId=1)
    apple = ib_async.Stock("AAPL", "SMART", "USD", conId=2)
    ib.accountSummaryAsync = summary
    ib.positions = lambda: [
        ib_async.Position("DU1", c, Decimal(n), 1.0) for c, n in ((euro, -1000), (apple, 5))
    ]
    venue._contracts = {"EUR/USD": euro, "AAPL": apple}
    account = await venue.account(["EUR/USD", "AAPL"])
    assert account.positions == {"EUR/USD": 1000, "AAPL": 5}
    assert account.exposure == pytest.approx(1600)
    with pytest.raises(VenueError, match="quoted in JPY"):
        await venue.account(["USD/JPY"])


async def test_ib_client_ids(monkeypatch):
    """Prices use any id, so that they never get in the way of a program that trades."""
    ib_async = pytest.importorskip("ib_async")
    used, refuse = [], False

    async def connect(self, host, port, clientId, timeout):
        used.append(clientId)
        if refuse:
            self.errorEvent.emit(-1, 326, "client id is already in use", None)
            raise ConnectionError("refused")

    monkeypatch.setattr(ib_async.IB, "connectAsync", connect)
    monkeypatch.setattr(ib_async.IB, "isConnected", lambda self: True)
    monkeypatch.setattr(ib_async.IB, "managedAccounts", lambda self: ["DU1"])
    monkeypatch.setattr("gammatrade.venues.ib._disconnect", lambda ib: None)
    venue = create_venue("ib")
    await venue._open()
    await venue.connect()
    assert used[0] != 17
    assert used[1:] == [17]
    refuse = True
    with pytest.raises(ConnectionError, match="IB_CLIENT_ID"):
        await create_venue("ib").connect()


@pytest.mark.parametrize(
    ("text", "fails"), [("HMDS query returned no data", False), ("not subscribed", True)]
)
def test_ib_empty_history(monkeypatch, text, fails):
    ib_async = pytest.importorskip("ib_async")
    from gammatrade.venues.ib import InteractiveBrokersVenue

    async def login(self, client_id):
        ib = ib_async.IB()

        async def qualify(contract):
            return [contract]

        async def history(contract, **_):
            ib.errorEvent.emit(5, 162, text, contract)
            return []

        ib.qualifyContractsAsync, ib.reqHistoricalDataAsync = qualify, history
        return ib

    monkeypatch.setattr(InteractiveBrokersVenue, "_login", login)
    monkeypatch.setattr("gammatrade.venues.ib._disconnect", lambda ib: None)
    venue = create_venue("ib")
    if fails:
        with pytest.raises(VenueError, match="not subscribed"):
            venue.fetch_bars("AAPL", "1m", 0, 60_000)
    else:
        assert venue.fetch_bars("AAPL", "1m", 0, 60_000) == []


async def test_ib_announces_changes():
    ib_async = pytest.importorskip("ib_async")
    venue = create_venue("ib")
    venue._ib = ib = ib_async.IB()
    ib.isConnected = lambda: True
    heard = venue.order_changes(["AAPL"])
    waiting = asyncio.create_task(anext(heard))
    await asyncio.sleep(0.01)
    ib.orderStatusEvent.emit(ib_trade("Filled"))
    assert await asyncio.wait_for(waiting, 1) == ib_trade("Filled").order.orderRef
    await heard.aclose()
    assert len(ib.orderStatusEvent) == len(ib.commissionReportEvent) == 0


# Simulated account


async def test_paper_account():
    venue = PaperVenue(SimpleNamespace(name="x"), [BTC])
    venue.on_tick(Tick(BTC, 100, 1))
    await venue.submit(order(quantity=5))
    venue.on_tick(Tick(BTC, 100, 2))
    found = await venue.find_order(order(), "")
    assert found.status is OrderStatus.FILLED
    assert found.commission > 0
    account = await venue.account([BTC])
    assert account.positions == {BTC: 5}
    assert account.exposure == pytest.approx(500)
