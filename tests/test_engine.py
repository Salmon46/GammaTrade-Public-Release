import pytest

from gammatrade import Bar, CostConfig, RiskConfig, Tick
from gammatrade.core.engine import Engine, benchmark
from gammatrade.core.models import (
    BookLevel,
    Exits,
    Order,
    OrderBook,
    OrderStatus,
    OrderType,
    RejectReason,
    Side,
)

FREE = CostConfig(cash=10_000, slippage_bps=0, commission_bps=0)


def bar(price: float, ts: int = 1, symbol: str = "X", **changes: float) -> Bar:
    values = {"open": price, "high": price, "low": price, "close": price, "volume": 1e6} | changes
    return Bar(symbol, ts, **values)


def order(quantity: float, side: Side = Side.BUY, name: str = "a", **fields) -> Order:
    return Order(name, "X", side, quantity, **fields)


def test_market_order_fills_at_the_next_open():
    engine = Engine(FREE)
    engine.on_bars([bar(100)])
    assert engine.submit(order(10)).status is OrderStatus.SUBMITTED
    (fill,) = engine.on_bars([bar(105, 2, open=102)])
    assert (fill.status, fill.last_price, fill.last_quantity) == (OrderStatus.FILLED, 102, 10)
    assert engine.portfolio().cash == pytest.approx(10_000 - 1_020)
    assert engine.equity() == pytest.approx(10_030)


def test_costs():
    engine = Engine(CostConfig(cash=10_000, slippage_bps=10, commission_bps=20))
    engine.on_bars([bar(100)])
    engine.submit(order(10))
    (fill,) = engine.on_bars([bar(100, 2)])
    assert fill.last_price == pytest.approx(100.1)
    assert fill.commission == pytest.approx(1001 * 0.002)


def test_partial_fills_when_volume_is_limited():
    engine = Engine(CostConfig(cash=10_000, slippage_bps=0, commission_bps=0, max_volume_share=0.1))
    engine.on_bars([bar(10)])
    engine.submit(order(25))
    fills = [engine.on_bars([bar(10, t, volume=100)])[0] for t in (2, 3, 4)]
    assert [f.last_quantity for f in fills] == [10, 10, 5]
    assert fills[-1].status is OrderStatus.FILLED


@pytest.mark.parametrize(
    ("exits", "next_bar", "price"),
    [
        (Exits(stop_loss=95), {"low": 90}, 95),
        (Exits(stop_loss=95), {"open": 92, "low": 90}, 92),  # opened below the stop
        (Exits(take_profit=110), {"high": 115}, 110),
        (Exits(stop_loss=95, take_profit=110), {"low": 90, "high": 115}, 95),  # assumes the worse one
        (Exits(trailing_stop=0.1), {"low": 85}, 90),
    ],
)
def test_exits(exits, next_bar, price):
    engine = Engine(FREE)
    engine.on_bars([bar(100)])
    engine.submit(order(10, exits=exits))
    engine.on_bars([bar(100, 2)])
    reports = engine.on_bars([bar(100, 3, **next_bar)])
    assert reports[-1].is_exit
    assert reports[-1].last_price == pytest.approx(price)
    assert not engine.position("X").is_open


@pytest.mark.parametrize(
    ("risk", "wanted", "reason"),
    [
        (RiskConfig(max_order_size=5), order(6), RejectReason.MAX_ORDER_SIZE),
        (RiskConfig(max_order_value=500), order(6), RejectReason.MAX_ORDER_VALUE),
        (RiskConfig(), order(-1), RejectReason.INVALID_ORDER),
        (RiskConfig(), order(0), RejectReason.INVALID_ORDER),
    ],
)
def test_refused_orders(risk, wanted, reason):
    engine = Engine(FREE, risk)
    engine.on_bars([bar(100)])
    report = engine.submit(wanted)
    assert report.status is OrderStatus.REJECTED
    assert report.reject_reason is reason


def test_never_goes_short_by_accident():
    engine = Engine(FREE)
    engine.on_bars([bar(100)])
    assert engine.submit(order(1, Side.SELL)).status is OrderStatus.REJECTED


def test_shorting_when_allowed():
    engine = Engine(FREE, RiskConfig(allow_short=True))
    engine.on_bars([bar(100)])
    engine.submit(order(10, Side.SELL))
    engine.on_bars([bar(100, 2)])
    engine.on_bars([bar(90, 3)])
    assert engine.position("X").quantity == -10
    assert engine.equity() == pytest.approx(10_100)


