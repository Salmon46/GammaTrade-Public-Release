"""Parts written in Python and C++ have to be interchangeable."""

import shutil
import sys
import time
from pathlib import Path

import pytest

from gammatrade import (
    Bar,
    CostConfig,
    OrderStatus,
    RiskConfig,
    Side,
    Strategy,
    backtest,
    load_strategy,
    optimize,
)
from gammatrade.core.engine import Engine
from gammatrade.core.models import Order, OrderType, Tick
from gammatrade.core.parts import ExecutionModel, RiskRule, VolumeImpact
from gammatrade.data import synthetic_bars
from gammatrade.indicators import EMA
from gammatrade.native import ENDING, build, describe
from gammatrade.plugins import Part

EXAMPLE = Path(__file__).parent.parent / "examples" / "cpp" / "trend.cpp"
BARS = synthetic_bars(["AAA", "BBB"], 1500)


class Trend(Strategy):
    """The same as examples/cpp/trend.cpp."""

    fast = 12
    slow = 48
    allocation = 0.45

    def on_start(self):
        self.fast_average = self.indicator(EMA, self.fast)
        self.slow_average = self.indicator(EMA, self.slow)

    def on_bar(self, bar):
        rising = self.fast_average[bar.symbol].value > self.slow_average[bar.symbol].value
        if rising and not self.position(bar.symbol).is_open:
            self.buy(bar.symbol, self.size(bar.symbol, self.allocation), stop_loss=bar.close * 0.9)
        elif not rising:
            self.close(bar.symbol)


class DailyEntries(RiskRule):
    most = 3

    def __init__(self, **params):
        super().__init__(**params)
        self.day, self.entries = -1, 0

    def check(self, order, price, account):
        if order.created_ms // 86_400_000 != self.day:
            self.day, self.entries = order.created_ms // 86_400_000, 0
        if self.entries >= self.most:
            return f"already {self.most} entries today"
        self.entries += 1


class Broker(ExecutionModel):
    fee_bps, minimum, spread_bps = 10.0, 1.0, 4.0

    def commission(self, trade):
        return max(self.minimum, trade.quantity * trade.price * (self.fee_bps / 10_000))

    def fill_price(self, trade):
        return trade.price * (1 + trade.side.sign * (self.spread_bps / 20_000))


@pytest.fixture(scope="session")
def library(tmp_path_factory):
    if not (shutil.which("cmake") or shutil.which("cmake", path=str(Path(sys.executable).parent))):
        pytest.skip("needs CMake and a compiler")
    return build(EXAMPLE, tmp_path_factory.mktemp("plugin") / f"trend{ENDING}")


def trades(result):
    return [(t.symbol, t.entry_time, t.exit_time, t.pnl, t.commission) for t in result.trades]


def test_what_a_library_contains(library):
    assert describe(library) == [
        ("strategy", "trend", {"fast": 12, "slow": 48, "allocation": 0.45}),
        ("risk rule", "daily_entries", {"most": 3}),
        ("execution model", "broker", {"fee_bps": 10, "minimum": 1, "spread_bps": 4}),
    ]


@pytest.mark.parametrize("parts", ["none", "rule", "model", "both"])
def test_cpp_and_python_make_the_same_trades(library, parts):
    rule, model = parts in ("rule", "both"), parts in ("model", "both")
    in_python = backtest(
        Trend(),
        BARS,
        costs=CostConfig(model=Broker(fee_bps=20) if model else None),
        risk=RiskConfig(rules=(DailyEntries(most=1),) if rule else ()),
    )
    in_cpp = backtest(
        load_strategy(str(library)),
        BARS,
        costs=CostConfig(model=f"{library}:broker:fee_bps=20" if model else None),
        risk=RiskConfig(rules=(f"{library}:daily_entries:most=1",) if rule else ()),
    )
    assert len(in_python.trades) > 20
    assert trades(in_cpp) == trades(in_python)
    assert in_cpp.equity == in_python.equity
    assert in_cpp.exposed == in_python.exposed
    assert in_cpp.metrics == in_python.metrics
    assert len(in_cpp.rejections) == len(in_python.rejections)


