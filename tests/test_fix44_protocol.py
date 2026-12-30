"""FIX 4.4 protocol, session recovery, accounting, and TLS tests."""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import ipaddress
import math
import ssl
from collections.abc import AsyncIterator, Sequence
from pathlib import Path

import pytest
from fix_mock import MockFixAcceptor, _utc_now

from gammatrade import (
    Bar,
    CostConfig,
    Order,
    OrderStatus,
    OrderType,
    RiskConfig,
    Side,
    Strategy,
    Tick,
)
from gammatrade.live import LiveSession, SessionStore
from gammatrade.venues import create_venue
from gammatrade.venues.base import Account, Venue, VenueError, VenueOrder
from gammatrade.venues.fix import (
    FixVenue,
    decode_exec_report_cpp,
    fix_frame,
    parse_tags,
    read_fix_frame,
)


class _DummyTicks(Venue):
    name = "ticks"
    trades = False

    def __init__(self, price: float = 200.0) -> None:
        self.price = price

    def fetch_bars(self, symbol: str, timeframe: str, start_ms: int, end_ms: int) -> Sequence[Bar]:
        return []

    async def stream(self, symbols: Sequence[str]) -> AsyncIterator[Tick]:
        yield Tick(symbols[0], self.price, 1_700_000_001_000, self.price - 0.5, self.price + 0.5, 1.0)
        await asyncio.sleep(5.0)

    async def account(self, symbols: Sequence[str]) -> Account:
        return Account(100_000.0, 100_000.0, {})

    async def submit(self, order: Order) -> VenueOrder:
        raise NotImplementedError

    async def cancel(self, order: Order, venue_order_id: str) -> None:
        raise NotImplementedError

    async def find_order(self, order: Order, venue_order_id: str) -> VenueOrder | None:
        return None


def _tag_order(raw: bytes) -> list[int]:
    tags: list[int] = []
    for part in raw.split(b"\x01"):
        if b"=" in part:
            tags.append(int(part.split(b"=", 1)[0]))
    return tags


def test_sandbox_blocks_remote_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FIX_HOST", "fix.broker.example.com")
    monkeypatch.delenv("FIX_SANDBOX", raising=False)
    with pytest.raises(VenueError, match="FIX_SANDBOX"):
        create_venue("fix44", sandbox=True)

    live_v = create_venue("fix44", sandbox=False)
    assert isinstance(live_v, FixVenue) and live_v.host == "fix.broker.example.com"

    monkeypatch.setenv("FIX_SANDBOX", "1")
    uat_v = create_venue("fix44", sandbox=True)
    assert isinstance(uat_v, FixVenue)


@pytest.mark.asyncio
async def test_reconnects_after_drop() -> None:
    acceptor = MockFixAcceptor(fill_price=150.0)
    port = await acceptor.start()
    venue = FixVenue(
        host="127.0.0.1",
        port=port,
        sender_comp_id="GT_RECON",
        target_comp_id="EXCH",
        heart_bt_int=5,
        reconnect=True,
    )
    try:
        await venue.connect()
        o1 = await venue.submit(Order("o-before", "BTC/USD", Side.BUY, 1.0, OrderType.MARKET))
        assert o1.status is OrderStatus.FILLED

        await acceptor.drop_clients()
        await asyncio.sleep(0.1)
        o2 = await venue.submit(Order("o-after", "BTC/USD", Side.BUY, 1.0, OrderType.MARKET))
        assert o2.status is OrderStatus.FILLED
        assert acceptor.received_types.count("A") >= 2
    finally:
        await venue.close()
        await acceptor.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["default", "reset_seq", "seq_store"])
async def test_restarts_keep_sequence_and_fills(tmp_path: Path, mode: str) -> None:
    acceptor = MockFixAcceptor(fill_price=200.0)
    port = await acceptor.start()
    db_path = tmp_path / f"restart_{mode}.db"
    seq_file = (tmp_path / f"seq_{mode}.json") if mode == "seq_store" else None

    class _BuyOnceLimit(Strategy):
        def on_bar(self, bar: Bar) -> None:
            pass

        def on_tick(self, tick: Tick) -> None:
            if not self.open_orders(tick.symbol) and not self.position(tick.symbol).is_open:
                self.buy(tick.symbol, 2.0, limit=180.0)

    def make_venue() -> FixVenue:
        return FixVenue(
            host="127.0.0.1",
            port=port,
            sender_comp_id="GT_RST",
            target_comp_id="EXCH",
            heart_bt_int=10,
            reset_seq_on_logon=(mode == "reset_seq"),
            seq_store_path=seq_file,
        )

    try:
        # First run: place resting limit order and stop
        v1 = make_venue()
        s1 = LiveSession(
            _BuyOnceLimit(),
            ["ETH/USD"],
            prices=_DummyTicks(),
            venue=v1,
            costs=CostConfig(cash=250_000.0),
            store=SessionStore(f"rst-{mode}", path=db_path),
            warm_up=0,
        )

        async def stop_first() -> None:
            try:
                for _ in range(40):
                    if s1._orders and next(iter(s1._orders.values())).sent:
                        break
                    await asyncio.sleep(0.025)
                await asyncio.sleep(0.05)
            finally:
                s1.stop()

        t1 = asyncio.create_task(stop_first())
        await s1.run()
        await t1

        # Second run: reconnect cleanly and fill the resting order
        v2 = make_venue()

        class _Idle(Strategy):
            def on_bar(self, bar: Bar) -> None:
                pass

        s2 = LiveSession(
            _Idle(),
            ["ETH/USD"],
            prices=_DummyTicks(),
            venue=v2,
            costs=CostConfig(cash=250_000.0),
            store=SessionStore(f"rst-{mode}", path=db_path),
            warm_up=0,
        )

        async def fill_after_restart() -> None:
            try:
                for _ in range(40):
                    if s2._orders:
                        break
                    await asyncio.sleep(0.025)
                assert len(s2._orders) == 1
                cid = next(iter(s2._orders))
                await acceptor.fill_open_order(cid, fill_price=180.0)
                for _ in range(40):
                    if math.isclose(s2.engine.position("ETH/USD").quantity, 2.0):
                        break
                    await asyncio.sleep(0.025)
            finally:
                s2.stop()

        t2 = asyncio.create_task(fill_after_restart())
        await s2.run()
        await t2
        assert math.isclose(s2.engine.position("ETH/USD").quantity, 2.0)
    finally:
        await acceptor.stop()


