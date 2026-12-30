"""Orders through the real router and execution service in Docker, at prices made up here.

    pytest tests/integration

Needs Docker. Builds the images first, unless GAMMATRADE_NO_BUILD is set.
"""

import asyncio
import os
import subprocess
import time
import uuid
from pathlib import Path

import pytest

pytest.importorskip("redis")
os.environ["REDIS_PORT"] = "6399"

from gammatrade import CostConfig, Order, OrderStatus, OrderType, Side, Strategy, Tick
from gammatrade.live import LiveSession
from gammatrade.services import bus
from gammatrade.services import messages_pb2 as pb
from gammatrade.services.remote import RemotePrices, RemoteVenue

ROOT = Path(__file__).parents[2]
COMPOSE = ["docker", "compose", "-p", "gammatrade-test", "-f", str(ROOT / "docker-compose.yml"),
           "-f", str(ROOT / "tests" / "integration" / "compose.yml")]  # fmt: skip
SERVICES = ["redis", "router", "execution"]
A, B = "AAA/USD", "BBB/USD"


def compose(*args: str) -> None:
    done = subprocess.run([*COMPOSE, *args], cwd=ROOT, capture_output=True, text=True, encoding="utf-8")
    assert done.returncode == 0, done.stderr


@pytest.fixture(scope="module", autouse=True)
def stack():
    compose("down", "-v")
    compose("run", "--rm", "build", "strategies/rules.cpp")
    compose("up", "-d", *([] if os.getenv("GAMMATRADE_NO_BUILD") else ["--build"]), *SERVICES)
    yield
    compose("down", "-v", "-t", "2")


class Market:
    def __init__(self) -> None:
        self.redis = bus.connect()
        self.venue = RemoteVenue("paper", "test")

    async def price(self, symbol: str, price: float) -> None:
        tick = Tick(symbol, price, bus.now_ms())
        self.venue.note_price(tick)
        await self.redis.publish(bus.ticks("coinbase"), bus.tick_to_pb(tick))

    async def until(self, check, seconds: float = 20.0):
        """Repeat a coroutine function until its result is true."""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if result := await check():
                return result
            await asyncio.sleep(0.1)
        raise AssertionError("timed out")

    async def finished(self, order: Order):
        async def check():
            found = await self.venue.find_order(order, "")
            return found if found and found.status.is_final else None

        return await self.until(check)


@pytest.fixture
async def market():
    found = Market()
    await found.venue.connect()
    await found.venue.account([A])  # waits for the execution service

    async def listening():  # it has to have the prices before the first order
        for symbol in (A, B):
            await found.price(symbol, 100.0)
        return (await found.redis.pubsub_numsub(bus.ticks("coinbase")))[0][1]

    await found.until(listening)
    for symbol in (A, B):
        await found.price(symbol, 100.0)
    yield found
    await found.venue.close()
    await found.redis.aclose()


def order(quantity: float, side: Side = Side.BUY, symbol: str = A, **fields) -> Order:
    return Order(uuid.uuid4().hex, symbol, side, quantity, created_ms=bus.now_ms(), **fields)


async def test_an_order_is_filled_and_the_account_knows(market):
    before = (await market.venue.account([A])).positions.get(A, 0.0)
    wanted = order(10)
    await market.venue.submit(wanted)
    await market.price(A, 100.0)
    done = await market.finished(wanted)
    assert (done.status, done.filled_quantity) == (OrderStatus.FILLED, 10)
    assert done.average_price == pytest.approx(100, rel=0.001)
    assert (await market.venue.account([A])).positions[A] == pytest.approx(before + 10)


async def test_the_account_limit_refuses_what_a_strategy_allowed(market):
    answer = await market.venue.submit(order(300))
    assert answer.status is OrderStatus.REJECTED
    assert "account limits" in answer.message


async def test_a_rule_in_cpp_refuses_in_the_router(market):
    await market.price(B, 1.0)
    answer = await market.venue.submit(order(6000, symbol=B))
    assert answer.status is OrderStatus.REJECTED
    assert "more pieces than allowed" in answer.message
    await market.price(B, 100.0)