def test_a_cpp_strategy_step_by_step_is_the_same_as_in_one_go(library):
    """Sessions call it bar by bar through Python, and backtests don't."""
    from gammatrade import DataEvent

    whole = backtest(load_strategy(str(library)), BARS)
    steps = backtest(load_strategy(str(library)), BARS, events=[DataEvent("x", 1, {})])
    assert trades(steps) == trades(whole)
    assert steps.equity == whole.equity


def test_warm_up_bars_only_fill_the_indicators_of_a_cpp_strategy(library):
    warm = backtest(load_strategy(str(library)), BARS[400:], warm_up=BARS[:400])
    assert trades(warm) == trades(backtest(Trend(), BARS[400:], warm_up=BARS[:400]))


def test_parameters_of_a_cpp_strategy(library):
    assert load_strategy(f"{library}:trend", fast="5").fast == 5
    with pytest.raises(ValueError, match="no parameter 'speed'"):
        load_strategy(str(library), speed=1)
    with pytest.raises(ValueError, match="fast has to be smaller"):
        backtest(load_strategy(str(library), fast=50), BARS)
    found = optimize(str(library), BARS, {"fast": [5, 10, 60], "slow": [30, 50]}, workers=1)
    assert found[0].params["fast"] < found[0].params["slow"]


def test_errors_while_building(tmp_path):
    file = tmp_path / "bad.cpp"
    file.write_text("#include <gammatrade/sdk.hpp>\nint x = ;\n")
    with pytest.raises(ValueError, match=r"bad.cpp doesn't compile(.|\n)*error"):
        build(file)
    with pytest.raises(ValueError, match=r"is not a GammaTrade plugin|cannot load"):
        describe(sys.executable)


def test_a_rule_never_blocks_closing():
    class Nothing(RiskRule):
        def check(self, order, price, account):
            return "no" if account.position else None

    engine = Engine(risk=RiskConfig(rules=(Nothing,)))
    engine.on_tick(Tick("A", 100.0, 1))
    assert engine.submit(Order("1", "A", Side.BUY, 5, created_ms=1)).status is OrderStatus.FILLED
    refused = engine.submit(Order("2", "A", Side.BUY, 5, created_ms=1))
    assert (refused.status, refused.message) == (OrderStatus.REJECTED, "no")
    assert engine.submit(Order("3", "A", Side.SELL, 5, created_ms=1)).status is OrderStatus.FILLED


def test_an_error_in_a_part_ends_the_run():
    class Broken(RiskRule):
        def check(self, order, price, account):
            raise RuntimeError("oops")

    class Free(ExecutionModel):
        def commission(self, trade):
            return float("nan")

    with pytest.raises(RuntimeError, match="oops"):
        backtest(Trend(), BARS, risk=RiskConfig(rules=(Broken(),)))
    with pytest.raises(ValueError, match=r"Free\.commission returned nan"):
        backtest(Trend(), BARS, costs=CostConfig(model=Free()))


def test_a_model_can_fill_orders_in_parts():
    bars = [Bar("A", i, 10, 10, 10, 10, 100) for i in range(1, 8)]

    class Once(Strategy):
        def on_bar(self, bar):
            if bar.timestamp_ms == 1:
                self.buy("A", 35)

    result = backtest(Once(), bars, costs=CostConfig(model=VolumeImpact(max_volume_share=0.1, spread_bps=0)))
    fills = [r.last_quantity for r in result.reports if r.last_quantity]
    assert fills == [10, 10, 10, 5]


def test_fees_never_take_more_than_there_is():
    class Flat(ExecutionModel):
        def commission(self, trade):
            return 50.0

    engine = Engine(CostConfig(cash=1000, slippage_bps=0, model=Flat()))
    engine.on_tick(Tick("A", 10.0, 1))
    report = engine.submit(Order("1", "A", Side.BUY, 100, created_ms=1))
    assert report.filled_quantity == pytest.approx(95)
    assert engine.portfolio().cash == pytest.approx(0)