@pytest.mark.asyncio
async def test_seq_reset_resend_and_gap_fill() -> None:
    """Verify broker sequence resets, header ordering on PossDup replay, gap recovery, rejects, and CompID checks."""
    replayed_frames: list[bytes] = []
    received_resends: list[dict[int, str]] = []
    server_seq = 1

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal server_seq
        try:
            raw = await read_fix_frame(reader)
            t = parse_tags(raw)
            assert t[35] == "A"
            me, peer = t[56], t[49]
            writer.write(
                fix_frame(
                    "A",
                    [(49, me), (56, peer), (34, str(server_seq)), (52, _utc_now()), (98, "0"), (108, "30")],
                )
            )
            server_seq += 1
            await writer.drain()

            raw_d = await read_fix_frame(reader)
            td = parse_tags(raw_d)
            assert td[35] == "D"
            d_seq = int(td[34])

            # Wrong SenderCompID must be ignored and must not advance expected_in_seq
            writer.write(
                fix_frame("0", [(49, "IMPOSTOR"), (56, peer), (34, str(server_seq)), (52, _utc_now())])
            )
            await writer.drain()

            # Request resend of the client's NewOrderSingle to verify PossDup header tag order
            writer.write(
                fix_frame(
                    "2",
                    [
                        (49, me),
                        (56, peer),
                        (34, str(server_seq)),
                        (52, _utc_now()),
                        (7, str(d_seq)),
                        (16, str(d_seq)),
                    ],
                )
            )
            server_seq += 1
            await writer.drain()

            replay_raw = await read_fix_frame(reader)
            replayed_frames.append(replay_raw)

            # Send SequenceReset-GapFill (123=Y) past a hole (skipping server_seq)
            hole_seq = server_seq
            server_seq += 1  # create hole at hole_seq
            writer.write(
                fix_frame(
                    "4",
                    [
                        (49, me),
                        (56, peer),
                        (34, str(server_seq)),  # > expected hole_seq
                        (43, "Y"),
                        (52, _utc_now()),
                        (36, str(server_seq + 2)),
                        (123, "Y"),
                    ],
                )
            )
            await writer.drain()

            # Client must send ResendRequest(7=hole_seq, 16=0) instead of skipping hole_seq
            rr_raw = await read_fix_frame(reader)
            rr_tags = parse_tags(rr_raw)
            received_resends.append(rr_tags)
            assert rr_tags[35] == "2"
            assert int(rr_tags[7]) == hole_seq
            assert int(rr_tags[16]) == 0

            # Fill the gap with a GapFill at hole_seq -> hole_seq + 1, then send the actual fill
            writer.write(
                fix_frame(
                    "4",
                    [
                        (49, me),
                        (56, peer),
                        (34, str(hole_seq)),
                        (43, "Y"),
                        (52, _utc_now()),
                        (36, str(hole_seq + 1)),
                        (123, "Y"),
                    ],
                )
            )
            writer.write(
                fix_frame(
                    "8",
                    [
                        (49, me),
                        (56, peer),
                        (34, str(hole_seq + 1)),
                        (52, _utc_now()),
                        (37, "V-1"),
                        (11, td[11]),
                        (17, "E-1"),
                        (150, "F"),
                        (39, "2"),
                        (55, td[55]),
                        (54, td[54]),
                        (38, td[38]),
                        (14, td[38]),
                        (6, "100"),
                        (32, td[38]),
                        (31, "100"),
                    ],
                )
            )
            server_seq = hole_seq + 2
            await writer.drain()

            # Broker-side SequenceReset-Reset (123=N, 36=1) resets sequence back to 1
            writer.write(
                fix_frame(
                    "4",
                    [
                        (49, me),
                        (56, peer),
                        (34, str(server_seq)),
                        (52, _utc_now()),
                        (36, "1"),
                        (123, "N"),
                    ],
                )
            )
            server_seq = 1
            await writer.drain()

            # Next order submitted after daily reset gets filled at seq=1
            raw_d2 = await read_fix_frame(reader)
            td2 = parse_tags(raw_d2)
            writer.write(
                fix_frame(
                    "8",
                    [
                        (49, me),
                        (56, peer),
                        (34, str(server_seq)),
                        (52, _utc_now()),
                        (37, "V-2"),
                        (11, td2[11]),
                        (17, "E-2"),
                        (150, "F"),
                        (39, "2"),
                        (55, td2[55]),
                        (54, td2[54]),
                        (38, td2[38]),
                        (14, td2[38]),
                        (6, "105"),
                        (32, td2[38]),
                        (31, "105"),
                    ],
                )
            )
            server_seq += 1
            await writer.drain()

            # BusinessMessageReject (35=j) on third order
            raw_d3 = await read_fix_frame(reader)
            td3 = parse_tags(raw_d3)
            writer.write(
                fix_frame(
                    "j",
                    [
                        (49, me),
                        (56, peer),
                        (34, str(server_seq)),
                        (52, _utc_now()),
                        (45, td3[34]),
                        (379, td3[11]),
                        (380, "0"),
                        (58, "Market closed for symbol"),
                    ],
                )
            )
            server_seq += 1
            await writer.drain()

            # Session Reject (35=3) matched by RefSeqNum (45) without tag 11
            raw_d4 = await read_fix_frame(reader)
            td4 = parse_tags(raw_d4)
            writer.write(
                fix_frame(
                    "3",
                    [
                        (49, me),
                        (56, peer),
                        (34, str(server_seq)),
                        (52, _utc_now()),
                        (45, td4[34]),
                        (58, "Invalid tag value"),
                    ],
                )
            )
            server_seq += 1
            await writer.drain()
            await asyncio.sleep(0.2)
        except Exception:
            pass
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    port = int(server.sockets[0].getsockname()[1])
    venue = FixVenue(
        host="127.0.0.1",
        port=port,
        sender_comp_id="GT_SPEC",
        target_comp_id="BROKER",
        reconnect=False,
    )
    try:
        await venue.connect()
        r1 = await venue.submit(Order("ord-1", "BTC/USD", Side.BUY, 1.0, OrderType.MARKET))
        assert r1.status is OrderStatus.FILLED

        # PossDup replay must emit 43, 52, 122 before body tags (11, 55, 38)
        assert len(replayed_frames) == 1
        order_tags = _tag_order(replayed_frames[0])
        assert 43 in order_tags and 122 in order_tags and 11 in order_tags
        assert order_tags.index(43) < order_tags.index(11)
        assert order_tags.index(52) < order_tags.index(11)
        assert order_tags.index(122) < order_tags.index(11)

        # Fill after SequenceReset-Reset (36=1) is received cleanly
        r2 = await venue.submit(Order("ord-2", "BTC/USD", Side.BUY, 2.0, OrderType.MARKET))
        assert r2.status is OrderStatus.FILLED
        assert math.isclose((await venue.account(["BTC/USD"])).positions["BTC/USD"], 3.0)

        # BusinessMessageReject (35=j) and Reject (35=3) fail immediately with broker text
        with pytest.raises(VenueError, match="Market closed for symbol"):
            await venue.submit(Order("ord-3", "BTC/USD", Side.BUY, 1.0, OrderType.MARKET))
        with pytest.raises(VenueError, match="Invalid tag value"):
            await venue.submit(Order("ord-4", "BTC/USD", Side.BUY, 1.0, OrderType.MARKET))
    finally:
        await venue.close()
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_live_amend_risk_limits_and_unsupported_venues(tmp_path: Path) -> None:
    acceptor = MockFixAcceptor(fill_price=100.0)
    port = await acceptor.start()
    venue = FixVenue(host="127.0.0.1", port=port, sender_comp_id="GT_RSK", target_comp_id="EXCH")

    class _Buyer(Strategy):
        def on_bar(self, bar: Bar) -> None:
            pass

        def on_tick(self, tick: Tick) -> None:
            if not self.open_orders(tick.symbol):
                self.buy(tick.symbol, 1.0, limit=100.0)

    session = LiveSession(
        _Buyer(),
        ["BTC/USD"],
        prices=_DummyTicks(price=100.0),
        venue=venue,
        costs=CostConfig(cash=10_000.0),
        risk=RiskConfig(max_order_value=500.0),
        store=SessionStore("fix-risk", path=tmp_path / "risk.db"),
        warm_up=0,
    )
    blocked_report = None

    async def drive() -> None:
        nonlocal blocked_report
        try:
            for _ in range(40):
                if session._orders and next(iter(session._orders.values())).sent:
                    break
                await asyncio.sleep(0.025)
            cid = next(iter(session._orders))
            # 10 units @ $100 = $1,000 exceeds max_order_value ($500); rejected locally before sending
            blocked_report = session.amend(cid, quantity=10.0, limit_price=100.0)
            await asyncio.sleep(0.05)
        finally:
            session.stop()

    try:
        driver = asyncio.create_task(drive())
        await session.run()
        await driver
        assert blocked_report is not None
        assert blocked_report.status is OrderStatus.REJECTED
        assert "G" not in acceptor.received_types
    finally:
        await venue.close()
        await acceptor.stop()

    # Venue without amend() returns REJECTED Report instead of silently doing nothing
    class _NoAmendVenue(_DummyTicks):
        name = "no_amend"
        trades = True

        async def submit(self, order: Order) -> VenueOrder:
            return VenueOrder(order.client_order_id, "v-1", OrderStatus.SUBMITTED)

        async def cancel(self, order: Order, venue_order_id: str) -> None:
            pass

    na_venue = _NoAmendVenue(price=100.0)
    s2 = LiveSession(
        _Buyer(),
        ["BTC/USD"],
        prices=na_venue,
        venue=na_venue,
        costs=CostConfig(cash=10_000.0),
        store=SessionStore("no-amend", path=tmp_path / "no_amend.db"),
        warm_up=0,
    )
    na_rep = None

    async def drive_na() -> None:
        nonlocal na_rep
        try:
            for _ in range(40):
                if s2._orders and next(iter(s2._orders.values())).sent:
                    break
                await asyncio.sleep(0.025)
            cid = next(iter(s2._orders))
            na_rep = s2.amend(cid, quantity=0.5, limit_price=99.0)
        finally:
            s2.stop()

    d2 = asyncio.create_task(drive_na())
    await s2.run()
    await d2
    assert na_rep is not None and na_rep.status is OrderStatus.REJECTED
    assert "does not support in-place order amend" in na_rep.message


