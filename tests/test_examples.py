from pathlib import Path

import pytest

from gammatrade import DataEvent, RiskConfig, backtest, load_strategy
from gammatrade.data import synthetic_bars

EXAMPLES = Path(__file__).parents[1] / "examples"
BARS = synthetic_bars(("AAA", "BBB"), 3000)


@pytest.mark.parametrize("name", ["momentum_rotation", "grid", "pairs"])
def test_example(name):
    # The grid puts nearly all the money on one symbol
    bars = [b for b in BARS if b.symbol == "AAA"] if name == "grid" else BARS
    result = backtest(
        load_strategy(str(EXAMPLES / f"{name}.py")), bars, risk=RiskConfig(allow_short=name == "pairs")
    )
    assert result.trades
    assert not result.rejections


def test_weather():
    day = 24 * 3_600_000
    first = BARS[0].timestamp_ms
    events = [
        DataEvent("open-meteo", first + d * day, {"temperature_celsius": t})
        for d, t in ((1, -5.0), (3, 12.0))
    ]
    result = backtest(load_strategy(str(EXAMPLES / "weather.py")), BARS[:400], events=events)
    assert len(result.trades) == 2
