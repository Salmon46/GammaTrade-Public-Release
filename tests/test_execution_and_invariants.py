"""Tests for engine invariants, FIX 4.4 sessions, execution algorithms, routing, and live recovery."""

from __future__ import annotations

import asyncio
import json
import math
import subprocess
from collections.abc import AsyncIterator, Sequence
from pathlib import Path

import pytest
from fix_mock import MockFixAcceptor
from hypothesis import given, settings
from hypothesis import strategies as st

from gammatrade import (
    Bar,
    BookLevel,
    CostConfig,
    InstrumentSpec,
    Order,
    OrderBook,
    OrderStatus,
    OrderType,
    RiskConfig,
    Side,
    Strategy,
    Tick,
    backtest,
)
from gammatrade.core.engine import Engine
from gammatrade.core.models import RejectReason
from gammatrade.data import synthetic_bars
from gammatrade.execution import POV, TWAP, VWAP, AlgoExecutor
from gammatrade.live import LiveSession, SessionStore
from gammatrade.venues.base import Account, Venue, VenueError, VenueOrder
from gammatrade.venues.fix import FixVenue, fix_frame, verify_fix_frame_cpp
from gammatrade.venues.routing import DepthAwareRouter, Offer
from gammatrade.verify import DataSnooping, Lab, PortfolioLab


@settings(max_examples=40, deadline=None)
@given(
    actions=st.lists(
        st.tuples(
            st.sampled_from(["tick", "buy_mkt", "sell_mkt", "buy_lim", "amend", "cancel"]),
            st.floats(min_value=50.0, max_value=200.0, allow_nan=False, allow_infinity=False),
            st.floats(min_value=0.1, max_value=5.0, allow_nan=False, allow_infinity=False),
        ),
        min_size=5,
        max_size=35,
    )
)
def test_hypothesis_engine_accounting_invariants(actions: list[tuple[str, float, float]]) -> None:
    """Verify cash + mark-to-market positions == equity and PnL conservation under random actions."""
    initial = 50_000.0
    engine = Engine(
        CostConfig(cash=initial, commission_bps=5.0, slippage_bps=2.0),
        RiskConfig(allow_short=True, max_leverage=2.0),
    )
    engine.register_instrument(
        InstrumentSpec(
            "BTC/USD", tick_size=0.01, lot_size=0.01, min_notional=1.0, maker_fee_bps=2.0, taker_fee_bps=6.0
        )
    )
    ts = 1_700_000_000_000
    engine.on_tick(Tick("BTC/USD", 100.0, ts, 99.9, 100.1))
    open_ids: list[str] = []

    for idx, (kind, price, qty) in enumerate(actions):
        ts += 1000
        cid = f"h-{idx}"
        if kind == "tick":
            engine.on_tick(Tick("BTC/USD", price, ts, price * 0.999, price * 1.001))
        elif kind == "buy_mkt":
            engine.submit(Order(cid, "BTC/USD", Side.BUY, qty, OrderType.MARKET, created_ms=ts))
        elif kind == "sell_mkt":
            engine.submit(Order(cid, "BTC/USD", Side.SELL, qty, OrderType.MARKET, created_ms=ts))
        elif kind == "buy_lim":
            rep = engine.submit(
                Order(cid, "BTC/USD", Side.BUY, qty, OrderType.LIMIT, limit_price=price * 0.95, created_ms=ts)
            )
            if not rep.status.is_final:
                open_ids.append(cid)
        elif kind == "amend" and open_ids:
            engine.amend(open_ids[-1], quantity=max(0.05, qty * 0.5), limit_price=price * 0.96)
        elif kind == "cancel" and open_ids:
            engine.cancel(open_ids.pop())

        port = engine.portfolio()
        positions = engine.positions()
        mtm = sum(p.quantity * p.last_price for p in positions)
        assert math.isclose(port.cash + mtm, port.equity, rel_tol=1e-6, abs_tol=1e-4)
        assert math.isclose(
            initial + port.realized_pnl + port.unrealized_pnl - port.commission,
            port.equity,
            rel_tol=1e-6,
            abs_tol=1e-3,
        )


def test_instrument_quantization_amend_post_only_and_risk_guards() -> None:
    engine = Engine(
        CostConfig(cash=100_000.0, commission_bps=5.0, slippage_bps=0.0),
        RiskConfig(max_price_deviation_pct=0.05, max_staleness_ms=2_000),
    )
    engine.register_instrument(
        InstrumentSpec(
            "BTC/USD", tick_size=0.5, lot_size=0.01, min_notional=50.0, maker_fee_bps=1.0, taker_fee_bps=8.0
        )
    )
    book = OrderBook(
        "BTC/USD",
        10_000,
        bids=(BookLevel(100.0, 5.0),),
        asks=(BookLevel(101.0, 5.0),),
        sequence=1,
    )
    engine.on_book(book)

    fat = engine.submit(
        Order("fat", "BTC/USD", Side.BUY, 1.0, OrderType.LIMIT, limit_price=120.0, created_ms=10_100)
    )
    assert fat.reject_reason is RejectReason.PRICE_COLLAR

    cross = engine.submit(
        Order(
            "cross",
            "BTC/USD",
            Side.BUY,
            1.0,
            OrderType.LIMIT,
            limit_price=101.0,
            post_only=True,
            created_ms=10_100,
        )
    )
    assert cross.reject_reason is RejectReason.POST_ONLY

    rest = engine.submit(
        Order(
            "r1",
            "BTC/USD",
            Side.BUY,
            1.009,
            OrderType.LIMIT,
            limit_price=100.2,
            post_only=True,
            created_ms=10_100,
        )
    )
    assert rest.status is OrderStatus.SUBMITTED
    assert math.isclose(rest.quantity, 1.00)

    am = engine.amend("r1", quantity=0.609)
    assert am is not None and math.isclose(am.quantity, 0.60)

    _, gap1 = engine.on_book_delta("BTC/USD", Side.BUY, 100.0, 2.0, sequence=2, timestamp_ms=10_200)
    assert not gap1
    _, gap2 = engine.on_book_delta("BTC/USD", Side.BUY, 100.0, 0.0, sequence=5, timestamp_ms=10_300)
    assert gap2

    stale = engine.submit(Order("st", "BTC/USD", Side.BUY, 1.0, OrderType.MARKET, created_ms=20_000))
    assert stale.reject_reason is RejectReason.STALE_DATA


