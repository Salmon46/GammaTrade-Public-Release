import dataclasses
import json
import math
import re
from pathlib import Path

import pytest

from gammatrade import Bar, CostConfig, DataEvent, RiskConfig, Strategy, backtest, optimize, walk_forward
from gammatrade.backtest.optimize import _score
from gammatrade.data import synthetic_bars
from gammatrade.indicators import SMA

FREE = CostConfig(cash=10_000, slippage_bps=0, commission_bps=0)
DAY = 86_400_000


def daily(prices, symbol="X"):
    return [Bar(symbol, (i + 1) * DAY, p, p, p, p, 1e6) for i, p in enumerate(prices)]


class BuyFirst(Strategy):
    def on_start(self):
        self.count = 0

    def on_bar(self, bar):
        self.count += 1
        if self.count == 1:
            self.buy(bar.symbol, 100)
        if self.count == 40:
            self.close(bar.symbol)


def test_numbers_by_hand():
    prices = [100.0] * 2 + [110.0] * 20 + [99.0] * 10 + [120.0] * 20
    result = backtest(BuyFirst(), daily(prices), costs=FREE)
    m = result.metrics
    assert m.return_pct == pytest.approx(20)
    assert m.buy_and_hold_pct == pytest.approx(20)
    assert m.max_drawdown_pct == pytest.approx(10)  # 11,000 down to 9,900
    assert m.trades == 1
    assert result.trades[0].pnl == pytest.approx(2_000)
    assert result.trades[0].return_pct == pytest.approx(20)
    assert m.sharpe > 0


def test_same_trades_as_backtrader():
    """scripts/compare_with_backtrader.py wrote what backtrader makes of the same strategy and prices."""

    class Crossover(Strategy):
        def on_start(self):
            self.fast, self.slow = self.indicator(SMA, 10), self.indicator(SMA, 30)

        def on_bar(self, bar):
            up = self.fast[bar.symbol].value > self.slow[bar.symbol].value
            held = self.position(bar.symbol).quantity
            if held == 0:
                if up:
                    self.buy(bar.symbol, 3)
                else:
                    self.sell(bar.symbol, 2)
            elif up != (held > 0):
                self.close(bar.symbol)

    expected = json.loads((Path(__file__).parent / "data" / "backtrader.json").read_text())
    result = backtest(
        Crossover(),
        synthetic_bars(["TEST"], 3000),
        costs=CostConfig(cash=100_000, commission_bps=10, slippage_bps=0),
        risk=RiskConfig(allow_short=True),
    )
    assert len(result.trades) > 100
    assert [t.pnl for t in result.trades] == pytest.approx(expected["profits"], abs=1e-8)
    assert result.metrics.final_equity == pytest.approx(expected["final_equity"], abs=1e-6)


def test_a_strategy_never_sees_the_future():
    """Changing later bars must not change anything that happened before."""
    bars = synthetic_bars(("AAA",), 1000)
    changed = bars[:600] + [
        Bar(b.symbol, b.timestamp_ms, b.open * 2, b.high * 2, b.low * 2, b.close * 2, b.volume)
        for b in bars[600:]
    ]
    for name in ("sma_crossover", "donchian_breakout", "bollinger_reversion", "trend_momentum"):
        a, b = backtest(name, bars), backtest(name, changed)
        assert a.equity[:600] == b.equity[:600]


def test_same_input_same_result():
    bars = synthetic_bars(count=800)
    assert backtest("sma_crossover", bars).equity == backtest("sma_crossover", bars).equity


def test_equity_matches_the_trades():
    result = backtest("sma_crossover", synthetic_bars(("AAA",), 2000))
    open_pnl = sum(p.unrealized_pnl for p in result.positions)
    closed = sum(t.pnl for t in result.trades)
    entry_fees = sum(r.commission for r in result.reports if r.last_quantity) - sum(
        t.commission for t in result.trades
    )
    assert result.equity[-1] == pytest.approx(100_000 + closed + open_pnl - entry_fees)


def test_events_arrive_in_time():
    class Listener(Strategy):
        def on_start(self):
            self.log = []

        def on_bar(self, bar):
            self.log.append(bar.timestamp_ms)

        def on_data(self, event):
            self.log.append(event.values["x"])

    strategy = Listener()
    backtest(strategy, daily([1, 1, 1]), events=[DataEvent("s", 2 * DAY, {"x": "news"})])
    assert strategy.log == [DAY, "news", 2 * DAY, 3 * DAY]


def test_unsorted_or_missing_bars_are_refused():
    with pytest.raises(ValueError, match="sorted"):
        backtest("sma_crossover", daily([1, 2])[::-1])
    with pytest.raises(ValueError, match="no bars"):
        backtest("sma_crossover", [])