def test_live_engine_books_only_what_the_venue_reports():
    engine = Engine(FREE, live=True)
    engine.on_tick(Tick("X", 100, 1))
    engine.submit(order(10))
    assert not engine.on_tick(Tick("X", 101, 2))
    update = ("a", OrderStatus.PARTIAL_FILL, 4, 100.0, 0.5, 3)
    assert engine.venue_update(*update).last_quantity == 4
    assert engine.venue_update(*update) is None  # the same news again
    assert engine.venue_update("a", OrderStatus.FILLED, 10, 101.0, 1.0, 4).last_quantity == 6
    portfolio = engine.portfolio()
    assert portfolio.cash == pytest.approx(10_000 - 1_010 - 1.0)
    assert engine.position("X").average_price == pytest.approx(101)


def test_exit_ids_differ_between_engines():
    ids = set()
    for _ in range(5):
        engine = Engine(FREE, live=True)
        engine.on_tick(Tick("X", 100, 1))
        engine.submit(order(1, exits=Exits(stop_loss=95)))
        engine.venue_update("a", OrderStatus.FILLED, 1, 100.0, 0, 2)
        (report,) = engine.on_tick(Tick("X", 90, 3))
        assert report.client_order_id.isalnum()
        assert len(report.client_order_id) <= 36
        ids.add(report.client_order_id)
    assert len(ids) == 5


def test_restore():
    first = Engine(FREE)
    first.on_bars([bar(100)])
    first.submit(order(10, exits=Exits(stop_loss=95)))
    first.on_bars([bar(100, 2)])
    first.submit(order(10, Side.SELL, "b", type=OrderType.LIMIT, limit_price=120))
    second = Engine(FREE)
    second.restore(first.portfolio(), first.positions(), first.open_orders())
    assert second.position("X") == first.position("X")
    assert second.open_orders() == first.open_orders()
    assert second.equity() == first.equity()
    second.on_bars([bar(130, 3)])
    assert second.equity() == pytest.approx(10_300)


def test_halt_allows_closing_only():
    engine = Engine(FREE)
    engine.on_bars([bar(100)])
    engine.submit(order(10))
    engine.on_bars([bar(100, 2)])
    engine.halt("testing")
    assert engine.halt_reason == "testing"
    assert engine.submit(order(1, name="b")).reject_reason is RejectReason.HALTED
    assert engine.submit(order(10, Side.SELL, "c")).status is OrderStatus.SUBMITTED
    engine.resume()
    assert not engine.halt_reason


def test_symbols_that_are_too_long_are_refused():
    with pytest.raises(ValueError, match="Symbols need"):
        Engine().last_price("X" * 100)


def test_check_amend_does_not_consume_rate_limit():
    engine = Engine(FREE, RiskConfig(max_orders_per_second=2))
    engine.on_bars([bar(100, 1000)])
    o1 = Order("a", "X", Side.BUY, 1, OrderType.LIMIT, limit_price=90, created_ms=1000)
    assert engine.submit(o1).status is OrderStatus.SUBMITTED
    for price in (91, 92, 93, 94, 95):
        ok, _ = engine.check_amend("a", limit_price=price)
        assert ok
    o2 = Order("b", "X", Side.BUY, 1, OrderType.LIMIT, limit_price=88, created_ms=1000)
    assert engine.submit(o2).status is OrderStatus.SUBMITTED


def test_amend_enforces_risk_rules_allows_cooldown_and_bar_post_only():
    from gammatrade.core.parts import Cooldown, RiskRule

    class MaxThree(RiskRule):
        def check(self, order, price, account):
            return "too big" if order.quantity > 3 else None

    engine = Engine(FREE, RiskConfig(max_orders_per_second=1, rules=(MaxThree(), Cooldown(minutes=60))))
    engine.on_bars([bar(100, 1000)])
    post_only_order = Order(
        "po", "X", Side.BUY, 2, OrderType.LIMIT, limit_price=100, post_only=True, created_ms=1000
    )
    assert engine.submit(post_only_order).status is OrderStatus.SUBMITTED

    # Advance past the 1s rate-limit window with price above limit so the order stays resting.
    engine.on_bars([bar(105, 5000)])

    ok_big, rep_big = engine.check_amend("po", quantity=5)
    assert not ok_big
    assert rep_big.reject_reason is RejectReason.RULE
    rep_amend_big = engine.amend("po", quantity=5)
    assert rep_amend_big is None or rep_amend_big.reject_reason is RejectReason.RULE

    # Cooldown allows amending the same order, and bar-close post_only succeeds.
    ok, _ = engine.check_amend("po", quantity=1)
    assert ok
    amended = engine.amend("po", quantity=1)
    assert amended is not None
    assert amended.reject_reason is RejectReason.NONE
    assert amended.quantity == pytest.approx(1.0)


def waiting_order(live: bool = False, **limits) -> Engine:
    engine = Engine(FREE, RiskConfig(**limits), live=live)
    engine.on_bars([bar(100, 1000)])
    placed = order(10, type=OrderType.LIMIT, limit_price=50, created_ms=1000)
    assert engine.submit(placed).status is OrderStatus.SUBMITTED
    return engine