@pytest.mark.asyncio
async def test_fix44_hardened_session_persistence_amend_and_status(tmp_path: Path) -> None:
    acceptor = MockFixAcceptor(fill_price=250.0)
    port = await acceptor.start()
    seq_file = tmp_path / "fix_seq.json"
    venue = FixVenue(
        host="127.0.0.1",
        port=port,
        sender_comp_id="GT_CLIENT",
        target_comp_id="GT_EXCH",
        heart_bt_int=5,
        initial_cash=10_000.0,
        seq_store_path=seq_file,
    )
    try:
        await venue.connect()
        mkt = Order("ord-mkt", "ETH/USD", Side.BUY, 4.0, OrderType.MARKET, created_ms=1_700_000_000_000)
        vo = await venue.submit(mkt)
        assert vo.status is OrderStatus.FILLED
        acct = await venue.account(["ETH/USD"])
        assert math.isclose(acct.cash, 9_000.0)
        assert math.isclose(acct.positions["ETH/USD"], 4.0)

        lim = Order("ord-lim", "ETH/USD", Side.BUY, 2.0, OrderType.LIMIT, limit_price=200.0)
        vo_lim = await venue.submit(lim)
        assert vo_lim.status is OrderStatus.SUBMITTED

        amended_ord = Order("ord-lim", "ETH/USD", Side.BUY, 1.5, OrderType.LIMIT, limit_price=205.0)
        vo_rep = await venue.amend(amended_ord, replace_id="ord-lim-v2")
        assert vo_rep.client_order_id == "ord-lim"

        found = await venue.find_order(
            amended_ord,
            vo_rep.venue_order_id,
        )
        assert found is not None and found.client_order_id == "ord-lim"

        await venue.cancel(amended_ord, vo_lim.venue_order_id)
        await asyncio.sleep(0.05)
        assert {"A", "D", "G", "H", "F"}.issubset(set(acceptor.received_types))
    finally:
        await venue.close()
        await acceptor.stop()

    saved = json.loads(seq_file.read_text(encoding="utf-8"))
    assert saved["out_seq"] > 4
    assert saved["in_seq"] > 4


@pytest.mark.asyncio
async def test_fix44_live_session_amend_tracks_fill_and_status_timeout(tmp_path: Path) -> None:
    acceptor = MockFixAcceptor(fill_price=210.0)
    port = await acceptor.start()
    venue = FixVenue(
        host="127.0.0.1",
        port=port,
        sender_comp_id="GT_LIVE",
        target_comp_id="GT_EXCH",
        heart_bt_int=10,
        initial_cash=20_000.0,
        seq_store_path=tmp_path / "fix_live_seq.json",
    )

    class _TickSource(Venue):
        name = "ticks"
        trades = False

        def fetch_bars(self, symbol: str, timeframe: str, start_ms: int, end_ms: int) -> Sequence[Bar]:
            return []

        async def stream(self, symbols: Sequence[str]) -> AsyncIterator[Tick]:
            yield Tick(symbols[0], 210.0, 1_700_000_001_000, 209.5, 210.5, 1.0)
            await asyncio.sleep(2.0)

        async def account(self, symbols: Sequence[str]) -> Account:
            return Account(20_000.0, 20_000.0, {})

        async def submit(self, order: Order) -> VenueOrder:
            raise NotImplementedError

        async def cancel(self, order: Order, venue_order_id: str) -> None:
            raise NotImplementedError

        async def find_order(self, order: Order, venue_order_id: str) -> VenueOrder | None:
            return None

    class _LimitBuyer(Strategy):
        def on_bar(self, bar: Bar) -> None:
            pass

        def on_tick(self, tick: Tick) -> None:
            if not self.open_orders(tick.symbol) and not self.position(tick.symbol).is_open:
                self.buy(tick.symbol, 2.0, limit=190.0)

    session = LiveSession(
        _LimitBuyer(),
        ["ETH/USD"],
        prices=_TickSource(),
        venue=venue,
        costs=CostConfig(cash=20_000.0),
        store=SessionStore("fix-amend", path=tmp_path / "fix_amend.db"),
        warm_up=0,
    )

    async def drive() -> None:
        try:
            for _ in range(40):
                if session._orders and next(iter(session._orders.values())).sent:
                    break
                await asyncio.sleep(0.025)
            assert len(session._orders) == 1
            orig_id = next(iter(session._orders))
            # Amend via LiveSession.amend() so both tracked.order and engine.open_orders() update on confirm
            session.amend(orig_id, quantity=1.5, limit_price=205.0)
            for _ in range(40):
                oo = session.engine.open_orders()
                if oo and math.isclose(oo[0].quantity, 1.5) and math.isclose(oo[0].limit_price, 205.0):
                    break
                await asyncio.sleep(0.025)
            oo = session.engine.open_orders()
            assert (
                len(oo) == 1 and math.isclose(oo[0].quantity, 1.5) and math.isclose(oo[0].limit_price, 205.0)
            )
            # Broker fills the amended order under the new wire ClOrdID
            new_wire_id = venue._latest_wire_id[orig_id]
            assert new_wire_id != orig_id
            await acceptor.fill_open_order(new_wire_id, fill_price=205.0)
            for _ in range(40):
                if math.isclose(session.engine.position("ETH/USD").quantity, 1.5):
                    break
                await asyncio.sleep(0.025)
        finally:
            session.stop()

    try:
        driver = asyncio.create_task(drive())
        await session.run()
        await driver
        assert math.isclose(session.engine.position("ETH/USD").quantity, 1.5)

        # Unanswered OrderStatusRequest (35=H) for an unknown order must raise TimeoutError, not return None
        await venue.connect()
        acceptor.drop_status_requests = True
        with pytest.raises(TimeoutError):
            await venue.find_order(
                Order("unacked-ghost", "ETH/USD", Side.BUY, 1.0, OrderType.MARKET),
                "",
            )
    finally:
        await venue.close()
        await acceptor.stop()


