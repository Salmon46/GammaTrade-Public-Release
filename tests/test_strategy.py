from types import SimpleNamespace

import pytest

from gammatrade import Bar, OrderStatus, Strategy, backtest, load_strategy
from gammatrade.core.models import Exits
from gammatrade.data import aggregate, synthetic_bars
from gammatrade.indicators import SMA
from gammatrade.strategy import available_strategies, find_strategy

BARS = synthetic_bars(("AAA", "BBB"), 600)


class Recorder(Strategy):
    period = 5
    label = "x"
    on = True

    def on_start(self):
        self.sma = self.indicator(SMA, self.period)
        self.calls = []

    def on_bar(self, bar):
        self.calls.append(bar)


def test_on_bar_waits_for_the_indicators():
    strategy = Recorder(period=10)
    backtest(strategy, BARS)
    first = strategy.calls[0]
    assert first.timestamp_ms == BARS[18].timestamp_ms  # the tenth bar of each symbol


def test_every_symbol_has_its_own_indicator():
    strategy = Recorder()
    backtest(strategy, BARS)
    assert strategy.sma["AAA"] is not strategy.sma["BBB"]
    assert strategy.sma["AAA"].value != strategy.sma["BBB"].value


def test_parameters():
    assert Recorder.parameters() == {"period": 5, "label": "x", "on": True}
    strategy = Recorder(period="7", on="false")  # as text, from the command line
    assert strategy.period == 7
    assert strategy.on is False
    for wrong in ({"nope": 1}, {"period": "abc"}, {"period": 2.5}, {"on": "maybe"}):
        with pytest.raises(ValueError):
            Recorder(**wrong)


def test_orders_outside_a_run_are_refused():
    with pytest.raises(RuntimeError, match="during a run"):
        Recorder().buy("AAA", 1)


def test_size_by_risk_stays_within_the_free_money():
    class Sizer(Strategy):
        def on_bar(self, bar: Bar):
            if not self.position(bar.symbol).is_open and not self.open_orders(bar.symbol):
                self.buy(bar.symbol, self.size_by_risk(bar.symbol, bar.close * 0.999, 0.5))

    result = backtest(Sizer(), BARS[:4])
    assert not [
        r for r in result.rejections if r.status is OrderStatus.REJECTED and "quantity" not in r.message
    ]


@pytest.mark.parametrize("name", available_strategies())
def test_examples_trade_without_rejections(name):
    result = backtest(name, synthetic_bars(("AAA", "BBB"), 3000))
    assert result.trades
    assert not result.rejections


def test_loading_from_a_file(tmp_path):
    file = tmp_path / "mine.py"
    file.write_text(
        "from gammatrade import Strategy\n"
        "class A(Strategy):\n    n = 1\n    def on_bar(self, bar): pass\n"
        "class B(Strategy):\n    def on_bar(self, bar): pass\n"
    )
    assert load_strategy(f"{file}:A", n=3).n == 3
    with pytest.raises(ValueError, match="2 classes for a strategy"):
        find_strategy(str(file))
    with pytest.raises(ValueError, match="no strategy 'C'"):
        find_strategy(f"{file}:C")
    with pytest.raises(ValueError, match="No strategy called"):
        find_strategy("missing")
    with pytest.raises(ValueError, match="no file"):
        find_strategy("missing.py")


def test_indicators_on_longer_bars():
    class Both(Strategy):
        def on_start(self):
            self.hourly = self.indicator(SMA, 3)
            self.daily = self.indicator(SMA, 3, timeframe="1d")
            self.seen = []

        def on_bar(self, bar):
            self.seen.append((bar.timestamp_ms, self.daily[bar.symbol].value))

    strategy = Both()
    bars = [b for b in BARS if b.symbol == "AAA"]
    backtest(strategy, bars)
    days = aggregate(bars, "1d")
    assert strategy.seen[0] == (days[2].timestamp_ms, pytest.approx(sum(d.close for d in days[:3]) / 3))
    # It stays the same until the next day is complete
    assert strategy.seen[23][1] == strategy.seen[0][1]
    assert strategy.seen[24][1] == pytest.approx(sum(d.close for d in days[1:4]) / 3)
    assert strategy.indicator_values("AAA").keys() == {"sma_3", "sma_3_1d"}


def test_a_trailing_stop_is_a_fraction():
    with pytest.raises(ValueError, match=r"write 0\.03 for 3%"):
        Exits(trailing_stop=3)


def test_a_broken_package_does_not_hide_the_others(monkeypatch, caplog):
    def load():
        raise ImportError("no module")

    broken = SimpleNamespace(name="broken", load=load)
    monkeypatch.setattr("gammatrade.plugins.entry_points", lambda group: [broken])
    assert "sma_crossover" in available_strategies()
    assert "broken can't be loaded" in caplog.text