def test_an_order_can_always_be_made_smaller():
    from gammatrade.core.parts import RiskRule

    class Closed(RiskRule):
        now = False

        def check(self, order, price, account):
            return "closed" if Closed.now else None

    engine = waiting_order(rules=(Closed,))
    Closed.now = True
    engine.halt("maintenance")
    assert engine.check_amend("a", quantity=5)[0]
    assert engine.amend("a", quantity=5).quantity == 5
    assert not engine.check_amend("a", quantity=6)[0]
    engine.resume()
    assert engine.check_amend("a", quantity=6)[1].message.endswith("closed")
    assert engine.check_amend("a", limit_price=51)[1].message.endswith("closed")


def test_changes_that_are_sent_count_towards_the_rate_limit():
    engine = waiting_order(live=True, max_orders_per_second=3)
    sent = [engine.check_amend("a", limit_price=60 + i, now_ms=1500, record=True)[0] for i in range(5)]
    assert sent == [True, True, False, False, False]
    assert engine.check_amend("a", limit_price=70, now_ms=2600, record=True)[0]


def test_an_order_is_not_changed_at_an_old_price():
    engine = waiting_order(max_staleness_ms=5000)
    assert engine.check_amend("a", limit_price=60, now_ms=5000)[0]
    ok, report = engine.check_amend("a", limit_price=60, now_ms=7000)
    assert (ok, report.reject_reason) == (False, RejectReason.STALE_DATA)


def test_negative_or_nan_amend_is_refused():
    engine = waiting_order()
    for bad in (-1.0, float("nan"), float("inf")):
        ok, rep = engine.check_amend("a", quantity=bad)
        assert (ok, rep.reject_reason) == (False, RejectReason.INVALID_ORDER)
        am = engine.amend("a", quantity=bad)
        assert am is not None and am.status is OrderStatus.REJECTED
        assert am.reject_reason is RejectReason.INVALID_ORDER
        ok_p, rep_p = engine.check_amend("a", limit_price=bad)
        assert (ok_p, rep_p.reject_reason) == (False, RejectReason.INVALID_ORDER)
        am_p = engine.amend("a", limit_price=bad)
        assert am_p is not None and am_p.status is OrderStatus.REJECTED
        assert am_p.reject_reason is RejectReason.INVALID_ORDER
    assert engine.open_orders()[0].quantity == 10
    assert engine.open_orders()[0].limit_price == 50


def test_waiting_orders_count_towards_position_limits_and_position_share():
    from gammatrade.core.models import InstrumentSpec
    from gammatrade.core.parts import PositionShare

    # max_positions=1 blocks waiting orders on other symbols
    engine = Engine(CostConfig(cash=100_000, slippage_bps=0, commission_bps=0), RiskConfig(max_positions=1))
    engine.on_bars([Bar(sym, 1000, 100, 100, 100, 100, 1000) for sym in ("AAA", "BBB", "CCC", "DDD")])
    reports = [
        engine.submit(Order(f"o{i}", sym, Side.BUY, 10, created_ms=1000))
        for i, sym in enumerate(("AAA", "BBB", "CCC", "DDD"))
    ]
    assert [r.status for r in reports] == [
        OrderStatus.SUBMITTED,
        OrderStatus.REJECTED,
        OrderStatus.REJECTED,
        OrderStatus.REJECTED,
    ]
    assert all(r.reject_reason is RejectReason.MAX_POSITIONS for r in reports[1:])
    # Amending the single waiting order does not count against itself
    ok, _ = engine.check_amend("o0", quantity=12)
    assert ok

    # max_position_value and PositionShare count same-side waiting orders on the symbol
    e2 = Engine(
        CostConfig(cash=100_000, slippage_bps=0, commission_bps=0),
        RiskConfig(max_position_value=10_000),
    )
    e2.on_bars([Bar("AAA", 1000, 100, 100, 100, 100, 1000)])
    assert e2.submit(Order("p1", "AAA", Side.BUY, 90, created_ms=1000)).status is OrderStatus.SUBMITTED
    r2 = e2.submit(Order("p2", "AAA", Side.BUY, 20, created_ms=1000))
    assert (r2.status, r2.reject_reason) == (OrderStatus.REJECTED, RejectReason.MAX_POSITION_VALUE)

    e3 = Engine(
        CostConfig(cash=40_000, slippage_bps=0, commission_bps=0),
        RiskConfig(rules=(PositionShare(most=0.25),)),
    )
    e3.on_bars([Bar("AAA", 1000, 100, 100, 100, 100, 1000)])
    assert e3.submit(Order("s1", "AAA", Side.BUY, 80, created_ms=1000)).status is OrderStatus.SUBMITTED
    s2 = e3.submit(Order("s2", "AAA", Side.BUY, 30, created_ms=1000))
    assert (s2.status, s2.reject_reason) == (OrderStatus.REJECTED, RejectReason.RULE)

    # Per-symbol taker_fee_bps is respected by affordable() so cash never goes negative
    e4 = Engine(CostConfig(cash=10_000, slippage_bps=0, commission_bps=0), RiskConfig(max_leverage=1.0))
    e4.register_instrument(InstrumentSpec("AAA", taker_fee_bps=60.0))
    e4.on_bars([Bar("AAA", 1000, 100, 100, 100, 100, 1000)])
    e4.submit(Order("fee1", "AAA", Side.BUY, 100, created_ms=1000))
    e4.on_bars([Bar("AAA", 2000, 100, 100, 100, 100, 1000)])
    assert e4.portfolio().cash >= -1e-9