@pytest.mark.asyncio
async def test_pending_replace_slow_ack_and_concurrent_amends() -> None:
    server_seq = 1
    seen_replace_origs: list[str] = []

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal server_seq
        bg_tasks: set[asyncio.Task[None]] = set()
        me, peer = "EXCH", "GT_EDGE"
        try:
            while True:
                raw = await read_fix_frame(reader)
                t = parse_tags(raw)
                mt = t[35]
                me, peer = t[56], t[49]
                if mt == "A":
                    writer.write(
                        fix_frame(
                            "A",
                            [
                                (49, me),
                                (56, peer),
                                (34, str(server_seq)),
                                (52, _utc_now()),
                                (98, "0"),
                                (108, "30"),
                            ],
                        )
                    )
                    server_seq += 1
                    await writer.drain()
                elif mt == "D":
                    cl_id = t[11]
                    if cl_id == "slow-ord":
                        # Delay ack so concurrent find_order() arrives first
                        async def delayed_ack(
                            cid: str, sym: str, side: str, qty: str, s_me: str, s_peer: str
                        ) -> None:
                            nonlocal server_seq
                            await asyncio.sleep(0.25)
                            writer.write(
                                fix_frame(
                                    "8",
                                    [
                                        (49, s_me),
                                        (56, s_peer),
                                        (34, str(server_seq)),
                                        (52, _utc_now()),
                                        (37, "V-SLOW"),
                                        (11, cid),
                                        (17, f"E-{server_seq}"),
                                        (150, "0"),
                                        (39, "0"),
                                        (55, sym),
                                        (54, side),
                                        (38, qty),
                                        (14, "0"),
                                        (6, "0"),
                                    ],
                                )
                            )
                            server_seq += 1
                            await writer.drain()

                        task = asyncio.create_task(delayed_ack(cl_id, t[55], t[54], t[38], me, peer))
                        bg_tasks.add(task)
                        task.add_done_callback(bg_tasks.discard)
                    else:
                        writer.write(
                            fix_frame(
                                "8",
                                [
                                    (49, me),
                                    (56, peer),
                                    (34, str(server_seq)),
                                    (52, _utc_now()),
                                    (37, "V-LIM"),
                                    (11, cl_id),
                                    (17, f"E-{server_seq}"),
                                    (150, "0"),
                                    (39, "0"),
                                    (55, t[55]),
                                    (54, t[54]),
                                    (38, t[38]),
                                    (14, "0"),
                                    (6, "0"),
                                ],
                            )
                        )
                        server_seq += 1
                        await writer.drain()
                elif mt == "H":
                    # Unknown order status reply (150=I, 39=8, 103=5)
                    writer.write(
                        fix_frame(
                            "8",
                            [
                                (49, me),
                                (56, peer),
                                (34, str(server_seq)),
                                (52, _utc_now()),
                                (37, "NONE"),
                                (11, t[11]),
                                (17, f"E-{server_seq}"),
                                (150, "I"),
                                (39, "8"),
                                (103, "5"),
                                (55, t[55]),
                                (54, t[54]),
                                (38, "0"),
                                (14, "0"),
                                (6, "0"),
                                (58, "Unknown order"),
                            ],
                        )
                    )
                    server_seq += 1
                    await writer.drain()
                elif mt == "G":
                    orig_id, new_id = t[41], t[11]
                    seen_replace_origs.append(orig_id)
                    # First send Pending Replace (150=E, 39=E)
                    writer.write(
                        fix_frame(
                            "8",
                            [
                                (49, me),
                                (56, peer),
                                (34, str(server_seq)),
                                (52, _utc_now()),
                                (37, "V-LIM"),
                                (11, new_id),
                                (41, orig_id),
                                (17, f"E-{server_seq}"),
                                (150, "E"),
                                (39, "E"),
                                (55, t[55]),
                                (54, t[54]),
                                (38, t[38]),
                                (14, "0"),
                                (6, "0"),
                            ],
                        )
                    )
                    server_seq += 1
                    await writer.drain()
                    await asyncio.sleep(0.05)
                    if new_id == "rep-fail":
                        # Reject the replace with 35=9; wire ID should stay on the original order
                        writer.write(
                            fix_frame(
                                "9",
                                [
                                    (49, me),
                                    (56, peer),
                                    (34, str(server_seq)),
                                    (52, _utc_now()),
                                    (37, "V-LIM"),
                                    (11, new_id),
                                    (41, orig_id),
                                    (39, "0"),
                                    (434, "2"),
                                    (58, "Price outside collar"),
                                ],
                            )
                        )
                    else:
                        writer.write(
                            fix_frame(
                                "8",
                                [
                                    (49, me),
                                    (56, peer),
                                    (34, str(server_seq)),
                                    (52, _utc_now()),
                                    (37, "V-LIM"),
                                    (11, new_id),
                                    (41, orig_id),
                                    (17, f"E-{server_seq}"),
                                    (150, "5"),
                                    (39, "0"),
                                    (55, t[55]),
                                    (54, t[54]),
                                    (38, t[38]),
                                    (14, "0"),
                                    (6, "0"),
                                ],
                            )
                        )
                    server_seq += 1
                    await writer.drain()
                elif mt == "5":
                    break
        except Exception:
            pass
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    port = int(server.sockets[0].getsockname()[1])
    venue = FixVenue(host="127.0.0.1", port=port, sender_comp_id="GT_EDGE", target_comp_id="EXCH")
    try:
        await venue.connect()

        # Slow submit + concurrent find_order() returning Unknown Order
        slow_ord = Order("slow-ord", "BTC/USD", Side.BUY, 1.0, OrderType.LIMIT, limit_price=100.0)
        submit_task = asyncio.create_task(venue.submit(slow_ord))
        await asyncio.sleep(0.05)
        status_res = await venue.find_order(slow_ord, "")
        assert status_res is None  # Unknown order status reply returns None, not REJECTED
        sub_res = await submit_task
        assert sub_res.status is OrderStatus.SUBMITTED

        # Pending Replace followed by 35=9 leaves original wire ID untouched
        lim = Order("lim-1", "BTC/USD", Side.BUY, 2.0, OrderType.LIMIT, limit_price=90.0)
        await venue.submit(lim)
        with pytest.raises(VenueError, match="Price outside collar"):
            await venue.amend(lim, replace_id="rep-fail")
        assert venue._latest_wire_id.get("lim-1", "lim-1") == "lim-1"

        # Two quick concurrent amends serialize so #2 references #1's new wire ID
        t_a = asyncio.create_task(venue.amend(lim, replace_id="rep-1"))
        t_b = asyncio.create_task(venue.amend(lim, replace_id="rep-2"))
        await asyncio.gather(t_a, t_b)
        assert seen_replace_origs[-2:] == ["lim-1", "rep-1"]
        assert venue._latest_wire_id["lim-1"] == "rep-2"
    finally:
        await venue.close()
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_no_status_flood_and_reconcile_refusal(tmp_path: Path) -> None:
    acceptor = MockFixAcceptor(fill_price=100.0)
    port = await acceptor.start()
    venue = FixVenue(host="127.0.0.1", port=port, sender_comp_id="GT_FLOOD", target_comp_id="EXCH")

    class _Buyer(Strategy):
        def on_bar(self, bar: Bar) -> None:
            pass

        def on_tick(self, tick: Tick) -> None:
            if not self.open_orders(tick.symbol):
                self.buy(tick.symbol, 1.0, limit=90.0)

    db_path = tmp_path / "flood.db"
    s = LiveSession(
        _Buyer(),
        ["BTC/USD"],
        prices=_DummyTicks(price=100.0),
        venue=venue,
        costs=CostConfig(cash=10_000.0),
        store=SessionStore("flood", path=db_path),
        warm_up=0,
    )

    async def stop_later() -> None:
        await asyncio.sleep(0.6)
        s.stop()

    try:
        stopper = asyncio.create_task(stop_later())
        await s.run()
        await stopper
        # Must not flood 35=H status requests for one open order
        assert acceptor.received_types.count("H") <= 3

        # Restart with reconcile_policy='adopt' on non-balance-reporting FIX raises clearly
        v2 = FixVenue(host="127.0.0.1", port=port, sender_comp_id="GT_FLOOD", target_comp_id="EXCH")
        s2 = LiveSession(
            _Buyer(),
            ["BTC/USD"],
            prices=_DummyTicks(price=100.0),
            venue=v2,
            costs=CostConfig(cash=10_000.0),
            store=SessionStore("flood", path=db_path),
            warm_up=0,
            reconcile_policy="adopt",
        )
        with pytest.raises(VenueError, match="does not report broker positions"):
            await s2.run()
    finally:
        await acceptor.stop()