def test_optimize_checks_the_winner_on_unseen_bars():
    bars = synthetic_bars(("AAA",), 1500)
    trials = optimize("sma_crossover", bars, {"fast": [5, 10], "slow": [30, 60]}, workers=1)
    assert len(trials) == 4
    assert all(t.test for t in trials)
    scores = [t.train.sharpe for t in trials]
    assert scores == sorted(scores, reverse=True)
    # The test result is a normal backtest of the last 30%, with the indicators already warm
    cut = 1050
    alone = backtest(find(trials[0].params), bars[cut:], warm_up=bars[:cut], keep_indicators=False)
    assert alone.metrics.return_pct == pytest.approx(trials[0].test.return_pct)


def find(params):
    from gammatrade import load_strategy

    return load_strategy("sma_crossover", **params)


def test_optimize_with_worker_processes_gives_the_same():
    bars = synthetic_bars(("AAA",), 1200)
    grid = {"fast": [5, 10, 15], "slow": [30, 60]}
    assert optimize("sma_crossover", bars, grid, workers=2) == optimize(
        "sma_crossover", bars, grid, workers=1
    )


def test_walk_forward():
    result = walk_forward(
        "sma_crossover",
        synthetic_bars(("AAA",), 2000),
        {"fast": [5, 10], "slow": [30, 60]},
        windows=3,
        workers=1,
    )
    assert len(result.windows) == 3
    # One curve over all test periods, that follow each other without a gap
    growth = math.prod(1 + w.test.return_pct / 100 for w in result.windows)
    assert result.return_pct == pytest.approx(100 * (growth - 1))
    assert result.metrics.trades == sum(w.test.trades for w in result.windows)
    assert result.metrics.max_drawdown_pct >= max(w.test.max_drawdown_pct for w in result.windows) - 1e-9
    assert len(result.equity) == len(result.timestamps_ms) == len(set(result.timestamps_ms))
    assert [w.test_start_ms - 3_600_000 for w in result.windows[1:]] == [
        w.test_end_ms for w in result.windows[:-1]
    ]


def test_optimize_without_a_score():
    bars = synthetic_bars(("AAA",), 400)
    with pytest.raises(ValueError, match="less than 30 days"):
        optimize("sma_crossover", bars, {"fast": [5, 10]}, workers=1)
    assert optimize("sma_crossover", bars, {"fast": [5, 10]}, workers=1, objective="return_pct")


def test_winning_every_trade_is_the_best_profit_factor():
    result = backtest("sma_crossover", synthetic_bars(("AAA",), 1200)).metrics
    perfect = dataclasses.replace(result, profit_factor=None, trades=5, return_pct=3.0)
    idle = dataclasses.replace(result, profit_factor=None, trades=0, return_pct=0.0)
    good = dataclasses.replace(result, profit_factor=2.0)
    assert sorted([idle, good, perfect], key=lambda m: _score(m, "profit_factor")) == [idle, good, perfect]


def test_optimize_does_not_hide_mistakes_in_a_strategy():
    class Broken(Strategy):
        period = 5

        def on_bar(self, bar):
            raise ValueError("a bug")

    with pytest.raises(ValueError, match="a bug"):
        optimize(Broken, synthetic_bars(("AAA",), 400), {"period": [1, 2]}, objective="return_pct")


def test_optimize_with_events_and_a_class_from_a_notebook():
    class Weather(Strategy):
        above = 0.5

        def on_data(self, event):
            if event.values["x"] > self.above:
                self.buy("AAA", 1)

    bars = synthetic_bars(("AAA",), 400)
    events = [DataEvent("test", bars[i].timestamp_ms, {"x": 1}) for i in (10, 350)]
    # The class can't be sent to other processes, so this has to notice and run in one
    trials = optimize(Weather, bars, {"above": [0.5, 2]}, objective="return_pct", events=events)
    traded = {t.params["above"]: t.test.commission > 0 for t in trials}
    assert traded == {0.5: True, 2.0: False}


def test_missing_prices_are_refused():
    bars = synthetic_bars(("AAA",), 5)
    bars[3] = dataclasses.replace(bars[3], close=math.nan)
    with pytest.raises(ValueError, match="A price of AAA is missing"):
        backtest("sma_crossover", bars)


def test_trades_as_csv(tmp_path):
    result = backtest("sma_crossover", synthetic_bars(("AAA",), 1200))
    lines = result.save_trades(tmp_path / "out" / "trades.csv").read_text().splitlines()
    assert lines[0].startswith("symbol,side,quantity")
    assert len(lines) == len(result.trades) + 1
    assert lines[1].startswith("AAA,long,")


@pytest.mark.parametrize("grid", [{}, {"nope": [1]}, {"fast": []}])
def test_bad_grids_are_refused(grid):
    with pytest.raises(ValueError):
        optimize("sma_crossover", synthetic_bars(count=100), grid, workers=1)