async def test_a_message_that_arrives_twice_trades_once(market):
    before = (await market.venue.account([B])).positions.get(B, 0.0)
    wanted = order(3, symbol=B)
    for _ in range(3):
        await market.venue._send(wanted, pb.OrderRequest.NEW)
    await market.until(lambda: market.venue.find_order(wanted, ""))
    await market.price(B, 100.0)
    await market.finished(wanted)
    await asyncio.sleep(1)
    await market.price(B, 100.0)
    await asyncio.sleep(1)
    assert (await market.venue.account([B])).positions[B] == pytest.approx(before + 3)


async def test_an_open_order_survives_restarts_of_both_services(market):
    wanted = order(5, type=OrderType.LIMIT, limit_price=90.0)
    await market.venue.submit(wanted)
    compose("restart", "-t", "2", "router", "execution")

    async def crossed():
        await market.price(A, 89.0)
        found = await market.venue.find_order(wanted, "")
        return found if found.status.is_final else None

    done = await market.until(crossed)
    assert (done.status, done.filled_quantity) == (OrderStatus.FILLED, 5)


async def test_orders_wait_while_the_router_is_down(market):
    compose("stop", "-t", "2", "router")
    wanted = order(1)
    await market.venue._send(wanted, pb.OrderRequest.NEW)
    assert await market.venue.find_order(wanted, "") is None
    compose("start", "router")

    async def filled():
        await market.price(A, 100.0)
        found = await market.venue.find_order(wanted, "")
        return found and found.status is OrderStatus.FILLED

    await market.until(filled)


async def test_old_orders_are_refused(market):
    wanted = order(1)
    request = pb.OrderRequest(
        client_order_id=wanted.client_order_id, strategy="test", venue="paper", symbol=A, side=1,
        quantity=1, reference_price=100, sent_ms=bus.now_ms() - 60_000,
    )  # fmt: skip
    await market.redis.xadd(bus.ORDERS, {"data": request.SerializeToString()})
    assert "too old" in (await market.finished(wanted)).message


async def test_halting_refuses_new_positions_until_resumed(market):
    await market.redis.set(bus.HALT, "maintenance")
    try:
        assert "maintenance" in (await market.venue.submit(order(1, symbol=B))).message
    finally:
        await market.redis.delete(bus.HALT)
    resting = order(1, symbol=B, type=OrderType.LIMIT, limit_price=50.0)
    assert (await market.venue.submit(resting)).status is not OrderStatus.REJECTED
    await market.venue.cancel(resting, "")
    assert (await market.finished(resting)).status is OrderStatus.CANCELLED


async def test_a_whole_session_with_a_stop_loss(market):
    class BuyOnce(Strategy):
        def on_start(self):
            self.bought = False

        def on_tick(self, tick):
            if not self.bought:
                self.bought = True
                self.buy(tick.symbol, 7, stop_loss=95)

    venue = RemoteVenue("paper", "stop-test")
    session = LiveSession(
        BuyOnce(), [B], RemotePrices("coinbase"), venue, costs=CostConfig(cash=10_000), warm_up=0
    )
    task = asyncio.create_task(session.run())

    def held(quantity: float, price: float):
        async def check():
            venue.note_price(Tick(B, price, bus.now_ms()))
            await market.price(B, price)
            return session.engine.position(B).quantity == quantity and session.strategy.bought

        return check

    async def account_quantity() -> float:
        await asyncio.sleep(1)
        account, _ = bus.account_from_pb(await market.redis.get(bus.account_key("paper")))
        return account.positions.get(B, 0.0)

    async def nothing_open():
        return not session.engine.open_orders()

    async def stop_waits():
        guards = [o for o in session.engine.open_orders() if o.type is OrderType.STOP]
        found = await venue.find_order(guards[0], "") if guards else None
        return found is not None and bool(found.venue_order_id)

    before = await account_quantity()
    try:
        await market.until(held(7, 100))
        await market.until(stop_waits)  # at the simulated account, on the other side of the router
        await market.until(held(0, 94))
        await market.until(nothing_open)
        assert (await account_quantity()) == pytest.approx(before)  # sold once, not twice
        assert session.engine.portfolio().realized_pnl == pytest.approx(-42, rel=0.02)
    finally:
        session.stop()
        await asyncio.wait_for(task, 15)