@pytest.mark.asyncio
async def test_dead_link_and_malformed_frame() -> None:
    """Verify silent dead connection triggers TestRequest + reconnect and malformed 34=abc survives."""
    connections = 0

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal connections
        connections += 1
        conn_id = connections
        try:
            raw = await read_fix_frame(reader)
            t = parse_tags(raw)
            me, peer = t[56], t[49]
            writer.write(
                fix_frame(
                    "A",
                    [(49, me), (56, peer), (34, str(conn_id)), (52, _utc_now()), (98, "0"), (108, "1")],
                )
            )
            await writer.drain()
            if conn_id == 1:
                # Send malformed non-numeric MsgSeqNum (34=abc); listener must stay alive
                writer.write(fix_frame("0", [(49, me), (56, peer), (34, "abc"), (52, _utc_now())]))
                await writer.drain()
                # Go silent (ignore TestRequest) until client detects heartbeat timeout
                await asyncio.sleep(5.0)
            else:
                # Second connection (after dead-link reconnect) processes orders normally
                raw_d = await read_fix_frame(reader)
                td = parse_tags(raw_d)
                writer.write(
                    fix_frame(
                        "8",
                        [
                            (49, me),
                            (56, peer),
                            (34, str(conn_id + 1)),
                            (52, _utc_now()),
                            (37, "V-REC"),
                            (11, td[11]),
                            (17, "E-REC"),
                            (150, "F"),
                            (39, "2"),
                            (55, td[55]),
                            (54, td[54]),
                            (38, td[38]),
                            (14, td[38]),
                            (6, "100"),
                            (32, td[38]),
                            (31, "100"),
                        ],
                    )
                )
                await writer.drain()
                await asyncio.sleep(0.2)
        except Exception:
            pass
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    port = int(server.sockets[0].getsockname()[1])
    venue = FixVenue(
        host="127.0.0.1",
        port=port,
        sender_comp_id="GT_DEAD",
        target_comp_id="EXCH",
        heart_bt_int=1,
        reconnect=True,
    )
    try:
        await venue.connect()
        # Wait for TestRequest (~1.25s) + dead timeout (+1s) + reconnect (~0.5s)
        for _ in range(80):
            if connections >= 2 and venue._connected.is_set():
                break
            await asyncio.sleep(0.1)
        assert connections >= 2
        assert any("MsgSeqNum" in r for r in venue.rejects)
        rep = await venue.submit(Order("after-dead", "BTC/USD", Side.BUY, 1.0, OrderType.MARKET))
        assert rep.status is OrderStatus.FILLED
    finally:
        await venue.close()
        server.close()
        await server.wait_closed()


