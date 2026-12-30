"""Tests for M/O/E adapter separation, ExternalData protobufs, C++ on_data, and Python-to-C++ parity."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from gammatrade import (
    Bar,
    CSVExternalAdapter,
    DataEvent,
    ExecutionAdapter,
    ExternalAdapter,
    MarketAdapter,
    Strategy,
    backtest,
    bench_strategy,
    check_parity,
    cli,
    load_events_csv,
    native,
)
from gammatrade.adapters import create_external_adapter, find_external_adapter
from gammatrade.data import synthetic_bars
from gammatrade.data.sources import DataSource, OpenMeteo
from gammatrade.services import bus
from gammatrade.venues.base import Venue


def test_adapter_hierarchy_and_discovery():
    assert issubclass(Venue, MarketAdapter)
    assert issubclass(Venue, ExecutionAdapter)
    assert issubclass(DataSource, ExternalAdapter)
    assert issubclass(OpenMeteo, ExternalAdapter)
    assert find_external_adapter("csv_events") is CSVExternalAdapter
    adapter = create_external_adapter("open_meteo:latitude=51.5,longitude=-0.12")
    assert adapter.latitude == pytest.approx(51.5)
    assert adapter.longitude == pytest.approx(-0.12)


def test_csv_and_jsonl_external_adapters(tmp_path: Path):
    csv_path = tmp_path / "macro.csv"
    csv_path.write_text(
        "timestamp,rate,regime\n2026-01-01T00:00:00Z,4.25,tight\n2026-01-02T00:00:00Z,4.00,easing\n",
        encoding="utf-8",
    )
    events = load_events_csv(csv_path)
    assert len(events) == 2
    assert events[0].source == "macro"
    assert events[0].values == {"rate": 4.25, "regime": "tight"}
    assert events[1].values == {"rate": 4.0, "regime": "easing"}

    adapter = create_external_adapter(f"csv_events:path={csv_path.as_posix()},source=fed")
    filtered = adapter.fetch_events(events[1].timestamp_ms, events[1].timestamp_ms + 1000)
    assert len(filtered) == 1
    assert filtered[0].source == "fed"
    assert filtered[0].values["rate"] == pytest.approx(4.0)

    jsonl_path = tmp_path / "signals.jsonl"
    jsonl_path.write_text(
        json.dumps({"timestamp_ms": 1700000000000, "source": "onchain", "values": {"netflow": -120.5}})
        + "\n",
        encoding="utf-8",
    )
    j_events = load_events_csv(jsonl_path)
    assert len(j_events) == 1
    assert j_events[0].source == "onchain"
    assert j_events[0].values["netflow"] == pytest.approx(-120.5)


def test_external_data_protobuf_roundtrip():
    event = DataEvent("open_meteo", 1700000000000, {"temperature_celsius": 29.5, "flag": True, "city": "NYC"})
    encoded = bus.external_to_pb(event)
    decoded = bus.external_from_pb(encoded)
    assert decoded.source == "open_meteo"
    assert decoded.timestamp_ms == 1700000000000
    assert decoded.values["temperature_celsius"] == pytest.approx(29.5)
    assert decoded.values["flag"] == pytest.approx(1.0)
    assert decoded.values["city"] == "NYC"
    assert bus.external("open_meteo") == "gt:external:open_meteo"


def test_cli_backtest_with_external_adapter(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    bars = synthetic_bars(["AAA"], 60)
    ev_path = tmp_path / "signal.csv"
    rows = ["timestamp_ms,score"] + [
        f"{b.timestamp_ms},{1.0 if i % 4 < 2 else -1.0}" for i, b in enumerate(bars)
    ]
    ev_path.write_text("\n".join(rows), encoding="utf-8")

    strat_path = tmp_path / "ext_strat.py"
    strat_path.write_text(
        "from gammatrade import Strategy\n"
        "class ExtStrat(Strategy):\n"
        "    def on_start(self):\n"
        "        self.score = 0.0\n"
        "    def on_data(self, event):\n"
        "        self.score = float(event.values.get('score', 0.0))\n"
        "    def on_bar(self, bar):\n"
        "        if self.score > 0 and not self.position(bar.symbol).is_open:\n"
        "            self.buy(bar.symbol, self.size(bar.symbol, 0.5))\n"
        "        elif self.score < 0:\n"
        "            self.close(bar.symbol)\n",
        encoding="utf-8",
    )
    cli.main(
        [
            "backtest",
            str(strat_path),
            "--source",
            "synthetic",
            "-s",
            "AAA",
            "--external",
            f"csv_events:path={ev_path.as_posix()}",
            "--json",
        ]
    )
    metrics = json.loads(capsys.readouterr().out)
    assert metrics["trades"] > 0


def test_python_to_cpp_parity_and_native_on_data(tmp_path: Path, capsys):
    root = Path(__file__).resolve().parents[1]
    bars = synthetic_bars(["BTC/USD"], 400, seed=7)

    trend_lib = native.build(root / "examples/cpp/trend.cpp", tmp_path / f"trend{native.ENDING}")
    parity = check_parity(
        str(root / "examples/cpp/trend_py.py"),
        f"{trend_lib}:trend",
        bars,
        repeats=2,
    )
    assert parity.matched, f"Parity diffs: {parity.trade_diffs}, max_rel={parity.max_equity_rel_diff}"
    assert len(parity.reference.trades) > 0
    assert len(parity.reference.trades) == len(parity.candidate.trades)
    assert parity.max_equity_rel_diff < 1e-9

    cli.main(
        [
            "parity",
            str(root / "examples/cpp/trend_py.py"),
            f"{trend_lib}:trend",
            "--source",
            "synthetic",
            "-s",
            "BTC/USD",
            "--repeats",
            "1",
            "--json",
        ]
    )
    parity_json = json.loads(capsys.readouterr().out)
    assert parity_json["matched"] is True

    bench = bench_strategy(f"{trend_lib}:trend", bars, runs=3)
    assert bench.is_native is True
    assert bench.bars_per_second > 0

    weather_lib = native.build(
        root / "examples/cpp/weather_strategy.cpp", tmp_path / f"weather{native.ENDING}"
    )
    events = [
        DataEvent("open_meteo", b.timestamp_ms, {"temperature_celsius": 30.0 if i % 40 < 20 else 15.0})
        for i, b in enumerate(bars)
    ]
    res_with_events = backtest(f"{weather_lib}:weather_momentum", bars, events=events)
    res_without_events = backtest(f"{weather_lib}:weather_momentum", bars, events=())
    assert len(res_with_events.trades) > 0
    assert len(res_without_events.trades) == 0


def test_parity_detects_divergence():
    bars = synthetic_bars(["AAA"], 200)

    class BuyFast(Strategy):
        def on_bar(self, bar: Bar) -> None:
            if not self.position(bar.symbol).is_open:
                self.buy(bar.symbol, 1.0)

    class DoNothing(Strategy):
        def on_bar(self, bar: Bar) -> None:
            pass

    result = check_parity(BuyFast, DoNothing, bars, repeats=1)
    assert not result.matched
    assert result.max_equity_rel_diff > 0


def test_size_by_risk_parity_multi_symbol(tmp_path: Path):
    bars = synthetic_bars(["AAA", "BBB", "CCC"], count=300, timeframe="1h", seed=19)

    py_file = tmp_path / "risk_py.py"
    py_file.write_text(
        "from gammatrade import Bar, Strategy\n"
        "from gammatrade.indicators import EMA\n"
        "class RiskStrat(Strategy):\n"
        "    def on_start(self) -> None:\n"
        "        self.fast = self.indicator(EMA, 5)\n"
        "        self.slow = self.indicator(EMA, 15)\n"
        "    def on_bar(self, bar: Bar) -> None:\n"
        "        rising = self.fast[bar.symbol].value > self.slow[bar.symbol].value\n"
        "        holding = self.position(bar.symbol).quantity > 0.0\n"
        "        if rising and not holding:\n"
        "            stop = bar.close * 0.96\n"
        "            qty = self.size_by_risk(bar.symbol, stop, risk=0.02)\n"
        "            if qty > 0:\n"
        "                self.buy(bar.symbol, qty, stop_loss=stop)\n"
        "        elif not rising and holding:\n"
        "            self.close(bar.symbol)\n",
        encoding="utf-8",
    )

    cpp_file = tmp_path / "risk_cpp.cpp"
    cpp_file.write_text(
        "#include <gammatrade/sdk.hpp>\n"
        "#include <map>\n"
        "using namespace gammatrade::sdk;\n"
        "class RiskStrat : public Strategy {\n"
        "public:\n"
        "  explicit RiskStrat(const Params &) {}\n"
        "  void update(const GtBar &bar) override {\n"
        "    auto [it, _] = emas_.try_emplace(bar.symbol, Pair{EMA(5), EMA(15)});\n"
        "    it->second.fast.update(bar.close);\n"
        "    it->second.slow.update(bar.close);\n"
        "  }\n"
        "  void on_bar(const GtBar &bar) override {\n"
        "    const auto &p = emas_.at(bar.symbol);\n"
        "    if (!p.slow.ready()) return;\n"
        "    const bool rising = *p.fast.value() > *p.slow.value();\n"
        "    const bool holding = position(bar.symbol).quantity > 0.0;\n"
        "    if (rising && !holding) {\n"
        "      const double stop = bar.close * 0.96;\n"
        "      const double qty = size_by_risk(bar.symbol, stop, 0.02);\n"
        "      if (qty > 0.0) buy(bar.symbol, qty, {stop});\n"
        "    } else if (!rising && holding) {\n"
        "      close(bar.symbol);\n"
        "    }\n"
        "  }\n"
        "private:\n"
        "  struct Pair { EMA fast; EMA slow; };\n"
        "  std::map<std::string, Pair> emas_;\n"
        "};\n"
        'GAMMATRADE_PLUGINS(strategy<RiskStrat>("risk_strat"))\n',
        encoding="utf-8",
    )

    lib_path = native.build(cpp_file, tmp_path / f"risk_cpp{native.ENDING}")
    parity = check_parity(f"{py_file}:RiskStrat", f"{lib_path}:risk_strat", bars, repeats=1)
    assert len(parity.reference.trades) > 0
    assert parity.matched, f"trade diffs: {parity.trade_diffs[:5]}"
    assert parity.max_equity_rel_diff < 1e-9
