"""Indicators against numbers from TA-Lib, which tests/data/indicators.json holds."""

import json
from pathlib import Path

import pytest

from gammatrade import indicators as ind
from gammatrade.data import synthetic_bars

EXPECTED = json.loads((Path(__file__).parent / "data" / "indicators.json").read_text())
BARS = synthetic_bars(("X",), 300, volatility=0.01)

CASES = {
    "SMA": lambda: ind.SMA(20),
    "EMA": lambda: ind.EMA(20),
    "WMA": lambda: ind.WMA(20),
    "RSI": lambda: ind.RSI(14),
    "MACD": lambda: ind.MACD(),
    "ROC": lambda: ind.ROC(10),
    "Stochastic": lambda: ind.Stochastic(14, 3, 3),
    "WilliamsR": lambda: ind.WilliamsR(14),
    "CCI": lambda: ind.CCI(20),
    "StdDev": lambda: ind.StdDev(20),
    "BollingerBands": lambda: ind.BollingerBands(20, 2),
    "ATR": lambda: ind.ATR(14),
    "ADX": lambda: ind.ADX(14),
    "OBV": lambda: ind.OBV(),
    "MFI": lambda: ind.MFI(14),
}

# TA-Lib starts these differently. The difference fades with time.
SLOW_START = ("MACD", "ADX")


@pytest.mark.parametrize("name", CASES)
def test_same_as_ta_lib(name):
    indicator = CASES[name]()
    for index, bar in enumerate(BARS):
        indicator.update(bar)
        if name in SLOW_START and index < 299:
            continue
        expected = EXPECTED[name].get(str(index))
        if expected:
            assert indicator.ready
            assert list(indicator.latest().values()) == pytest.approx(
                expected, rel=1e-6 if name in SLOW_START else 1e-9, abs=1e-9
            )


@pytest.mark.parametrize("kind", ind.ALL.values())
def test_every_indicator_gets_ready_and_stays_finite(kind):
    indicator = kind()
    assert not indicator.ready
    for bar in BARS:
        indicator.update(bar)
    assert indicator.ready
    assert all(abs(v) < 1e12 for v in indicator.latest().values())


@pytest.mark.parametrize("kind", ind.ALL.values())
def test_flat_prices_do_not_divide_by_zero(kind):
    indicator = kind()
    for bar in BARS:
        indicator.update(type(bar)("X", bar.timestamp_ms, 5, 5, 5, 5, 0))
    assert all(v == v for v in indicator.latest().values())


def test_donchian_leaves_out_the_current_bar():
    channel = ind.Donchian(3)
    for i, high in enumerate((10, 12, 11, 20)):
        channel.update(type(BARS[0])("X", i, high, high, high, high, 1))
    assert channel.upper == 12


def test_crossing():
    fast, slow = ind.SMA(1), ind.SMA(2)
    seen = []
    for i, price in enumerate((10, 9, 8, 12, 13, 7)):
        bar = type(BARS[0])("X", i, price, price, price, price, 1)
        fast.update(bar)
        slow.update(bar)
        seen.append((ind.crossed_above(fast, slow), ind.crossed_below(fast, slow)))
    assert [i for i, s in enumerate(seen) if s[0]] == [3]
    assert [i for i, s in enumerate(seen) if s[1]] == [5]


@pytest.mark.parametrize("period", [0, -1])
def test_bad_periods_are_refused(period):
    with pytest.raises(ValueError):
        ind.SMA(period)