@pytest.mark.asyncio
async def test_fix44_rejected_amend_preserves_wire_id_and_remains_cancellable(tmp_path: Path) -> None:
    acceptor = MockFixAcceptor(fill_price=210.0, reject_amends=True)
    port = await acceptor.start()
    venue = FixVenue(
        host="127.0.0.1",
        port=port,
        sender_comp_id="GT_REJ",
        target_comp_id="GT_EXCH",
        heart_bt_int=10,
        initial_cash=20_000.0,
        seq_store_path=tmp_path / "fix_rej_seq.json",
    )

    class _TickSource(Venue):
        name = "ticks"
        trades = False

        def fetch_bars(self, symbol: str, timeframe: str, start_ms: int, end_ms: int) -> Sequence[Bar]:
            return []

        async def stream(self, symbols: Sequence[str]) -> AsyncIterator[Tick]:
            yield Tick(symbols[0], 210.0, 1_700_000_001_000, 209.5, 210.5, 1.0)
            await asyncio.sleep(2.0)

        async def account(self, symbols: Sequence[str]) -> Account:
            return Account(20_000.0, 20_000.0, {})

        async def submit(self, order: Order) -> VenueOrder:
            raise NotImplementedError

        async def cancel(self, order: Order, venue_order_id: str) -> None:
            raise NotImplementedError

        async def find_order(self, order: Order, venue_order_id: str) -> VenueOrder | None:
            return None

    class _LimitBuyer(Strategy):
        def on_bar(self, bar: Bar) -> None:
            pass

        def on_tick(self, tick: Tick) -> None:
            if not self.open_orders(tick.symbol) and not self.position(tick.symbol).is_open:
                self.buy(tick.symbol, 2.0, limit=190.0)

    session = LiveSession(
        _LimitBuyer(),
        ["ETH/USD"],
        prices=_TickSource(),
        venue=venue,
        costs=CostConfig(cash=20_000.0),
        store=SessionStore("fix-rej", path=tmp_path / "fix_rej.db"),
        warm_up=0,
    )

    async def drive() -> None:
        try:
            for _ in range(40):
                if session._orders and next(iter(session._orders.values())).sent:
                    break
                await asyncio.sleep(0.025)
            assert len(session._orders) == 1
            orig_id = next(iter(session._orders))

            # Attempt amend; strict acceptor rejects with 35=9
            session.amend(orig_id, quantity=1.5, limit_price=205.0)
            for _ in range(40):
                if "9" in acceptor.received_types or venue.rejects:
                    break
                await asyncio.sleep(0.025)
            await asyncio.sleep(0.05)

            # Original wire ID, tracked order, and engine open_orders() must all remain untouched
            assert venue._latest_wire_id.get(orig_id, orig_id) == orig_id
            assert orig_id in session._orders
            assert math.isclose(session._orders[orig_id].order.quantity, 2.0)
            assert math.isclose(session._orders[orig_id].order.limit_price, 190.0)
            oo = session.engine.open_orders()
            assert (
                len(oo) == 1 and math.isclose(oo[0].quantity, 2.0) and math.isclose(oo[0].limit_price, 190.0)
            )

            checked = await venue.find_order(session._orders[orig_id].order, "")
            assert checked is not None and checked.status is OrderStatus.SUBMITTED

            session.cancel(orig_id)
            for _ in range(40):
                if orig_id not in session._orders:
                    break
                await asyncio.sleep(0.025)
            assert orig_id not in session._orders
            assert acceptor._orders[orig_id]["status"] == "4"
        finally:
            session.stop()

    try:
        driver = asyncio.create_task(drive())
        await session.run()
        await driver
    finally:
        await venue.close()
        await acceptor.stop()


def test_fix44_malformed_frames_rejected_cleanly() -> None:
    bad_frames = [
        b"",
        b"8=FIX.4.2\x019=5\x0135=0\x0110=000\x01",
        b"8=FIX.4.4\x019=999\x0135=0\x0110=000\x01",
        fix_frame("0", [(34, "1")])[:-4] + b"999\x01",
    ]
    for frame in bad_frames:
        with pytest.raises(VenueError):
            verify_fix_frame_cpp(frame)


def test_execution_algos_twap_vwap_pov_and_state_persistence() -> None:
    class AlgoStrategy(Strategy):
        def on_start(self) -> None:
            self.exec = AlgoExecutor(self)
            self.exec.submit(TWAP("BTC/USD", Side.BUY, 10.0, slices=5))
            self.exec.submit(VWAP("BTC/USD", Side.BUY, 10.0, profile=(0.2, 0.3, 0.5)))
            self.exec.submit(POV("BTC/USD", Side.BUY, 5.0, participation_rate=0.01))

        def on_bar(self, bar: Bar) -> None:
            self.exec.on_bar(bar)

        def on_order(self, report) -> None:  # type: ignore[no-untyped-def]
            self.exec.on_order(report)

    bars = [
        Bar("BTC/USD", 1_700_000_000_000 + i * 60_000, 100.0, 101.0, 99.0, 100.0, volume=200.0)
        for i in range(12)
    ]
    strat = AlgoStrategy()
    res = backtest(strat, bars, costs=CostConfig(cash=100_000.0, commission_bps=0.0, slippage_bps=0.0))
    pos = next(p for p in res.positions if p.symbol == "BTC/USD")
    assert math.isclose(pos.quantity, 25.0, rel_tol=1e-4)
    assert not strat.exec.active

    # Crash/resume with an open unfilled broker child order must not over-buy
    from gammatrade.core.models import Report

    twap = TWAP("BTC/USD", Side.BUY, 10.0, slices=4)
    s1 = twap.next_slice(bars[0])
    assert s1 is not None and math.isclose(s1.quantity, 2.5)
    twap.register_child(
        Report(
            client_order_id="child-1",
            symbol="BTC/USD",
            side=Side.BUY,
            status=OrderStatus.SUBMITTED,
            quantity=s1.quantity,
            filled_quantity=0.0,
            last_quantity=0.0,
            last_price=0.0,
            average_price=0.0,
            commission=0.0,
            realized_pnl=0.0,
            timestamp_ms=bars[0].timestamp_ms,
        )
    )
    state = twap.save_state()

    reloaded = TWAP("BTC/USD", Side.BUY, 10.0, slices=4)
    reloaded.load_state(state)
    total_dispatched = s1.quantity
    # Subsequent bars dispatch remaining slices while child-1 is still open at the broker
    for i in range(1, 8):
        sl = reloaded.next_slice(bars[i])
        if sl is not None:
            cid = f"child-{i + 1}"
            rep_fill = Report(
                client_order_id=cid,
                symbol="BTC/USD",
                side=Side.BUY,
                status=OrderStatus.FILLED,
                quantity=sl.quantity,
                filled_quantity=sl.quantity,
                last_quantity=sl.quantity,
                last_price=100.0,
                average_price=100.0,
                commission=0.0,
                realized_pnl=0.0,
                timestamp_ms=bars[i].timestamp_ms,
            )
            reloaded.register_child(rep_fill)
            total_dispatched += sl.quantity
    # Finally child-1 from before restart fills
    reloaded.on_report(
        Report(
            client_order_id="child-1",
            symbol="BTC/USD",
            side=Side.BUY,
            status=OrderStatus.FILLED,
            quantity=2.5,
            filled_quantity=2.5,
            last_quantity=2.5,
            last_price=100.0,
            average_price=100.0,
            commission=0.0,
            realized_pnl=0.0,
            timestamp_ms=bars[8].timestamp_ms,
        )
    )
    assert math.isclose(total_dispatched, 10.0)
    assert math.isclose(reloaded.filled_quantity, 10.0)
    assert reloaded.done
    assert reloaded.next_slice(bars[8]) is None