def test_makers_and_takers_pay_different_fees():
    engine = Engine(CostConfig(slippage_bps=0, model="maker_taker:maker_bps=0,taker_bps=100"))
    engine.on_tick(Tick("A", 100.0, 1))
    assert engine.submit(Order("1", "A", Side.BUY, 1, created_ms=1)).commission == pytest.approx(1)
    engine.submit(Order("2", "A", Side.BUY, 1, type=OrderType.LIMIT, limit_price=90, created_ms=1))
    assert engine.on_tick(Tick("A", 90.0, 2))[0].commission == 0


def test_how_parts_are_written():
    assert Part.read("a.py:Rule:x=1,y=b") == Part("a.py:Rule", {"x": "1", "y": "b"})
    assert Part.read("C:/a.py:Rule") == Part("C:/a.py:Rule")
    assert Part.read({"use": "cooldown", "minutes": 5}) == Part("cooldown", {"minutes": 5})
    with pytest.raises(ValueError, match="No risk rule called 'x'"):
        Engine(risk=RiskConfig(rules=("x",)))


def test_each_run_gets_a_fresh_rule():
    risk = RiskConfig(rules=(DailyEntries(most=1),))
    assert backtest(Trend(), BARS, risk=risk).equity == backtest(Trend(), BARS, risk=risk).equity


def test_parts_in_the_settings_file(tmp_path, monkeypatch, capsys):
    from gammatrade.cli import main

    monkeypatch.chdir(tmp_path)
    (tmp_path / "mine.py").write_text(
        "from gammatrade import RiskRule, Strategy\n"
        "class Never(RiskRule):\n    text = 'not today'\n    def check(self, order, price, account): return self.text\n"
        "class Buy(Strategy):\n    def on_bar(self, bar): self.buy(bar.symbol, 1)\n"
    )
    (tmp_path / "gammatrade.toml").write_text(
        'strategy = "mine.py"\nsource = "synthetic"\n[costs.model]\nuse = "maker_taker"\ntaker_bps = 0\n'
        '[[risk.rules]]\nuse = "mine.py:Never"\ntext = "closed"\n'
    )
    main(["backtest"])
    assert "closed" in capsys.readouterr().out
    main(["backtest", "--rule", "cooldown:minutes=5"])
    assert "less than 5 minutes ago" not in capsys.readouterr().out
    main(["parts"])
    assert "cooldown" in capsys.readouterr().out


def test_a_new_cpp_strategy_works(library, tmp_path, monkeypatch, capsys):
    from gammatrade.cli import main
    from gammatrade.data import synthetic_bars
    from gammatrade.native import ENDING
    from gammatrade.parity import check_parity

    monkeypatch.chdir(tmp_path)
    main(["new", "fresh", "--cpp", "--source", "synthetic"])
    main(["build", "fresh.cpp"])
    main(["backtest"])
    assert "fresh on BTC/USD, ETH/USD" in capsys.readouterr().out
    main(["new", "fresh", "--source", "synthetic"])
    parity = check_parity("fresh.py", f"fresh{ENDING}:fresh", synthetic_bars(("BTC/USD", "ETH/USD"), 600))
    assert parity.matched
    assert len(parity.reference.trades) > 0


def test_a_venue_from_a_file(tmp_path):
    from gammatrade.venues import create_venue

    file = tmp_path / "venue.py"
    file.write_text(
        "from gammatrade.venues import Venue\n"
        "class Mine(Venue):\n    name = 'mine'\n    def __init__(self, sandbox): self.sandbox = sandbox\n"
    )
    assert create_venue(f"{file}:Mine").sandbox is True
    assert create_venue(str(file), sandbox=False).sandbox is False