def test_lot_size_applies_to_reduced_and_partial_fills():
    from gammatrade.core.models import InstrumentSpec

    # Price rises from 70 to 100 so affordable qty (14.747) floors to 14 under lot_size=1
    e2 = Engine(CostConfig(cash=1_474.70, slippage_bps=0, commission_bps=0), RiskConfig(max_leverage=1.0))
    e2.register_instrument(InstrumentSpec("AAA", lot_size=1.0))
    e2.on_bars([Bar("AAA", 1000, 70, 70, 70, 70, 1000)])
    e2.submit(Order("r2", "AAA", Side.BUY, 20, created_ms=1000))
    reps = e2.on_bars([Bar("AAA", 2000, 100, 100, 100, 100, 1000)])
    assert len(reps) == 1
    assert reps[0].filled_quantity == pytest.approx(14.0)
    assert e2.position("AAA").quantity == pytest.approx(14.0)

    # Partial fill via max_volume_share stays quantized and keeps remaining size open
    e3 = Engine(CostConfig(cash=100_000, slippage_bps=0, commission_bps=0, max_volume_share=0.1))
    e3.register_instrument(InstrumentSpec("AAA", lot_size=1.0))
    e3.on_bars([Bar("AAA", 1000, 100, 100, 100, 100, 1000)])
    e3.submit(Order("p1", "AAA", Side.BUY, 10, created_ms=1000))
    p_reps = e3.on_bars([Bar("AAA", 2000, 100, 100, 100, 100, 37)])  # 10% = 3.7 -> quantized to 3.0
    assert len(p_reps) == 1
    assert p_reps[0].status is OrderStatus.PARTIAL_FILL
    assert p_reps[0].filled_quantity == pytest.approx(3.0)
    assert len(e3.open_orders()) == 1
    assert e3.open_orders()[0].remaining == pytest.approx(7.0)


def test_cooldown_does_not_start_when_another_rule_rejects():
    from gammatrade.core.parts import Cooldown, PositionShare

    engine = Engine(
        CostConfig(cash=10_000, slippage_bps=0, commission_bps=0),
        RiskConfig(rules=(Cooldown(minutes=60), PositionShare(most=0.25))),
    )
    engine.on_bars([Bar("AAA", 1_000_000, 100, 100, 100, 100, 1000)])
    # PositionShare rejects (50% > 25%), so Cooldown must not start
    bad = engine.submit(Order("too-big", "AAA", Side.BUY, 50, created_ms=1_000_000))
    assert bad.status is OrderStatus.REJECTED
    assert "equity" in bad.message
    good = engine.submit(Order("ok", "AAA", Side.BUY, 20, created_ms=1_060_000))
    assert good.status is OrderStatus.SUBMITTED
    blocked = engine.submit(Order("too-soon", "AAA", Side.BUY, 5, created_ms=1_120_000))
    assert blocked.status is OrderStatus.REJECTED
    assert "minutes ago" in blocked.message


def test_an_old_order_book_does_not_set_the_price():
    def engine_after(ms: int) -> Engine:
        engine = Engine(CostConfig(cash=1e6, slippage_bps=0, commission_bps=0))
        engine.on_book(OrderBook("X", 1_000, (BookLevel(99, 50),), (BookLevel(101, 50),)))
        engine.on_tick(Tick("X", 120, 1_000 + ms, 119, 121))
        return engine

    assert engine_after(1_000).submit(order(10, created_ms=2_000)).last_price == 101
    assert engine_after(60_000).submit(order(10, created_ms=61_000)).last_price == 121
    # 122 only crosses the price that is current
    late = order(1, type=OrderType.LIMIT, limit_price=122, post_only=True, created_ms=61_000)
    assert engine_after(60_000).submit(late).reject_reason is RejectReason.POST_ONLY
    early = order(1, side=Side.BUY, type=OrderType.LIMIT, limit_price=110, post_only=True, created_ms=61_000)
    assert engine_after(60_000).submit(early).status is OrderStatus.SUBMITTED


def test_benchmark():
    assert 0 < benchmark(10_000) < 100_000