def test_depth_aware_router_choose_and_split() -> None:
    router = DepthAwareRouter(fees_bps="thin=5, deep=10")
    # 'thin' has slightly better top ask (100.0) but tiny size (1.0), then jumps to 110.0
    thin_book = OrderBook("BTC/USD", 1, asks=(BookLevel(100.0, 1.0), BookLevel(110.0, 20.0)))
    deep_book = OrderBook("BTC/USD", 1, asks=(BookLevel(100.5, 10.0), BookLevel(100.6, 10.0)))
    offers = [Offer("thin", ask=100.0, book=thin_book), Offer("deep", ask=100.5, book=deep_book)]

    large = Order("o1", "BTC/USD", Side.BUY, 5.0)
    assert router.choose(large, offers) == "deep"

    splits = dict(router.split(large, offers))
    assert math.isclose(splits["thin"], 1.0)
    assert math.isclose(splits["deep"], 4.0)


class _BookAndReconcileVenue(Venue):
    name = "mock_l2"
    trades = True

    def __init__(self, venue_pos: float = 0.0) -> None:
        self.venue_pos = venue_pos
        self.submitted: list[Order] = []

    def fetch_bars(self, symbol: str, timeframe: str, start_ms: int, end_ms: int) -> Sequence[Bar]:
        return []

    async def stream(self, symbols: Sequence[str]) -> AsyncIterator[Tick]:
        yield Tick(symbols[0], 100.0, 1_700_000_001_000, 99.5, 100.5, 1.0)
        await asyncio.sleep(0.3)

    async def stream_order_books(self, symbols: Sequence[str], depth: int = 20) -> AsyncIterator[OrderBook]:
        yield OrderBook(
            symbols[0],
            1_700_000_001_100,
            bids=(BookLevel(99.5, 5.0),),
            asks=(BookLevel(100.5, 5.0),),
            sequence=1,
        )
        await asyncio.sleep(0.3)

    async def account(self, symbols: Sequence[str]) -> Account:
        return Account(equity=10_000.0, cash=10_000.0, positions={symbols[0]: self.venue_pos})

    async def submit(self, order: Order) -> VenueOrder:
        self.submitted.append(order)
        return VenueOrder(
            order.client_order_id, f"v-{len(self.submitted)}", OrderStatus.FILLED, order.quantity, 100.0
        )

    async def cancel(self, order: Order, venue_order_id: str) -> None:
        return None

    async def find_order(self, order: Order, venue_order_id: str) -> VenueOrder | None:
        return None


@pytest.mark.asyncio
async def test_live_session_l2_streaming_and_wal_intents(tmp_path: Path) -> None:
    seen_books: list[OrderBook] = []

    class BookWatcher(Strategy):
        def on_bar(self, bar: Bar) -> None:
            pass

        def on_book(self, book: OrderBook) -> None:
            seen_books.append(book)
            if len(seen_books) == 1:
                self.buy(book.symbol, 1.0)

    venue = _BookAndReconcileVenue(venue_pos=0.0)
    db_path = tmp_path / "wal.db"
    store = SessionStore("l2-wal-test", path=db_path)
    session = LiveSession(
        BookWatcher(),
        ["BTC/USD"],
        prices=venue,
        venue=venue,
        costs=CostConfig(cash=1_000.0),
        store=store,
        warm_up=0,
        stream_books=True,
    )

    async def stop_soon() -> None:
        await asyncio.sleep(0.15)
        session.stop()

    stopper = asyncio.create_task(stop_soon())
    await session.run()
    await stopper

    assert len(seen_books) >= 1
    assert len(venue.submitted) == 1
    check_store = SessionStore("l2-wal-test", path=db_path)
    assert check_store.pending_intents() == []
    check_store.close()


@pytest.mark.asyncio
async def test_live_session_reconcile_policy_adopt(tmp_path: Path) -> None:
    class Idle(Strategy):
        def on_bar(self, bar: Bar) -> None:
            pass

    db_path = tmp_path / "rec.db"
    # First run: buy 2 units and stop with position open
    v1 = _BookAndReconcileVenue(venue_pos=2.0)

    class BuyOnce(Strategy):
        def on_bar(self, bar: Bar) -> None:
            pass

        def on_tick(self, tick: Tick) -> None:
            if not self.position(tick.symbol).is_open:
                self.buy(tick.symbol, 2.0)

    s1 = LiveSession(
        BuyOnce(),
        ["BTC/USD"],
        prices=v1,
        venue=v1,
        costs=CostConfig(cash=1_000.0),
        store=SessionStore("rec", path=db_path),
        warm_up=0,
    )
    t1 = asyncio.create_task(asyncio.sleep(0.12))
    t1.add_done_callback(lambda _: s1.stop())
    await s1.run()

    # Second run: venue externally liquidated position to 0.5; 'adopt' aligns and credits cash
    v2 = _BookAndReconcileVenue(venue_pos=0.5)
    s2 = LiveSession(
        Idle(),
        ["BTC/USD"],
        prices=v2,
        venue=v2,
        costs=CostConfig(cash=1_000.0),
        store=SessionStore("rec", path=db_path),
        warm_up=0,
        reconcile_policy="adopt",
    )
    t2 = asyncio.create_task(asyncio.sleep(0.1))
    t2.add_done_callback(lambda _: s2.stop())
    await s2.run()
    assert math.isclose(s2.engine.position("BTC/USD").quantity, 0.5)
    assert math.isclose(s2.engine.portfolio().cash, 950.0)
    assert math.isclose(s2.engine.equity(), 1_000.0)

    # Third run: remaining 0.5 sold by hand at venue; cash returns to 1000 with no phantom loss
    v3 = _BookAndReconcileVenue(venue_pos=0.0)
    s3 = LiveSession(
        Idle(),
        ["BTC/USD"],
        prices=v3,
        venue=v3,
        costs=CostConfig(cash=1_000.0),
        store=SessionStore("rec", path=db_path),
        warm_up=0,
        reconcile_policy="adopt",
    )
    t3 = asyncio.create_task(asyncio.sleep(0.1))
    t3.add_done_callback(lambda _: s3.stop())
    await s3.run()
    assert math.isclose(s3.engine.position("BTC/USD").quantity, 0.0)
    assert math.isclose(s3.engine.portfolio().cash, 1_000.0)
    assert math.isclose(s3.engine.equity(), 1_000.0)