@pytest.mark.parametrize("most", [3, 0])
async def test_a_compiled_strategy_and_rule_trade_in_a_session(library, monkeypatch, most):
    from test_live import SYMBOL, FakeVenue, Running, until

    from gammatrade.plugins import Part

    monkeypatch.setattr("gammatrade.live.session.BAR_GRACE_MS", 0)
    venue = FakeVenue()
    minute = int(time.time()) // 60 * 60_000
    venue.history = [
        Bar(SYMBOL, minute - 60_000 * i, 100 - i, 101 - i, 99 - i, 100 - i, 5) for i in range(1, 15)
    ][::-1]
    risk = RiskConfig(rules=(Part(f"{library}:daily_entries", {"most": most}),))
    strategy = load_strategy(str(library), fast=2, slow=4)
    async with Running(venue, strategy=strategy, timeframe="1m", warm_up=12, risk=risk) as run:
        run.session._partial_until = 0
        run.session._building.clear()
        reports = []
        on_order = strategy.on_order
        strategy.on_order = lambda report: (reports.append(report), on_order(report))
        venue.trade(101, at=minute - 30_000)
        if most:
            await until(lambda: run.held > 0)
            assert run.held * 101 == pytest.approx(0.45 * 10_000, rel=0.02)
            venue.trade(89)  # below the stop loss that the C++ code set
            await until(lambda: run.held == 0)
        else:
            await until(lambda: reports)
            assert "already 0 entries today" in reports[0].message
            assert not venue.submitted


COUNTER = """#include <gammatrade/sdk.hpp>
using namespace gammatrade::sdk;
class Buyer : public Strategy {
public:
  explicit Buyer(const Params &) {}
  static Params defaults() { return {}; }
  void on_bar(const GtBar &bar) override {
    if (position(bar.symbol).quantity == 0) buy(bar.symbol, QUANTITY); else close(bar.symbol);
  }
};
GAMMATRADE_PLUGINS(strategy<Buyer>("buyer"))
"""


def compiled(source: Path) -> str:
    if not shutil.which("cmake"):
        pytest.skip("needs CMake and a compiler")
    return f"{build(source)}:buyer"


@pytest.mark.skipif(sys.platform == "win32", reason="Windows doesn't replace a library in use")
def test_a_plugin_that_was_built_again_is_loaded_again(tmp_path):
    source = tmp_path / "buyer.cpp"
    for quantity in (1, 2):
        source.write_text(COUNTER.replace("QUANTITY", str(quantity)))
        assert backtest(compiled(source), BARS[:200]).trades[0].quantity == quantity


def test_many_trades_reach_the_checks(tmp_path):
    from gammatrade.verify import Lab, Run

    source = tmp_path / "buyer.cpp"
    source.write_text(COUNTER.replace("QUANTITY", "1"))
    lab = Lab(compiled(source), synthetic_bars([f"S{i}" for i in range(8)], 200))
    (first, *_) = lab.run([Run()] * 4)
    assert first.trades == lab.base.trades > 200
    assert first.trade_pnls == pytest.approx(lab.base.trade_pnls)


def test_a_changed_order_is_one_entry(tmp_path):
    if not shutil.which("cmake"):
        pytest.skip("needs CMake and a compiler")
    library = build(EXAMPLE, tmp_path / f"trend{ENDING}")
    engine = Engine(CostConfig(cash=10_000), RiskConfig(rules=(f"{library}:daily_entries:most=2",)))
    engine.on_bars([Bar("X", 1000, 100, 100, 100, 100, 1)])
    for name in ("a", "b", "c"):
        report = engine.submit(
            Order(name, "X", Side.BUY, 1, OrderType.LIMIT, limit_price=50, created_ms=1000)
        )
        assert (report.status is OrderStatus.SUBMITTED) == (name != "c")
        if name != "c":
            assert engine.amend(name, limit_price=51)


def test_cpp_daily_entries_ignores_orders_refused_by_later_rule(tmp_path):
    from gammatrade.core.parts import PositionShare

    if not shutil.which("cmake"):
        pytest.skip("needs CMake and a compiler")
    library = build(EXAMPLE, tmp_path / f"trend{ENDING}")
    engine = Engine(
        CostConfig(cash=10_000),
        RiskConfig(rules=(f"{library}:daily_entries:most=1", PositionShare(most=0.25))),
    )
    engine.on_bars([Bar("X", 1000, 100, 100, 100, 100, 1)])
    # PositionShare rejects (50% > 25%), so daily_entries must not increment
    bad = engine.submit(Order("big", "X", Side.BUY, 50, created_ms=1000))
    assert bad.status is OrderStatus.REJECTED
    assert "equity" in bad.message
    good = engine.submit(Order("ok", "X", Side.BUY, 10, created_ms=2000))
    assert good.status is OrderStatus.SUBMITTED
    second = engine.submit(Order("too-many", "X", Side.BUY, 5, created_ms=3000))
    assert second.status is OrderStatus.REJECTED
    assert "entries today" in second.message