def test_status_mapping_and_comm_types() -> None:
    # Done for Day (39=3) -> EXPIRED (terminal), Cancelled after partial fill (39=4, 150=1) -> CANCELLED
    dfd = fix_frame(
        "8",
        [
            (49, "EX"),
            (56, "GT"),
            (34, "1"),
            (52, _utc_now()),
            (37, "V1"),
            (11, "c1"),
            (17, "e1"),
            (150, "3"),
            (39, "3"),
            (55, "AAPL"),
            (54, "1"),
            (38, "10"),
            (14, "0"),
            (6, "0"),
        ],
    )
    rep_dfd, _ = decode_exec_report_cpp(dfd)
    assert rep_dfd.status is OrderStatus.EXPIRED and rep_dfd.status.is_final

    cxl_after_partial = fix_frame(
        "8",
        [
            (49, "EX"),
            (56, "GT"),
            (34, "2"),
            (52, _utc_now()),
            (37, "V2"),
            (11, "c2"),
            (17, "e2"),
            (150, "1"),
            (39, "4"),
            (55, "AAPL"),
            (54, "1"),
            (38, "10"),
            (14, "4"),
            (6, "100"),
        ],
    )
    rep_cxl, _ = decode_exec_report_cpp(cxl_after_partial)
    assert rep_cxl.status is OrderStatus.CANCELLED and rep_cxl.status.is_final

    # CommType 13=1 (per unit) and 13=2 (percentage)
    per_unit = fix_frame(
        "8",
        [
            (49, "EX"),
            (56, "GT"),
            (34, "3"),
            (52, _utc_now()),
            (37, "V3"),
            (11, "c3"),
            (17, "e3"),
            (150, "F"),
            (39, "2"),
            (55, "AAPL"),
            (54, "1"),
            (38, "10"),
            (14, "10"),
            (6, "50"),
            (32, "10"),
            (31, "50"),
            (12, "0.05"),
            (13, "1"),
        ],
    )
    assert math.isclose(decode_exec_report_cpp(per_unit)[0].commission, 0.5)

    pct_comm = fix_frame(
        "8",
        [
            (49, "EX"),
            (56, "GT"),
            (34, "4"),
            (52, _utc_now()),
            (37, "V4"),
            (11, "c4"),
            (17, "e4"),
            (150, "F"),
            (39, "2"),
            (55, "AAPL"),
            (54, "1"),
            (38, "10"),
            (14, "10"),
            (6, "200"),
            (32, "10"),
            (31, "200"),
            (12, "0.1"),
            (13, "2"),
        ],
    )
    assert math.isclose(decode_exec_report_cpp(pct_comm)[0].commission, 2.0)


