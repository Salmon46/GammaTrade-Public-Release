"""The promise of the project: what a backtest shows is what a session does."""

import dataclasses

import pytest

from gammatrade import CostConfig, RiskConfig, Strategy, Tick, backtest, cli
from gammatrade.core.models import Side, timeframe_ms
from gammatrade.data import synthetic_bars
from gammatrade.indicators import SMA
from gammatrade.live import LiveSession, SessionStore
from gammatrade.live.check import Fill, Setup, check_session, match

SYMBOLS = ["AAA", "BBB"]
HOUR = timeframe_ms("1h")
COSTS = CostConfig(cash=10_000, commission_bps=10, slippage_bps=3)
FILE = """
from gammatrade import Strategy
from gammatrade.indicators import SMA

class Average(Strategy):
    period = 5
    stop = 0.0

    def on_start(self):
        self.average = self.indicator(SMA, self.period)

    def on_bar(self, bar):
        above = bar.close > self.average[bar.symbol].value
        if above and not self.position(bar.symbol).is_open:
            stop = bar.close * (1 - self.stop) if self.stop else None
            self.buy(bar.symbol, self.size(bar.symbol, 0.4), stop_loss=stop)
        elif not above:
            self.close(bar.symbol)
"""


class Average(Strategy):
    period = 5

    def on_start(self):
        self.average = self.indicator(SMA, self.period)

    def on_bar(self, bar):
        above = bar.close > self.average[bar.symbol].value
        if above and not self.position(bar.symbol).is_open:
            self.buy(bar.symbol, self.size(bar.symbol, 0.5))
        elif not above:
            self.close(bar.symbol)


async def replay(session, bars, monkeypatch, skip=()):
    """Send bars through a session as single prices, with a clock of its own."""
    clock = [bars[0].timestamp_ms - HOUR]
    monkeypatch.setattr(LiveSession, "now_ms", property(lambda self: clock[0]))
    monkeypatch.setattr("gammatrade.live.state.time.time", lambda: clock[0] / 1000)
    if session.store:
        session.store.open()
    session.strategy.start(session)
    if session.store:
        session.store.save_setup(session._setup)
    for closes in sorted({b.timestamp_ms for b in bars}):
        if closes in skip:
            continue
        together = [b for b in bars if b.timestamp_ms == closes]
        for part in range(4):
            clock[0] = closes - HOUR + part * HOUR // 4
            for bar in together:
                price = (bar.open, bar.high, bar.low, bar.close)[part]
                session._on_tick(Tick(bar.symbol, price, clock[0]))
        clock[0] = closes + 2_000
        await session._close_bars(clock[0])


async def test_a_session_trades_exactly_like_a_backtest(monkeypatch):
    bars = synthetic_bars(SYMBOLS, 600)
    session = LiveSession(Average(), SYMBOLS, prices=None, timeframe="1h", costs=COSTS)
    reports = []
    record = session._record
    monkeypatch.setattr(session, "_record", lambda r: (reports.append(r), record(r)))
    await replay(session, bars, monkeypatch)
    result = backtest(Average(), bars, costs=COSTS)

    def fills(found):
        filled = sorted((r for r in found if r.last_quantity), key=lambda r: (r.symbol, r.timestamp_ms))
        return [(r.symbol, r.side) for r in filled], [
            value for r in filled for value in (r.last_quantity, r.last_price, r.commission)
        ]

    (session_sides, session_numbers), (sides, numbers) = fills(reports), fills(result.reports)
    assert len(sides) > 200
    assert session_sides == sides
    assert session_numbers == pytest.approx(numbers)
    assert session.engine.equity() == pytest.approx(result.metrics.final_equity)