def test_hansen_spa_and_portfolio_html_report(tmp_path: Path) -> None:
    bars = synthetic_bars("BTC/USD", count=360, timeframe="1d", seed=7)
    lab = Lab(
        "sma_crossover",
        bars,
        {"fast": 10, "slow": 30},
        grid={"fast": [5, 10, 15], "slow": [25, 35]},
        workers=1,
    )
    finding = DataSnooping(runs=150).run(lab)
    assert "spa_p_value" in finding.numbers and "white_rc_p_value" in finding.numbers
    assert 0.0 <= finding.numbers["spa_p_value"] <= 1.0

    plab = PortfolioLab(["sma_crossover", "bollinger_reversion"], bars)
    prep = plab.evaluate(allocator="min_variance", mc_paths=200)
    html_file = prep.save(tmp_path / "portfolio.html")
    body = html_file.read_text(encoding="utf-8")
    assert "GammaTrade PortfolioLab Report" in body
    assert "<svg" in body
    assert "Pairwise Return Correlation Matrix" in body
    assert "BTC/USD" in body and "to " in body


def test_cpp_shm_runner_pipeline(tmp_path: Path) -> None:
    import os

    from gammatrade.native import build

    env_runner = os.getenv("GAMMATRADE_RUNNER")
    runner: Path | None = Path(env_runner) if env_runner and Path(env_runner).is_file() else None
    if runner is None:
        runner_candidates = list(Path(__file__).resolve().parents[1].glob("**/gammatrade_runner*"))
        runner = next((p for p in runner_candidates if p.is_file() and p.suffix in ("", ".exe")), None)
    if runner is None:
        pytest.skip("standalone gammatrade_runner binary not built in repo tree")
    plugin = build(
        Path("examples/cpp/trend.cpp"), tmp_path / f"trend{'.dll' if runner.suffix == '.exe' else '.so'}"
    )
    proc = subprocess.run(
        [str(runner), "--plugin", f"{plugin}:trend", "--shm-demo", "300"],
        capture_output=True,
        text=True,
        check=True,
    )
    data = json.loads(proc.stdout)
    assert data["runtime"] == "standalone_cpp_shm"
    assert data["events_processed"] == 300
    assert data["orders"] >= 1


def test_stress_checks_and_cli_options(capsys) -> None:
    from gammatrade import cli
    from gammatrade.verify import CallableTarget, Outcome, RegimeStress, Run

    one_sym = synthetic_bars("BTC/USD", count=20, timeframe="1h", seed=1)
    assert len(one_sym) == 20
    assert {b.symbol for b in one_sym} == {"BTC/USD"}

    # liquidity_drought alters execution even when max_volume_share=0
    bars = synthetic_bars(["BTC/USD"], count=260, timeframe="1d", seed=11)
    lab = Lab("sma_crossover", bars, {"fast": 5, "slow": 20}, workers=1)
    base = lab.base
    drought = lab.run([Run(stress="liquidity_drought")])[0]
    assert not math.isclose(drought.growth, base.growth, rel_tol=1e-9, abs_tol=1e-9)

    min_closes: list[float] = []

    def fn(run_bars, _params, _run):
        import numpy as np

        closes = np.array([b.close for b in run_bars], dtype=float)
        min_closes.append(float(np.min(closes)))
        rets = np.diff(closes, prepend=closes[0]) / np.maximum(closes, 1e-9)
        return Outcome(returns=rets, trades=5, trade_pnls=(10.0, -5.0, 12.0, -3.0, 8.0))

    target = CallableTarget(fn, bars, name="callable_stress_check")
    clab = Lab.from_target(target)
    from gammatrade.verify import Status
    from gammatrade.verify.checks import Costs, Delay

    stress_finding = RegimeStress().run(clab)
    # flash_crash lowers the minimum close below the baseline minimum close
    base_min = min(b.close for b in bars)
    assert any(m < base_min * 0.9 for m in min_closes)
    # Callable ignoring run.cost_factor, run.latency_ms, and volume must warn instead of falsely passing
    assert Costs().run(clab).status is Status.WARN
    assert Delay().run(clab).status is Status.WARN
    assert stress_finding.status is not Status.PASS

    cli.main(["bench", "--orders", "5000", "--json"])
    bench_out = json.loads(capsys.readouterr().out)
    assert bench_out["orders"] == 5000
    assert bench_out["orders_per_sec"] > 0

    cli.main(["venues"])
    venues_out = capsys.readouterr().out
    assert "fix44" in venues_out