@pytest.mark.asyncio
async def test_commissions_restart_partials_and_trade_bust() -> None:
    acceptor = MockFixAcceptor(fill_price=100.0)
    port = await acceptor.start()
    v1 = FixVenue(
        host="127.0.0.1",
        port=port,
        sender_comp_id="GT_ACC",
        target_comp_id="EXCH",
        initial_cash=10_000.0,
    )
    try:
        await v1.connect()
        lim = Order("p-ord", "ETH/USD", Side.BUY, 4.0, OrderType.LIMIT, limit_price=100.0)
        await v1.submit(lim)

        await acceptor.fill_open_order("p-ord", fill_price=100.0, fill_qty=2.0, commission=1.0, exec_id="E1")
        await asyncio.sleep(0.05)
        await v1.close()
        saved = v1.save_state()

        # Restart FixVenue from saved state; second partial fill must not double-count first fill
        v2 = FixVenue(
            host="127.0.0.1",
            port=port,
            sender_comp_id="GT_ACC",
            target_comp_id="EXCH",
            initial_cash=10_000.0,
        )
        v2.load_state(saved)
        await v2.connect()
        await acceptor.fill_open_order("p-ord", fill_price=100.0, fill_qty=2.0, commission=1.0, exec_id="E2")
        await asyncio.sleep(0.05)

        acct = await v2.account(["ETH/USD"])
        assert math.isclose(acct.positions["ETH/USD"], 4.0)
        assert math.isclose(acct.cash, 10_000.0 - 400.0 - 2.0)
        assert math.isclose(v2._orders["p-ord"].commission, 2.0)

        # Trade cancel / bust (150=H) of 2 units reverses position and cash in both FixVenue and Engine
        from gammatrade.core.engine import Engine

        eng = Engine(CostConfig(cash=10_000.0), live=True)
        eng.on_tick(Tick("ETH/USD", 100.0, 1_700_000_000_000, 99.5, 100.5))
        eng.submit(Order("p-ord", "ETH/USD", Side.BUY, 5.0, OrderType.LIMIT, limit_price=100.0))
        eng.venue_update("p-ord", OrderStatus.PARTIAL_FILL, 4.0, 100.0, 2.0, 1_700_000_001_000)

        await acceptor.bust_trade("p-ord", bust_qty=2.0, bust_price=100.0)
        await asyncio.sleep(0.05)
        acct_after = await v2.account(["ETH/USD"])
        assert math.isclose(acct_after.positions["ETH/USD"], 2.0)
        assert math.isclose(acct_after.cash, 10_000.0 - 200.0 - 2.0)
        vo_bust = v2._orders["p-ord"]
        eng.venue_update(
            "p-ord",
            vo_bust.status,
            vo_bust.filled_quantity,
            vo_bust.average_price,
            vo_bust.commission,
            1_700_000_002_000,
            vo_bust.message,
        )
        assert math.isclose(eng.position("ETH/USD").quantity, 2.0)
        await v2.close()
    finally:
        await acceptor.stop()


