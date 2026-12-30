"""Tests for lock-free IPC, L2 order books, native C++ batch AlphaVerify, FIX 4.4, ablation, and PortfolioLab."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fix_mock import MockFixAcceptor

from gammatrade import (
    BookLevel,
    CostConfig,
    DataEvent,
    Order,
    OrderBook,
    OrderStatus,
    OrderType,
    Side,
    Strategy,
    benchmark_ipc,
    cli,
    native,
)
from gammatrade.core.engine import Engine
from gammatrade.data import synthetic_bars
from gammatrade.venues.fix import FixVenue
from gammatrade.verify import (
    Lab,
    PortfolioLab,
    RegimeStress,
    SignalAblation,
    Status,
    benjamini_hochberg,
    regime_switching_bars,
    verify,
)
from gammatrade.verify.checks import Overfitting, Permutation


def test_ipc_latency_benchmark_and_cli(capsys):
    stats = benchmark_ipc(2000)
    assert stats["in_process"]["samples"] == 2000
    assert stats["lock_free_spsc"]["samples"] == 2000
    assert stats["lock_free_spsc"]["p99_ns"] >= stats["lock_free_spsc"]["p50_ns"]

    cli.main(["bench", "--ipc", "--messages", "1000", "--json"])
    out = json.loads(capsys.readouterr().out)
    assert "lock_free_spsc" in out and "in_process" in out


def test_l2_order_book_depth_walking_and_cpp_plugin(tmp_path: Path):
    book = OrderBook(
        symbol="BTC/USD",
        timestamp_ms=1_700_000_000_000,
        bids=(BookLevel(100.0, 2.0), BookLevel(99.5, 4.0)),
        asks=(BookLevel(101.0, 2.0), BookLevel(102.0, 3.0)),
    )
    assert book.best_bid == 100.0
    assert book.best_ask == 101.0
    assert book.mid_price == 100.5
    filled, vwap = book.walk(Side.BUY, 4.0)
    assert filled == pytest.approx(4.0)
    assert vwap == pytest.approx(101.5)

    engine = Engine(CostConfig(cash=100_000, commission_bps=0, slippage_bps=0))
    engine.on_book(book)
    rep = engine.submit(Order("b1", "BTC/USD", Side.BUY, 4.0, created_ms=book.timestamp_ms))
    assert rep.status is OrderStatus.FILLED
    assert rep.average_price == pytest.approx(101.5)

    root = Path(__file__).resolve().parents[1]
    lib_path = native.build(root / "examples/cpp/book_imbalance.cpp", tmp_path / f"book_imb{native.ENDING}")
    strat = cli.load_strategy(f"{lib_path}:book_imbalance")

    class MiniBroker:
        def __init__(self, eng: Engine) -> None:
            self.engine = eng
            self.now_ms = 1_700_000_000_000
            self.submitted: list[Order] = []

        def submit(self, order: Order):
            self.submitted.append(order)
            return self.engine.submit(order)

        def cancel(self, client_order_id: str) -> None:
            self.engine.cancel(client_order_id)

    eng2 = Engine(CostConfig(cash=100_000, commission_bps=0, slippage_bps=0))
    broker = MiniBroker(eng2)
    strat.start(broker)  # type: ignore[arg-type]
    bull_book = OrderBook(
        symbol="BTC/USD",
        timestamp_ms=1_700_000_000_000,
        bids=(BookLevel(100.0, 20.0), BookLevel(99.9, 10.0)),
        asks=(BookLevel(100.1, 2.0), BookLevel(100.2, 2.0)),
    )
    eng2.on_book(bull_book)
    strat.on_book(bull_book)
    assert len(broker.submitted) == 1
    assert broker.submitted[0].side is Side.BUY


def test_native_cpp_multithreaded_batch_alphaverify(tmp_path: Path):
    from gammatrade.verify.lab import Run

    root = Path(__file__).resolve().parents[1]
    lib_path = native.build(root / "examples/cpp/trend.cpp", tmp_path / f"trend_batch{native.ENDING}")
    bars = synthetic_bars(["BTC/USD"], 400, seed=11)

    with Lab(f"{lib_path}:trend", bars, grid={"fast": [6, 12], "slow": [30, 48]}, workers=2) as lab:
        assert lab._can_use_native_batch([Run()]) is True
        report = verify(lab, [Permutation(runs=25), Overfitting(blocks=6)])
        assert report["permutation"].numbers["runs"] == 25.0
        assert report["overfitting"].status is not Status.SKIP


@pytest.mark.asyncio
async def test_fix44_venue_end_to_end_tcp():
    acceptor = MockFixAcceptor(fill_price=64500.0)
    port = await acceptor.start()
    venue = FixVenue(host="127.0.0.1", port=port, sender_comp_id="GT_TEST", target_comp_id="MOCK_EX")
    try:
        await venue.connect()
        mkt = Order("ord-mkt-1", "BTC/USD", Side.BUY, 0.5, type=OrderType.MARKET)
        res = await venue.submit(mkt)
        assert res.status is OrderStatus.FILLED
        assert res.filled_quantity == pytest.approx(0.5)
        assert res.average_price == pytest.approx(64500.0)
        assert res.venue_order_id.startswith("FIX-")

        lmt = Order("ord-lmt-2", "BTC/USD", Side.BUY, 1.0, type=OrderType.LIMIT, limit_price=60000.0)
        res_lmt = await venue.submit(lmt)
        assert res_lmt.status is OrderStatus.SUBMITTED
        await venue.cancel(lmt, res_lmt.venue_order_id)
        found = await venue.find_order(mkt, res.venue_order_id)
        assert found is not None and found.status is OrderStatus.FILLED
    finally:
        await venue.close()
        await acceptor.stop()
    assert "A" in acceptor.received_types
    assert "D" in acceptor.received_types
    assert "F" in acceptor.received_types


def test_signal_ablation_purged_cscv_and_regime_stress():
    bars = regime_switching_bars(["BTC/USD"], count=350, seed=5)
    # Construct a genuinely informative external signal (direction of next-window trend)
    events: list[DataEvent] = []
    for i, b in enumerate(bars):
        look = bars[min(len(bars) - 1, i + 3)].close / b.close - 1.0
        events.append(DataEvent("macro", b.timestamp_ms, {"signal": 1.0 if look > 0 else -1.0}))

    class ExternalDriven(Strategy):
        threshold = 0.0

        def on_start(self):
            self.sig = 0.0

        def on_data(self, event: DataEvent):
            self.sig = float(event.values.get("signal", 0.0))

        def on_bar(self, bar):
            if self.sig > self.threshold and not self.position(bar.symbol).is_open:
                self.buy(bar.symbol, self.size(bar.symbol, 0.8))
            elif self.sig <= self.threshold:
                self.close(bar.symbol)

    lab = Lab(
        ExternalDriven,
        bars,
        events=events,
        costs=CostConfig(commission_bps=1, slippage_bps=0),
        workers=1,
    )
    ablation = SignalAblation(runs=25).run(lab)
    assert ablation.status is Status.PASS
    assert ablation.numbers["signal_lift"] > 0

    stress = RegimeStress().run(lab)
    assert "flash_crash_dd" in stress.numbers
    assert "volatility_shock_dd" in stress.numbers
    assert "liquidity_drought_dd" in stress.numbers

    cscv_lab = Lab(
        "sma_crossover",
        bars,
        grid={"fast": [5, 10, 15], "slow": [25, 40]},
        workers=1,
    )
    pbo = Overfitting(blocks=6, embargo_pct=0.02).run(cscv_lab)
    assert pbo.status is not Status.SKIP
    assert pbo.numbers["embargo_bars"] >= 1


def test_portfolio_lab_allocators_and_fdr(capsys):
    bars = regime_switching_bars(["BTC/USD", "ETH/USD"], count=300, seed=3)
    lab = PortfolioLab(["sma_crossover", "donchian_breakout", "bollinger_reversion"], bars)
    for alloc in ("equal_weight", "inverse_vol", "min_variance", "max_sharpe"):
        rep = lab.evaluate(allocator=alloc, mc_paths=200)
        assert sum(rep.weights.values()) == pytest.approx(1.0, abs=1e-4)
        assert all(w >= -1e-6 for w in rep.weights.values())
        assert rep.stressed_volatility >= rep.annual_volatility - 1e-6

    bh = benjamini_hochberg([0.005, 0.02, 0.40], alpha=0.05)
    assert bh[0][1] is True
    assert bh[1][1] is True
    assert bh[2][1] is False

    cli.main(
        ["portfolio", "sma_crossover", "donchian_breakout", "--source", "synthetic", "-s", "AAA", "--json"]
    )
    p_json = json.loads(capsys.readouterr().out)
    assert p_json["allocator"] == "min_variance"
    assert len(p_json["weights"]) == 2

    cli.main(
        [
            "compare",
            "sma_crossover",
            "donchian_breakout",
            "--source",
            "synthetic",
            "-s",
            "AAA",
            "--verify",
            "--perm-runs",
            "10",
        ]
    )
    assert "FDR q" in capsys.readouterr().out