@pytest.mark.asyncio
async def test_post_only_across_venues_and_proto() -> None:
    from gammatrade.services import bus
    from gammatrade.services import messages_pb2 as pb
    from gammatrade.venues.alpaca import AlpacaVenue
    from gammatrade.venues.ccxt import CcxtVenue
    from gammatrade.venues.oanda import OandaVenue

    po_limit = Order("po-1", "BTC/USD", Side.BUY, 1.0, OrderType.LIMIT, limit_price=100.0, post_only=True)

    # Protobuf round-trip preserves post_only
    req = pb.OrderRequest(
        action=pb.OrderRequest.NEW,
        client_order_id=po_limit.client_order_id,
        symbol=po_limit.symbol,
        side=po_limit.side,
        type=po_limit.type,
        time_in_force=po_limit.time_in_force,
        quantity=po_limit.quantity,
        limit_price=po_limit.limit_price,
        post_only=po_limit.post_only,
    )
    restored = bus.order_from_pb(pb.OrderRequest.FromString(req.SerializeToString()))
    assert restored.post_only is True

    # Alpaca and OANDA explicitly refuse post_only rather than silently dropping it
    alpaca = AlpacaVenue.__new__(AlpacaVenue)
    assert alpaca.supports(po_limit) is False
    assert (await alpaca.submit(po_limit)).status is OrderStatus.REJECTED

    oanda = OandaVenue.__new__(OandaVenue)
    assert oanda.supports(po_limit) is False
    assert (await oanda.submit(po_limit)).status is OrderStatus.REJECTED

    # CCXT forwards postOnly=True in params
    seen_params: dict[str, object] = {}

    class _FakeCcxt:
        has = {"createMarketOrder": True}
        options: dict[str, object] = {}

        def market(self, _sym: str) -> dict[str, object]:
            return {"spot": True}

        def amount_to_precision(self, _sym: str, qty: float) -> str:
            return str(qty)

        def price_to_precision(self, _sym: str, px: float) -> str:
            return str(px)

        async def create_order(self, sym, kind, side, amount, price, params):
            seen_params.update(params)
            return {
                "id": "ccxt-1",
                "clientOrderId": po_limit.client_order_id,
                "status": "open",
                "filled": 0.0,
                "average": 0.0,
                "fee": None,
            }

    ccxt_v = CcxtVenue.__new__(CcxtVenue)
    ccxt_v.name = "kraken"  # type: ignore[misc]
    ccxt_v._client = _FakeCcxt()

    async def _open(trading: bool = False):
        return ccxt_v._client

    ccxt_v._open = _open  # type: ignore[method-assign]
    assert ccxt_v.supports(po_limit) is True
    res = await ccxt_v.submit(po_limit)
    assert res.status is OrderStatus.SUBMITTED
    assert seen_params.get("postOnly") is True


@pytest.mark.asyncio
async def test_combined_venue_routes_using_live_l2_books() -> None:
    from gammatrade.venues.combined import CombinedVenue

    class _BookVenue(Venue):
        trades = True

        def __init__(self, vname: str, asks: tuple[BookLevel, ...]) -> None:
            self.name = vname  # type: ignore[misc]
            self._asks = asks
            self.submitted: list[Order] = []

        def fetch_bars(self, symbol: str, timeframe: str, start_ms: int, end_ms: int) -> Sequence[Bar]:
            return []

        async def stream(self, symbols: Sequence[str]) -> AsyncIterator[Tick]:
            yield Tick(
                symbols[0],
                self._asks[0].price,
                1_700_000_000_000,
                self._asks[0].price - 0.1,
                self._asks[0].price,
            )

        async def stream_order_books(
            self, symbols: Sequence[str], depth: int = 20
        ) -> AsyncIterator[OrderBook]:
            yield OrderBook(
                symbols[0],
                1_700_000_000_100,
                bids=(BookLevel(self._asks[0].price - 0.1, 10.0),),
                asks=self._asks,
                sequence=1,
            )

        async def account(self, symbols: Sequence[str]) -> Account:
            return Account(10_000.0, 10_000.0, "USD", {})

        async def submit(self, order: Order) -> VenueOrder:
            self.submitted.append(order)
            return VenueOrder(order.client_order_id, "v-1", OrderStatus.FILLED, order.quantity, 100.1)

        async def cancel(self, order: Order, venue_order_id: str) -> None:
            return None

        async def find_order(self, order: Order, venue_order_id: str) -> VenueOrder | None:
            return None

    thin = _BookVenue("thin", (BookLevel(100.0, 0.1), BookLevel(120.0, 20.0)))
    deep = _BookVenue("deep", (BookLevel(100.1, 20.0),))
    combined = CombinedVenue({"thin": thin, "deep": deep}, router=DepthAwareRouter())

    books = [b async for b in combined.stream_order_books(["BTC/USD"])]
    assert len(books) >= 1

    order = Order("big-buy", "BTC/USD", Side.BUY, 5.0)
    await combined.submit(order)
    assert len(deep.submitted) == 1
    assert len(thin.submitted) == 0


def test_instrument_spec_in_backtest_config_and_live(tmp_path: Path) -> None:
    from gammatrade.config import read_config

    cfg_file = tmp_path / "gammatrade.toml"
    cfg_file.write_text(
        'strategy = "sma_crossover"\n'
        'symbols = ["BTC/USD"]\n'
        '[instruments."BTC/USD"]\n'
        "lot_size = 0.5\n"
        "tick_size = 0.1\n"
        "min_notional = 50.0\n",
        encoding="utf-8",
    )
    cfg = read_config(cfg_file)
    specs = cfg.instrument_specs()
    assert "BTC/USD" in specs and math.isclose(specs["BTC/USD"].lot_size, 0.5)

    class _BuyOnce(Strategy):
        def on_bar(self, bar: Bar) -> None:
            if not self.position(bar.symbol).is_open:
                self.buy(bar.symbol, 1.37)

    bars = [
        Bar("BTC/USD", 1_700_000_000_000 + i * 60_000, 100.0, 101.0, 99.0, 100.0, 1000.0) for i in range(4)
    ]
    res = backtest(_BuyOnce(), bars, instruments=specs)
    pos = next(p for p in res.positions if p.symbol == "BTC/USD")
    assert math.isclose(pos.quantity, 1.0)

    venue = _BookAndReconcileVenue()
    session = LiveSession(_BuyOnce(), ["BTC/USD"], prices=venue, instruments=specs, warm_up=0)
    rep = session.engine.submit(Order("tiny", "BTC/USD", Side.BUY, 0.1))
    assert rep.status is OrderStatus.REJECTED

    # AlphaVerify Lab applies the same InstrumentSpec rules as backtest()
    lab = Lab(_BuyOnce, bars, instruments=specs, workers=1)
    assert math.isclose(lab.result.metrics.final_equity, res.metrics.final_equity)
    lab_pos = next(p for p in lab.result.positions if p.symbol == "BTC/USD")
    assert math.isclose(lab_pos.quantity, 1.0)