@pytest.mark.asyncio
async def test_logon_credentials_tags_and_tls(tmp_path: Path) -> None:
    refusing = MockFixAcceptor(refuse_logon_reason="Session outside trading window")
    r_port = await refusing.start()
    v_ref = FixVenue(host="127.0.0.1", port=r_port, reconnect=False)
    try:
        with pytest.raises(VenueError, match="Session outside trading window"):
            await v_ref.connect()
    finally:
        await v_ref.close()
        await refusing.stop()

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = dt.datetime.now(dt.UTC)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=1))
        .not_valid_after(now + dt.timedelta(hours=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.IPv4Address("127.0.0.1"))]), False
        )
        .sign(key, hashes.SHA256())
    )
    cert_path = tmp_path / "fix.crt"
    key_path = tmp_path / "fix.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )

    server_ssl = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ssl.load_cert_chain(str(cert_path), str(key_path))
    client_ssl = ssl.create_default_context(cafile=str(cert_path))

    acceptor = MockFixAcceptor(
        fill_price=300.0,
        ssl_context=server_ssl,
        expected_username="trader1",
        expected_password="secret",
    )
    port = await acceptor.start()
    venue = FixVenue(
        host="127.0.0.1",
        port=port,
        sender_comp_id="GT_TLS",
        target_comp_id="EXCH",
        ssl_context=client_ssl,
        username="trader1",
        password="secret",
        account="ACCT-99",
        short_sell_side=True,
        custom_tags={50: "SUB1"},
    )
    try:
        await venue.connect()
        # Order IDs >= 64 bytes raise explicitly instead of silently truncating
        with pytest.raises(VenueError, match="ClOrdID"):
            await venue.submit(Order("x" * 64, "BTC/USD", Side.BUY, 1.0, OrderType.MARKET))

        # Account (1), custom tag (50), and short-sell side (54=5) sent over TLS
        rep = await venue.submit(Order("short-1", "BTC/USD", Side.SELL, 1.0, OrderType.MARKET))
        assert rep.status is OrderStatus.FILLED
        logon_msg = next(m for m in acceptor.received_messages if m.get(35) == "A")
        assert logon_msg.get(553) == "trader1" and logon_msg.get(554) == "secret"
        ord_msg = next(m for m in acceptor.received_messages if m.get(35) == "D")
        assert ord_msg.get(1) == "ACCT-99"
        assert ord_msg.get(50) == "SUB1"
        assert ord_msg.get(54) == "5"
    finally:
        await venue.close()
        await acceptor.stop()


@pytest.mark.asyncio
async def test_shutdown_saves_when_close_raises(tmp_path: Path) -> None:
    """If venue.close() fails during shutdown, on_stop and final state save must still succeed."""
    from gammatrade.live.state import list_sessions

    stopped_called = False

    class _FailingCloseVenue(_DummyTicks):
        name = "failing_close"
        trades = True

        async def submit(self, order: Order) -> VenueOrder:
            return VenueOrder(order.client_order_id, "v-1", OrderStatus.SUBMITTED)

        async def cancel(self, order: Order, venue_order_id: str) -> None:
            pass

        async def close(self) -> None:
            raise RuntimeError("socket teardown failed")

    class _Strat(Strategy):
        def on_bar(self, bar: Bar) -> None:
            pass

        def on_stop(self) -> None:
            nonlocal stopped_called
            stopped_called = True

    db_path = tmp_path / "close_err.db"
    venue = _FailingCloseVenue()
    session = LiveSession(
        _Strat(),
        ["BTC/USD"],
        prices=venue,
        venue=venue,
        costs=CostConfig(cash=10_000.0),
        store=SessionStore("close-err", path=db_path),
        warm_up=0,
    )

    async def stop_soon() -> None:
        await asyncio.sleep(0.05)
        session.stop()

    stopper = asyncio.create_task(stop_soon())
    await session.run()
    await stopper

    assert stopped_called
    rows = list_sessions(path=db_path)
    assert len(rows) == 1 and rows[0]["name"] == "close-err"
    assert rows[0]["running"] is False