@pytest.fixture
def recorded(tmp_path, monkeypatch):
    """Runs a session that keeps its records, and lets `check` load the same prices."""
    bars = synthetic_bars(SYMBOLS, 200)
    file = tmp_path / "average.py"
    file.write_text(FILE)
    monkeypatch.setattr(
        "gammatrade.live.check.load_bars",
        lambda symbols, source, timeframe, start, end: [
            b for b in bars if start.timestamp() * 1000 < b.timestamp_ms <= end.timestamp() * 1000
        ],
    )

    async def run(skip=(), **params):
        setup = Setup(str(file), params, SYMBOLS, "x", "1h", COSTS, RiskConfig())
        from gammatrade.strategy import load_strategy

        store = SessionStore("s")
        session = LiveSession(
            load_strategy(str(file), **params), SYMBOLS, prices=None, timeframe="1h", costs=COSTS, store=store,
            setup=setup.to_json(),
        )  # fmt: skip
        with monkeypatch.context() as patch:
            await replay(session, bars, patch, skip)
            store.close()
        return bars

    return run


async def test_check_finds_no_difference(recorded):
    await recorded()
    found = check_session("s")
    assert found.agreement == 1
    assert len(found.matched) > 50
    assert found.price_difference_bps == pytest.approx(0, abs=1e-6)
    assert found.session_equity == pytest.approx(found.backtest_equity)
    assert found.missed_bars == []


async def test_check_shows_what_a_pause_changed(recorded, monkeypatch, capsys, tmp_path):
    async def nothing(*args, **kwargs):
        pass

    async def same(self, partial, attempts=3):
        return partial

    monkeypatch.setattr(LiveSession, "_add_past_bars", nothing)
    monkeypatch.setattr(LiveSession, "_complete", same)
    bars = await recorded(skip={b.timestamp_ms for b in synthetic_bars(SYMBOLS, 200)[100:140]})
    found = check_session("s")
    assert found.missed_bars == sorted({b.timestamp_ms for b in bars[100:140]})
    assert found.only_backtest
    assert found.agreement < 1

    monkeypatch.setattr(cli.console, "_width", 200)
    cli.main(["check", "s", "--trades", str(tmp_path / "t.csv")])
    out = capsys.readouterr().out
    assert "missed 20 bars" in out
    assert "Only in the backtest" in out
    assert (tmp_path / "t.csv").read_text().count("\n") == 1 + sum(
        map(len, (found.matched, found.only_session, found.only_backtest))
    )


def test_fills_are_matched_with_the_closest():
    a = Fill("AAA", Side.BUY, 2 * HOUR, 1, 100)
    near, exact = dataclasses.replace(a, bar_ms=HOUR), dataclasses.replace(a, price=101)
    other_side = dataclasses.replace(a, side=Side.SELL)
    late = dataclasses.replace(a, bar_ms=9 * HOUR)
    assert match([a, late], [near, exact, other_side], HOUR) == ([(a, exact)], [late], [near, other_side])


def test_check_explains_what_is_missing():
    with pytest.raises(ValueError, match="no session"):
        check_session("nobody")
    store = SessionStore("old")
    store.open()
    store.close()
    with pytest.raises(ValueError, match="earlier version"):
        check_session("old")


def test_check_finds_the_data_files_of_a_session_from_another_folder(tmp_path, monkeypatch):
    from gammatrade.adapters.external import create_external_adapter

    (tmp_path / "macro.csv").write_text("date,score\n2026-01-01,1\n")
    monkeypatch.chdir(tmp_path)
    given = ["csv_events:path=macro.csv", {"use": "csv_events", "path": "macro.csv"}]
    setup = Setup(
        "x", {}, ["A"], "x", "1h", COSTS, RiskConfig(), external=[cli._from_anywhere(g) for g in given]
    )
    monkeypatch.chdir("/")
    for spec in Setup.from_json(setup.to_json()).external:
        assert len(create_external_adapter(spec).fetch_events(0, 2**60)) == 1


def test_a_web_service_is_not_asked_for_everything_it_has():
    from gammatrade import ExternalAdapter
    from gammatrade.config import RunConfig

    asked = []

    class Service(ExternalAdapter):
        name = "service"

        async def fetch(self):
            return None

        def fetch_events(self, start_ms, end_ms):
            asked.append((start_ms, end_ms))
            return []

    bars = synthetic_bars(SYMBOLS, 50)
    cli._load_events(RunConfig(external=[Service]), None, bars)
    assert asked == [(bars[0].timestamp_ms - 365 * 86_400_000, bars[-1].timestamp_ms)]