def test_depth_aware_ignores_stale_order_book() -> None:
    stale_book = OrderBook("BTC/USD", 1, asks=(BookLevel(99.0, 20.0),))
    fresh_book = OrderBook("BTC/USD", 2, asks=(BookLevel(101.0, 20.0),))
    offers = [
        Offer("stale", ask=105.0, last=105.0, age_seconds=0.1, book=stale_book, book_age_seconds=3600.0),
        Offer("fresh", ask=101.0, last=101.0, age_seconds=0.1, book=fresh_book, book_age_seconds=0.2),
    ]
    assert DepthAwareRouter().choose(Order("o1", "BTC/USD", Side.BUY, 5.0), offers) == "fresh"


@pytest.mark.asyncio
async def test_depth_aware_books_do_not_close_other_venue_position(tmp_path: Path) -> None:
    from gammatrade.venues.combined import CombinedVenue

    class _NoBookVenue(Venue):
        name = "primary"
        trades = True

        def __init__(self) -> None:
            self.submitted: list[Order] = []

        def fetch_bars(self, symbol: str, timeframe: str, start_ms: int, end_ms: int) -> Sequence[Bar]:
            return []

        async def stream(self, symbols: Sequence[str]) -> AsyncIterator[Tick]:
            for i in range(6):
                yield Tick(symbols[0], 100.0, 1_700_000_000_000 + i * 100, 99.9, 100.0, 1.0)
                await asyncio.sleep(0.03)
            await asyncio.sleep(0.5)

        async def account(self, symbols: Sequence[str]) -> Account:
            return Account(10_000.0, 10_000.0, "USD", {})

        async def submit(self, order: Order) -> VenueOrder:
            self.submitted.append(order)
            return VenueOrder(
                order.client_order_id, f"p-{len(self.submitted)}", OrderStatus.FILLED, order.quantity, 100.0
            )

        async def cancel(self, order: Order, venue_order_id: str) -> None:
            return None

        async def find_order(self, order: Order, venue_order_id: str) -> VenueOrder | None:
            return None

    class _OtherBookVenue(Venue):
        name = "secondary"
        trades = True

        def fetch_bars(self, symbol: str, timeframe: str, start_ms: int, end_ms: int) -> Sequence[Bar]:
            return []

        async def stream(self, symbols: Sequence[str]) -> AsyncIterator[Tick]:
            for i in range(6):
                yield Tick(symbols[0], 100.5, 1_700_000_000_000 + i * 100, 100.4, 100.6, 1.0)
                await asyncio.sleep(0.03)
            await asyncio.sleep(0.5)

        async def stream_order_books(
            self, symbols: Sequence[str], depth: int = 20
        ) -> AsyncIterator[OrderBook]:
            for i in range(6):
                yield OrderBook(
                    symbols[0],
                    1_700_000_000_050 + i * 100,
                    bids=(BookLevel(100.5, 10.0),),
                    asks=(BookLevel(100.6, 10.0),),
                    sequence=i + 1,
                )
                await asyncio.sleep(0.03)
            await asyncio.sleep(0.5)

        async def account(self, symbols: Sequence[str]) -> Account:
            return Account(10_000.0, 10_000.0, "USD", {})

        async def submit(self, order: Order) -> VenueOrder:
            return VenueOrder(order.client_order_id, "s-1", OrderStatus.FILLED, order.quantity, 100.5)

        async def cancel(self, order: Order, venue_order_id: str) -> None:
            return None

        async def find_order(self, order: Order, venue_order_id: str) -> VenueOrder | None:
            return None

    class _BuyWithTP(Strategy):
        def on_bar(self, bar: Bar) -> None:
            pass

        def on_tick(self, tick: Tick) -> None:
            if not self.position(tick.symbol).is_open and not self.open_orders(tick.symbol):
                self.buy(tick.symbol, 1.0, take_profit=100.3)

    primary = _NoBookVenue()
    secondary = _OtherBookVenue()
    combined = CombinedVenue({"primary": primary, "secondary": secondary}, router=DepthAwareRouter())
    session = LiveSession(
        _BuyWithTP(),
        ["BTC/USD"],
        prices=combined,
        venue=combined,
        costs=CostConfig(cash=1_000.0),
        store=SessionStore("depth-tp", path=tmp_path / "depth_tp.db"),
        warm_up=0,
    )

    async def stop_later() -> None:
        await asyncio.sleep(0.25)
        session.stop()

    stopper = asyncio.create_task(stop_later())
    await session.run()
    await stopper

    # Position opened on primary at 100.0 should not close from secondary's 100.5 book
    assert math.isclose(session.engine.position("BTC/USD").quantity, 1.0)
    assert len(primary.submitted) == 1