def test_report(tmp_path):
    result = backtest("trend_momentum", synthetic_bars(count=800))
    page = result.save_report(tmp_path / "out" / "report.html").read_text(encoding="utf-8")
    data = json.loads(re.search(r'type="application/json">(.*?)</script>', page, re.S)[1])
    assert len(data["trades"]) == len(result.trades)
    assert set(data["symbols"]) == {"AAA", "BBB"}
    assert "$data" not in page
    assert "http" not in re.sub(r"<script>.*?</script>", "", page, count=1, flags=re.S)  # works offline


def test_refused_amend_in_backtest_keeps_on_order_quiet():
    from gammatrade.core.models import OrderStatus, RejectReason, RiskConfig

    seen: list[OrderStatus] = []
    refused = []

    class QuietAmend(Strategy):
        def on_bar(self, bar):
            if not self.open_orders():
                self.cid = self.buy(bar.symbol, 1, limit=bar.close * 0.5)
            elif not refused:
                refused.append(self.amend(self.cid, quantity=500))

        def on_order(self, report):
            seen.append(report.status)

    bars = synthetic_bars(("AAA",), 5)
    result = backtest(QuietAmend(), bars, risk=RiskConfig(max_order_size=10))
    assert len(refused) == 1
    assert refused[0] is not None
    assert refused[0].status is OrderStatus.REJECTED
    assert refused[0].reject_reason is RejectReason.MAX_ORDER_SIZE
    assert OrderStatus.REJECTED not in seen
    assert result.rejections == []


def test_refused_amend_does_not_make_twap_overshoot():
    from gammatrade.core.models import OrderStatus, Side
    from gammatrade.execution import TWAP, AlgoExecutor

    class TwapWithBadAmend(Strategy):
        def on_start(self):
            self.exec = AlgoExecutor(self)
            self.tried = False

        def on_bar(self, bar):
            if not self.exec.active and not self.tried:
                self.exec.submit(TWAP(bar.symbol, Side.BUY, 4.0, slices=2, limit_offset_bps=5000.0))
            self.exec.on_bar(bar)
            if not self.tried and self.open_orders():
                self.tried = True
                rep = self.amend(self.open_orders()[0].client_order_id, quantity=-1.0)
                assert rep is not None and rep.status is OrderStatus.REJECTED

        def on_order(self, report):
            self.exec.on_order(report)

    strat = TwapWithBadAmend()
    bars = synthetic_bars(("AAA",), 5)
    backtest(strat, bars)
    total_open = sum(o.quantity for o in strat.open_orders())
    assert total_open == pytest.approx(4.0)


def test_bad_prices_duplicates_and_nan_configs_are_refused(tmp_path):
    from gammatrade.cli import _symbols
    from gammatrade.core.models import CostConfig, InstrumentSpec, RiskConfig
    from gammatrade.data import read_csv

    assert _symbols("A,A,B") == ["A", "B"]

    bars = synthetic_bars(("AAA",), 5)
    bad_neg = list(bars)
    bad_neg[2] = dataclasses.replace(bad_neg[2], close=-1.0, low=-1.0)
    with pytest.raises(ValueError, match="positive"):
        backtest("sma_crossover", bad_neg)
    dup = [bars[0], bars[1], bars[1], bars[2]]
    with pytest.raises(ValueError, match="one bar per symbol and time"):
        backtest("sma_crossover", dup)
    csv_file = tmp_path / "dup.csv"
    csv_file.write_text("timestamp_ms,symbol,close\n1000,AAA,10\n1000,AAA,11\n", encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate"):
        read_csv(csv_file)

    with pytest.raises(ValueError, match="finite"):
        RiskConfig(max_leverage=float("nan"))
    with pytest.raises(ValueError, match="finite"):
        CostConfig(cash=float("nan"))
    with pytest.raises(ValueError, match="finite"):
        CostConfig(commission_bps=float("nan"))
    with pytest.raises(ValueError, match="finite"):
        InstrumentSpec("AAA", taker_fee_bps=float("nan"))

    # High-price floating-point rounding (e.g. dividend-adjusted ~60,000) is tolerated
    from gammatrade.core.models import Bar

    hi = 60_000.0
    close_ulp = hi + 1e-10
    hi_bars = [Bar("AAA", (i + 1) * 3_600_000, hi, hi, hi, close_ulp, 100.0) for i in range(5)]
    assert backtest("sma_crossover", hi_bars)
    hi_csv = tmp_path / "hi.csv"
    hi_csv.write_text(
        f"timestamp_ms,symbol,open,high,low,close\n3600000,AAA,{hi},{hi},{hi},{close_ulp}\n",
        encoding="utf-8",
    )
    assert len(read_csv(hi_csv)) == 1
    bad_ohlc = [Bar("AAA", 3_600_000, hi, hi, hi, hi + 1.0, 100.0)]
    with pytest.raises(ValueError, match="Invalid OHLC"):
        backtest("sma_crossover", bad_ohlc)