@pytest.mark.asyncio
async def test_high_seq_logout_and_refused_amend(
    tmp_path: Path,
) -> None:
    """High-sequence Logout (35=5) during Logon surfaces tag 58, and refused amends do not fire on_order."""

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw = await read_fix_frame(reader)
            t = parse_tags(raw)
            writer.write(
                fix_frame(
                    "5",
                    [
                        (49, t[56]),
                        (56, t[49]),
                        (34, "12"),  # Higher than client expected_in_seq=1
                        (52, _utc_now()),
                        (58, "MsgSeqNum too low, expecting 15 but received 1"),
                    ],
                )
            )
            await writer.drain()
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    port = int(server.sockets[0].getsockname()[1])
    venue = FixVenue(host="127.0.0.1", port=port, reconnect=False)
    try:
        with pytest.raises(VenueError, match="MsgSeqNum too low"):
            await venue.connect()
    finally:
        await venue.close()
        server.close()
        await server.wait_closed()

    # Refused amend should not report REJECTED to strategy.on_order while the order is still open
    seen_reports: list[OrderStatus] = []

    class _NoAmend(_DummyTicks):
        name = "no_amend_check"
        trades = True

        async def submit(self, order: Order) -> VenueOrder:
            return VenueOrder(order.client_order_id, "v-1", OrderStatus.SUBMITTED)

        async def cancel(self, order: Order, venue_order_id: str) -> None:
            pass

    class _Watcher(Strategy):
        def on_bar(self, bar: Bar) -> None:
            pass

        def on_tick(self, tick: Tick) -> None:
            if not self.open_orders(tick.symbol):
                self.buy(tick.symbol, 1.0, limit=100.0)

        def on_order(self, report) -> None:  # type: ignore[no-untyped-def]
            seen_reports.append(report.status)

    v = _NoAmend()
    s = LiveSession(
        _Watcher(),
        ["BTC/USD"],
        prices=v,
        venue=v,
        costs=CostConfig(cash=10_000.0),
        store=SessionStore("amend-alive", path=tmp_path / "amend_alive.db"),
        warm_up=0,
    )

    async def drive() -> None:
        try:
            for _ in range(40):
                if s._orders and next(iter(s._orders.values())).sent:
                    break
                await asyncio.sleep(0.025)
            cid = next(iter(s._orders))
            rep = s.amend(cid, quantity=0.5, limit_price=99.0)
            assert rep is not None and rep.status is OrderStatus.REJECTED
        finally:
            s.stop()

    d = asyncio.create_task(drive())
    await s.run()
    await d
    assert OrderStatus.REJECTED not in seen_reports


async def test_a_session_hears_that_a_trade_was_cancelled(tmp_path, monkeypatch):
    class Quiet(Strategy):
        def on_bar(self, bar: Bar) -> None:
            pass

    async def held(quantity: float) -> None:
        for _ in range(300):
            if session.engine.position("ETH/USD").quantity == quantity:
                return
            await asyncio.sleep(0.01)
        raise AssertionError(f"holds {session.engine.position('ETH/USD').quantity}, not {quantity}")

    monkeypatch.setenv("GAMMATRADE_HOME", str(tmp_path))
    acceptor = MockFixAcceptor(fill_price=200.0)
    venue = FixVenue(port=await acceptor.start(), initial_cash=10_000)
    session = LiveSession(
        Quiet(), ["ETH/USD"], _DummyTicks(), venue, costs=CostConfig(cash=10_000), warm_up=0
    )
    task = asyncio.create_task(session.run())
    try:
        while not session.engine.last_price("ETH/USD"):
            await asyncio.sleep(0.01)
        bought = session.strategy.buy("ETH/USD", 10)
        await held(10)
        await acceptor.bust_trade(bought.client_order_id, bust_qty=4, bust_price=200.0)
        await held(6)
        # Close at a profit, then bust the closing trade: realized_pnl and average_price must reverse
        acceptor.fill_price = 250.0
        sold = session.strategy.sell("ETH/USD", 6)
        await held(0)
        assert session.engine.portfolio().realized_pnl == pytest.approx(300.0)
        await acceptor.bust_trade(sold.client_order_id, bust_qty=6, bust_price=250.0)
        await held(6)
        assert session.engine.portfolio().realized_pnl == pytest.approx(0.0)
        assert session.engine.position("ETH/USD").realized_pnl == pytest.approx(0.0)
        assert session.engine.position("ETH/USD").average_price == pytest.approx(200.0)
        assert session.engine.portfolio().cash == pytest.approx(10_000.0 - 6 * 200.0)
    finally:
        session.stop()
        await asyncio.wait_for(task, 15)
        await acceptor.stop()