def test_signal_ablation_two_feeds_external_timestamps_ib_dst_and_verify_risk_gate(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    import datetime as dt
    import logging

    from gammatrade import cli
    from gammatrade.adapters.external import _parse_timestamp_ms, load_events_csv
    from gammatrade.config import RunConfig
    from gammatrade.core.models import DataEvent
    from gammatrade.venues.ib import _milliseconds
    from gammatrade.verify import Lab, remember
    from gammatrade.verify.checks import SignalAblation
    from gammatrade.verify.lab import shuffle_events

    # shuffle_events keeps each feed's schema intact (no cross-source mixing)
    ev = [
        DataEvent("weather", 1000, {"temp": 10.0}),
        DataEvent("macro", 1000, {"rate": 4.0}),
        DataEvent("weather", 2000, {"temp": 20.0}),
        DataEvent("macro", 2000, {"rate": 5.0}),
    ]
    shuf = shuffle_events(ev, seed=7)
    for item in shuf:
        if item.source == "weather":
            assert "temp" in item.values and "rate" not in item.values
        else:
            assert "rate" in item.values and "temp" not in item.values

    class TwoFeedStrat(Strategy):
        def on_start(self) -> None:
            self.temp = 0.0
            self.rate = 0.0

        def on_data(self, event: DataEvent) -> None:
            if event.source == "weather":
                self.temp = float(event.values["temp"])
            elif event.source == "macro":
                self.rate = float(event.values["rate"])

        def on_bar(self, bar: Bar) -> None:
            if self.temp > 15.0 and self.rate < 4.5 and not self.position(bar.symbol).is_open:
                self.buy(bar.symbol, 1.0)
            elif self.position(bar.symbol).is_open:
                self.close(bar.symbol)

    bars = synthetic_bars(["AAA"], count=40, timeframe="1d", seed=3)
    two_events = [
        e
        for i, b in enumerate(bars)
        for e in (
            DataEvent("weather", b.timestamp_ms, {"temp": 20.0 if i % 2 == 0 else 10.0}),
            DataEvent("macro", b.timestamp_ms, {"rate": 4.0 if i % 3 == 0 else 5.0}),
        )
    ]
    lab = Lab(TwoFeedStrat, bars, events=two_events, workers=1)
    ablation = SignalAblation(runs=5).run(lab)
    assert ablation.status is not None

    # Pre-Sep-2001 ms timestamps stay ms, and JSONL accepts `date`
    assert _parse_timestamp_ms("900000000000") == 900_000_000_000  # 1998-07-09 in ms
    assert _parse_timestamp_ms("900000000") == 900_000_000_000  # 1998-07-09 in s
    jsonl = tmp_path / "dates.jsonl"
    jsonl.write_text(json.dumps({"date": "2024-01-01", "score": 1.0}) + "\n", encoding="utf-8")
    loaded = load_events_csv(jsonl)
    assert len(loaded) == 1 and loaded[0].values["score"] == 1.0

    early_csv = tmp_path / "early.csv"
    early_csv.write_text(f"timestamp_ms,flag\n{bars[0].timestamp_ms - 86_400_000},1\n", encoding="utf-8")
    cfg = RunConfig(external=[f"csv_events:path={early_csv.as_posix()}"])
    loaded_ev = cli._load_events(cfg, None, bars)
    assert len(loaded_ev) == 1 and loaded_ev[0].timestamp_ms < bars[0].timestamp_ms

    # IB daily bars convert to UTC midnight regardless of local DST
    summer = dt.date(2024, 7, 15)
    expected_ms = int(dt.datetime(2024, 7, 15, tzinfo=dt.UTC).timestamp() * 1000)
    assert _milliseconds(summer) == expected_ms

    monkeypatch.setenv("GAMMATRADE_HOME", str(tmp_path / "gt_home"))
    vlab = Lab("sma_crossover", bars, {"fast": 5, "slow": 15}, workers=1)
    from gammatrade.verify import verify

    rep = verify(vlab, ["sample"])
    remember(rep, "1d", source="coinbase")
    bad_lev = RunConfig(
        strategy="sma_crossover",
        params={"fast": 5, "slow": 15},
        symbols=["AAA"],
        timeframe="1d",
        risk={"max_leverage": 10.0},
        require_verified=True,
    )
    with pytest.raises(ValueError, match="leverage or shorting"):
        cli._check_verified(bad_lev)
    bad_short = RunConfig(
        strategy="sma_crossover",
        params={"fast": 5, "slow": 15},
        symbols=["AAA"],
        timeframe="1d",
        risk={"allow_short": True},
        require_verified=True,
    )
    with pytest.raises(ValueError, match="leverage or shorting"):
        cli._check_verified(bad_short)

    bad_seq = tmp_path / "damaged_seq.json"
    bad_seq.write_text("{not valid json", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="gammatrade.venues"):
        fv = FixVenue(host="127.0.0.1", port=9878, seq_store_path=bad_seq)
        fv._persist_sequences()
    assert any("damaged or unreadable" in rec.message for rec in caplog.records)
    assert json.loads(bad_seq.read_text(encoding="utf-8"))["out_seq"] == 1


def test_cpp_runner_iso_dates_unknown_flag_and_sdk_exception_safety(tmp_path: Path) -> None:
    import os

    from gammatrade import backtest
    from gammatrade.native import build

    # C++ plugin throwing inside update() must raise ValueError cleanly rather than aborting process
    bad_cpp = tmp_path / "throws_update.cpp"
    bad_cpp.write_text(
        "#include <gammatrade/sdk.hpp>\n"
        "#include <stdexcept>\n"
        "using namespace gammatrade::sdk;\n"
        "class BadUpdate : public Strategy {\n"
        "public:\n"
        "  explicit BadUpdate(const Params &) {}\n"
        "  static Params defaults() { return {}; }\n"
        '  void update(const GtBar &) override { throw std::runtime_error("boom in update"); }\n'
        "  void on_bar(const GtBar &) override {}\n"
        "};\n"
        'GAMMATRADE_PLUGINS(strategy<BadUpdate>("bad_update"))\n',
        encoding="utf-8",
    )
    ext = ".dll" if os.name == "nt" else ".so"
    built = build(bad_cpp, tmp_path / f"bad_update{ext}")
    bars = synthetic_bars(["AAA"], count=10, timeframe="1d", seed=1)
    with pytest.raises(ValueError, match="boom in update"):
        backtest(f"{built}:bad_update", bars)

    env_runner = os.getenv("GAMMATRADE_RUNNER")
    runner: Path | None = Path(env_runner) if env_runner and Path(env_runner).is_file() else None
    if runner is None:
        pytest.skip("standalone gammatrade_runner binary not built")

    # Mistyped CLI flag must fail with non-zero exit code
    bad_flag = subprocess.run([str(runner), "--bogus-flag"], capture_output=True, text=True)
    assert bad_flag.returncode != 0
    assert "unknown argument" in bad_flag.stderr

    # ISO date CSV produces real trades in standalone runner
    iso_csv = tmp_path / "iso_bars.csv"
    iso_bars = synthetic_bars(["BTC/USD"], count=120, timeframe="1d", seed=7)
    from gammatrade.core.models import to_datetime

    lines = ["date,open,high,low,close,volume"]
    for b in iso_bars:
        day = to_datetime(b.timestamp_ms).strftime("%Y-%m-%d")
        lines.append(f"{day},{b.open},{b.high},{b.low},{b.close},{b.volume}")
    iso_csv.write_text("\n".join(lines), encoding="utf-8")
    trend_lib = build(Path("examples/cpp/trend.cpp"), tmp_path / f"trend_iso{ext}")
    proc = subprocess.run(
        [str(runner), "--plugin", f"{trend_lib}:trend", "--csv", str(iso_csv)],
        capture_output=True,
        text=True,
        check=True,
    )
    out = json.loads(proc.stdout)
    assert out["bars"] == 120
    assert out["fills"] > 0