def test_cpp_close_does_not_duplicate_orders_under_volume_cap(tmp_path):
    from gammatrade.parity import check_parity

    if not shutil.which("cmake"):
        pytest.skip("needs CMake and a compiler")
    source = tmp_path / "buyer.cpp"
    source.write_text(COUNTER.replace("QUANTITY", "10"))
    cpp_spec = f"{build(source)}:buyer"

    class PyBuyer(Strategy):
        def on_bar(self, bar):
            if self.position(bar.symbol).quantity == 0:
                self.buy(bar.symbol, 10)
            else:
                self.close(bar.symbol)

    bars = [Bar("X", (i + 1) * 3_600_000, 100.0, 101.0, 99.0, 100.0, 20.0) for i in range(40)]
    costs = CostConfig(cash=100_000, slippage_bps=0, commission_bps=0, max_volume_share=0.1)
    parity = check_parity(PyBuyer, cpp_spec, bars, costs=costs)
    assert parity.matched
    assert parity.candidate.portfolio.orders == parity.reference.portfolio.orders


def test_cpp_sma_matches_python_fsum_on_quiet_cent_prices(tmp_path):
    from gammatrade.indicators import SMA, crossed_above
    from gammatrade.parity import check_parity

    if not shutil.which("cmake"):
        pytest.skip("needs CMake and a compiler")

    cpp_src = tmp_path / "quiet_sma.cpp"
    cpp_src.write_text(
        """
#include <gammatrade/sdk.hpp>
#include <map>
using namespace gammatrade::sdk;
class QuietSma : public Strategy {
public:
  static Params defaults() { return {{"fast", 10}, {"slow", 30}}; }
  explicit QuietSma(const Params &p) : f_(p.whole("fast")), s_(p.whole("slow")) {}
  void update(const GtBar &b) override {
    auto &st = st_.try_emplace(b.symbol, St{SMA(f_), SMA(s_)}).first->second;
    st.fast.update(b.close);
    st.slow.update(b.close);
  }
  void on_bar(const GtBar &b) override {
    const auto &st = st_.at(b.symbol);
    if (!st.fast.ready() || !st.slow.ready()) return;
    const bool open = position(b.symbol).quantity != 0.0;
    if (!open && crossed_above(st.fast, st.slow)) buy(b.symbol, 1.0);
    else if (open && *st.fast.value() < *st.slow.value()) close(b.symbol);
  }
private:
  struct St { SMA fast; SMA slow; };
  int f_, s_;
  std::map<std::string, St> st_;
};
GAMMATRADE_PLUGINS(strategy<QuietSma>("quiet_sma"))
""",
        encoding="utf-8",
    )

    class PyQuietSma(Strategy):
        fast = 10
        slow = 30

        def on_start(self):
            self.fa = self.indicator(SMA, self.fast)
            self.sa = self.indicator(SMA, self.slow)

        def on_bar(self, bar):
            f, s = self.fa[bar.symbol], self.sa[bar.symbol]
            pos = self.position(bar.symbol)
            if not pos.is_open and crossed_above(f, s):
                self.buy(bar.symbol, 1.0)
            elif pos.is_open and f.value < s.value:
                self.close(bar.symbol)

    # Quiet cent-rounded prices where naive float sums drift from math.fsum
    prices = [round(100.0 + ((i % 7) - 3) * 0.01, 2) for i in range(400)]
    bars = [Bar("X", (i + 1) * 3_600_000, p, p, p, p, 100.0) for i, p in enumerate(prices)]
    parity = check_parity(PyQuietSma, f"{build(cpp_src)}:quiet_sma", bars)
    assert parity.matched
