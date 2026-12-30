"""AlphaVerify has to fail worthless strategies and let real effects through, so that is tested here."""

from __future__ import annotations

import json
import math
import random

import numpy as np
import pytest

from gammatrade import Strategy
from gammatrade.cli import main
from gammatrade.core.models import Bar, CostConfig
from gammatrade.data import synthetic_bars
from gammatrade.verify import CHECKS, Check, Finding, Lab, Status, verify
from gammatrade.verify.checks import (
    Costs,
    Delay,
    Lookahead,
    Noise,
    Overfitting,
    Permutation,
    SelectionBias,
    WalkForward,
    expected_best,
)
from gammatrade.verify.lab import add_noise, drawdown, shuffle_bars

DAY = 86_400_000


class Follow(Strategy):
    """Holds after a rise over some bars, and nothing after a fall."""

    lookback = 5

    def on_start(self):
        self.closes = []

    def on_bar(self, bar):
        self.closes.append(bar.close)
        if len(self.closes) <= self.lookback:
            return
        if bar.close > self.closes[-1 - self.lookback]:
            if not self.position(bar.symbol).is_open:
                self.buy(bar.symbol, self.size(bar.symbol, 0.9))
        else:
            self.close(bar.symbol)


class Oracle(Follow):
    """Knows the next prices, as a strategy with a mistake in its data would."""

    def on_bar(self, bar):
        i = len(self.closes)
        self.closes.append(bar.close)
        if i + 1 < len(ALL) and ALL[i + 1].close > ALL[i + 1].open:
            if not self.position(bar.symbol).is_open:
                self.buy(bar.symbol, self.size(bar.symbol, 0.9))
        else:
            self.close(bar.symbol)


class Dice(Strategy):
    """Different in every run."""

    def on_bar(self, bar):
        if random.random() < 0.5:
            self.buy(bar.symbol, 1)
        else:
            self.close(bar.symbol)


def prices(seed: int, trend: float, count: int = 800) -> list[Bar]:
    """With ``trend``, a slow hidden phase explains a part of each move. Without, nothing does."""
    rng, price, phase, bars = random.Random(seed), 100.0, 0.0, []
    for i in range(1, count + 1):
        phase = 0.97 * phase + rng.gauss(0, 0.24)
        close = price * math.exp(0.01 * (trend * phase + rng.gauss(0, 1)))
        high, low = max(price, close) * 1.002, min(price, close) * 0.998
        bars.append(Bar("X", i * DAY, price, high, low, close, 1000))
        price = close
    return bars


ALL = prices(3, 0.0)
CHEAP = CostConfig(commission_bps=2, slippage_bps=1)


def lab(trend: float, seed: int = 1, strategy=Follow, **other) -> Lab:
    return Lab(strategy, prices(seed, trend), costs=CHEAP, workers=1, **other)


def test_shuffling_keeps_the_moves_and_their_total():
    bars = synthetic_bars(["A", "B"], 300)
    changed = shuffle_bars(bars, 5)
    for symbol in ("A", "B"):
        old = [b for b in bars if b.symbol == symbol]
        new = [b for b in changed if b.symbol == symbol]
        assert [b.timestamp_ms for b in old] == [b.timestamp_ms for b in new]
        assert new[-1].close == pytest.approx(old[-1].close)
        moves = [sorted(math.log(b.close / b.open) for b in series[1:]) for series in (old, new)]
        assert moves[0] == pytest.approx(moves[1])
        assert [b.close for b in old] != [b.close for b in new]
        assert all(b.low <= min(b.open, b.close) and b.high >= max(b.open, b.close) for b in new)
    assert changed == shuffle_bars(bars, 5)


def test_shuffling_keeps_symbols_together():
    one = prices(1, 0.0, 200)
    both = [Bar(s, b.timestamp_ms, b.open, b.high, b.low, b.close, 1) for b in one for s in ("A", "B")]
    changed = shuffle_bars(both, 2)
    a, b = ([x.close for x in changed if x.symbol == s] for s in ("A", "B"))
    assert a == pytest.approx(b)


def test_noise_leaves_possible_bars():
    for bar in add_noise(synthetic_bars(["A"], 200), 1, 0.5):
        assert 0 < bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high


def test_drawdown_and_expected_best():
    assert drawdown(np.array([1.1, 0.55, 0.9])) == pytest.approx(0.5)
    assert drawdown(np.array([0.8, 0.9])) == pytest.approx(0.2)
    assert expected_best(1) == 0
    draws = np.random.default_rng(0).normal(size=(20_000, 50)).max(axis=1).mean()
    assert expected_best(50) == pytest.approx(draws, rel=0.03)


def test_a_real_effect_passes():
    found = [Permutation(runs=39).run(lab(0.5, seed)).status for seed in range(10)]
    assert found.count(Status.PASS) >= 9


@pytest.mark.parametrize("first", [0, 10])
def test_noise_does_not_pass(first):
    found = [Permutation(runs=39).run(lab(0.0, seed)).status for seed in range(first, first + 10)]
    assert found.count(Status.PASS) <= 2  # 5% of them do by luck


@pytest.mark.parametrize("seed", range(8))
def test_searching_does_not_make_noise_pass(seed):
    grid = {"lookback": [2, 3, 5, 8, 13, 21]}
    report = verify(lab(0.0, seed, grid=grid), [Permutation(runs=39), SelectionBias()])
    assert report.status is not Status.PASS


def test_knowing_the_future_is_found():
    finding = Lookahead().run(Lab(Follow, ALL, workers=1))
    assert finding.status is Status.PASS

    class Whole(Follow):
        """Compares with the average of all prices, also those to come."""

        def on_start(self):
            super().on_start()
            self.average = sum(b.close for b in SEEN) / len(SEEN)

        def on_bar(self, bar):
            if bar.close < self.average:
                self.buy(bar.symbol, 1)
            else:
                self.close(bar.symbol)

    # Gets the prices of its own run, like a strategy that prepares its signals ahead
    SEEN: list[Bar] = []

    class Peeking(Lab):
        def run(self, runs):
            found = []
            for run in runs:
                SEEN[:] = [b for b in self.bars if not run.end_ms or b.timestamp_ms <= run.end_ms]
                found += super().run([run])
            return found

    SEEN[:] = ALL
    peeking = Peeking(Whole, ALL, workers=1)
    assert peeking.base.trades  # while SEEN has all prices
    finding = Lookahead().run(peeking)
    assert finding.status is Status.FAIL
    assert "future" in finding.summary


def test_a_strategy_that_changes_by_itself_is_found():
    finding = Lookahead().run(Lab(Dice, ALL, workers=1))
    assert finding.status is Status.FAIL
    assert "Non-deterministic" in finding.summary


def test_a_perfect_strategy_breaks_when_it_is_late():
    base = Lab(Oracle, ALL, costs=CHEAP, workers=1)
    assert base.base.growth > 5
    assert Delay().run(base).status is Status.FAIL


def test_costs_find_the_limit():
    cheap, dear = lab(0.5), Lab(Follow, prices(1, 0.5), costs=CostConfig(commission_bps=150), workers=1)
    assert Costs().run(cheap).status is Status.PASS
    assert Costs().run(dear).status is Status.FAIL
    assert Costs().run(cheap).chart["values"] == sorted(Costs().run(cheap).chart["values"], reverse=True)


def test_tests_that_need_a_grid_say_so():
    for check in (Overfitting(), WalkForward()):
        assert check.run(lab(0.5)).status is Status.SKIP
        assert check.run(lab(0.5, grid={"lookback": [3, 5, 8, 13]})).status is not Status.SKIP


def test_all_tests_run_and_a_report_is_written(tmp_path):
    seen = []
    report = verify(lab(0.5, grid={"lookback": [3, 5, 8, 13]}), on_step=lambda name, step: seen.append(name))
    assert [s.name for s in report.steps] == list(CHECKS)
    assert len(seen) == 2 * len(CHECKS)
    page = report.save(tmp_path / "out" / "report.html").read_text(encoding="utf-8")
    text = page.split('type="application/json">')[1].split("</script>")[0]
    assert len(json.loads(text)["steps"]) == len(CHECKS)
    assert report["sample"].numbers["trades"] > 0


def test_a_strategy_that_never_trades_fails():
    class Idle(Strategy):
        pass

    report = verify(Lab(Idle, ALL, grid={}, workers=1))
    assert report.status is Status.FAIL


def test_your_own_test():
    class Mine(Check):
        name = "mine"
        question = "Is it a good day?"
        required = True
        limit = 10

        def run(self, lab):
            return Finding(Status.PASS if self.limit > 5 else Status.FAIL, "Yes.")

    assert verify(lab(0.5), [Mine]).status is Status.PASS
    report = verify(lab(0.5), [Mine(limit=1)])
    assert report.status is Status.FAIL
    assert "mine" in report.verdict


def test_workers_give_the_same_results():
    bars = synthetic_bars(["A"], 300)
    found = []
    for workers in (1, 2):
        with Lab("sma_crossover", bars, workers=workers) as one:
            found.append(Noise(runs=6).run(one).numbers)
    assert found[0] == found[1]


def test_the_command_and_the_real_money_gate(tmp_path, monkeypatch, capsys):
    from gammatrade.verify.record import remember

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GAMMATRADE_HOME", str(tmp_path / "home"))
    bars = synthetic_bars(["AAA"], count=400, timeframe="1h", seed=3)
    csv_path = tmp_path / "AAA.csv"
    lines = ["timestamp,symbol,open,high,low,close,volume"] + [
        f"{b.timestamp_ms},{b.symbol},{b.open},{b.high},{b.low},{b.close},{b.volume}" for b in bars
    ]
    csv_path.write_text("\n".join(lines), encoding="utf-8")

    (tmp_path / "gammatrade.toml").write_text(
        'strategy = "sma_crossover"\nsource = "synthetic"\nsymbols = ["AAA"]\nrequire_verified = true\n'
        "[costs]\ncash = 1000\n"
    )
    live = ["live", "--venue", "kraken", "--source", "synthetic", "--real-money", "--yes"]
    with pytest.raises(SystemExit):
        main(live)
    assert "AlphaVerify" in " ".join("".join(capsys.readouterr()).split())

    # Synthetic verify must never create a record that satisfies require_verified
    with pytest.raises(SystemExit) as failed:
        main(["verify", "--json"])
    assert failed.value.code == 1
    assert json.loads(capsys.readouterr().out)["status"] == "fail"
    with pytest.raises(SystemExit):
        main(live)
    assert "not found" in " ".join("".join(capsys.readouterr()).split())

    # Even a passing record explicitly tagged with source="synthetic" is rejected by require_verified
    dummy_report = verify(Lab("sma_crossover", bars, workers=1), ["lookahead"])
    assert dummy_report.status is Status.PASS
    remember(dummy_report, "1h", source="synthetic")
    with pytest.raises(SystemExit):
        main(live)
    assert "synthetic data" in " ".join("".join(capsys.readouterr()).split())

    # A passing record saved at 0 bps commission is rejected when live raises commission_bps
    zero_cost_report = verify(
        Lab("sma_crossover", bars, costs=CostConfig(commission_bps=0.0, slippage_bps=0.0), workers=1),
        ["lookahead"],
    )
    assert zero_cost_report.status is Status.PASS
    remember(zero_cost_report, "1h", source="csv")
    with pytest.raises(SystemExit):
        main([*live, "--commission-bps", "25"])
    assert "cost settings" in " ".join("".join(capsys.readouterr()).split())

    # Real CSV verify persists its record (source="csv") and blocks live when FAILED
    with pytest.raises(SystemExit) as csv_failed:
        main(["verify", "--csv", str(csv_path), "--json"])
    assert csv_failed.value.code == 1
    assert json.loads(capsys.readouterr().out)["status"] == "fail"
    with pytest.raises(SystemExit):
        main(live)
    assert "FAILED" in " ".join("".join(capsys.readouterr()).split())

    # A single check doesn't count for another parameter set
    main(
        [
            "verify",
            "--csv",
            str(csv_path),
            "--param",
            "fast=7",
            "--check",
            "lookahead",
            "--report",
            "one.html",
        ]
    )
    assert (tmp_path / "one.html").is_file()
    with pytest.raises(SystemExit):
        main([*live, "--param", "fast=7"])
    assert "AlphaVerify" in " ".join("".join(capsys.readouterr()).split())


def test_verify_suite_risk_fails_on_losing_trade_log(tmp_path, capsys):
    from gammatrade.verify import TradeLogTarget

    csv_file = tmp_path / "losing_trades.csv"
    lines = ["symbol,exit_time,pnl"] + [f"BTC/USD,{1700000000000 + i * DAY},-250.0" for i in range(60)]
    csv_file.write_text("\n".join(lines), encoding="utf-8")

    target = TradeLogTarget.from_csv(csv_file, initial_cash=10_000.0)
    report = verify(Lab.from_target(target), suites=["risk"])
    assert report.status is Status.FAIL
    assert "FAILED" in report.verdict

    with pytest.raises(SystemExit) as exc:
        main(["verify", "--trades-csv", str(csv_file), "--suite", "risk", "--json"])
    assert exc.value.code == 1
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "fail"
    assert "FAILED" in out["verdict"]


def test_2d_sensitivity_heatmap_and_monte_carlo(tmp_path):
    from gammatrade.verify.checks import MonteCarlo, Sensitivity

    bars = synthetic_bars(["AAA"], 400)
    two_d = Lab(
        "sma_crossover",
        bars,
        params={"fast": 10, "slow": 30},
        grid={"fast": [5, 10, 15], "slow": [25, 30, 40]},
        costs=CHEAP,
        workers=1,
    )

    class TwoParam(Follow):
        scale = 0.8

        def on_bar(self, bar):
            self.closes.append(bar.close)
            if len(self.closes) <= self.lookback:
                return
            if bar.close > self.closes[-1 - self.lookback]:
                if not self.position(bar.symbol).is_open:
                    self.buy(bar.symbol, self.size(bar.symbol, self.scale))
            else:
                self.close(bar.symbol)

    trend_lab = Lab(
        TwoParam,
        prices(1, 0.5, 600),
        grid={"lookback": [3, 5, 8], "scale": [0.5, 0.8, 0.95]},
        costs=CHEAP,
        workers=1,
    )
    sens = Sensitivity().run(trend_lab)
    assert sens.chart["kind"] == "heatmap"
    assert sens.chart["x_name"] == "lookback"
    assert sens.chart["y_name"] == "scale"
    assert len(sens.chart["matrix"]) == 3
    assert len(sens.chart["matrix"][0]) == 3

    mc = MonteCarlo(paths=500).run(trend_lab)
    assert mc.status is not Status.SKIP
    assert "risk_of_ruin" in mc.numbers
    assert "var_95" in mc.numbers
    assert "cvar_95" in mc.numbers
    assert mc.chart["kind"] == "paths"

    report = verify(trend_lab, [Sensitivity(), MonteCarlo(paths=200)])
    page = report.save(tmp_path / "heatmap.html").read_text(encoding="utf-8")
    assert '"kind":"heatmap"' in page
    assert two_d.objective_name == "sharpe"


def test_abstracted_targets_and_pluggable_objectives(tmp_path, capsys):
    from gammatrade.verify import CallableTarget, Outcome, ReturnSeriesTarget, TradeLogTarget

    csv_file = tmp_path / "external_trades.csv"
    pnls = [450.0, -120.0, 380.0, 210.0, -90.0] * 12
    lines = ["symbol,exit_time,pnl"] + [f"BTC/USD,{1700000000000 + i * DAY},{p}" for i, p in enumerate(pnls)]
    csv_file.write_text("\n".join(lines), encoding="utf-8")

    target = TradeLogTarget.from_csv(csv_file, initial_cash=50_000.0)
    report = verify(Lab.from_target(target, objective="profit_factor"), suites=["validity", "risk"])
    assert report["sample"].status is Status.WARN  # 60 trades >= 30
    assert report["lookahead"].status is Status.SKIP  # replay check skipped cleanly
    assert report["monte_carlo"].status is Status.PASS
    assert report["bootstrap"].status is Status.PASS

    main(["verify", "--trades-csv", str(csv_file), "--suite", "risk", "--json"])
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["strategy"] == "external_trades"
    assert any(s["name"] == "monte_carlo" for s in cli_out["steps"])

    bars = prices(1, 0.5, 300)

    def external_vectorized(run_bars, params, _run):
        closes = np.array([b.close for b in run_bars], dtype=float)
        lb = int(params.get("lb", 5))
        rets = np.zeros(len(closes))
        if len(closes) > lb + 1:
            sig = (closes[lb:-1] > closes[: -1 - lb]).astype(float)
            bar_r = closes[lb + 1 :] / closes[lb:-1] - 1.0
            rets[lb + 1 :] = sig * bar_r
        return Outcome(
            returns=rets, trades=max(1, int(np.sum(rets != 0))), trade_pnls=tuple(rets[rets != 0] * 100_000)
        )

    c_target = CallableTarget(external_vectorized, bars, name="vec_momentum", params={"lb": 5})
    c_report = verify(
        Lab.from_target(c_target, objective="sortino"),
        ["sample", "lookahead", "permutation:runs=25", "monte_carlo:paths=200"],
    )
    assert c_report["lookahead"].status is Status.PASS
    assert c_report["permutation"].status is Status.PASS

    r_target = ReturnSeriesTarget(np.full(120, 0.002), name="daily_fund")
    r_report = verify(Lab.from_target(r_target, objective="calmar"), suites=["risk"])
    assert r_report["bootstrap"].status is Status.PASS


def test_max_sharpe_matches_global_optimum_across_two_asset_cases():
    from gammatrade.verify.portfolio import solve_max_sharpe

    rng = np.random.default_rng(42)
    grid = np.linspace(0.0, 1.0, 501)
    for _ in range(300):
        scale = 10.0 ** rng.uniform(-5, -1)
        mu = rng.normal(0.0, scale, size=2)
        if np.max(mu) <= 0.0:
            mu[0] = abs(mu[0]) + scale * 0.2
        s1 = scale * 10.0 ** rng.uniform(-0.5, 1.0)
        s2 = scale * 10.0 ** rng.uniform(-0.5, 1.0)
        rho = float(rng.uniform(-0.95, 0.95))
        cov = np.array([[s1 * s1, rho * s1 * s2], [rho * s1 * s2, s2 * s2]])
        w = solve_max_sharpe(mu, cov)
        assert np.all(w >= -1e-9) and math.isclose(float(np.sum(w)), 1.0, abs_tol=1e-6)
        sr = float(w @ mu) / math.sqrt(float(w @ cov @ w))
        best_grid = max(
            float(a * mu[0] + (1.0 - a) * mu[1])
            / math.sqrt(a * a * cov[0, 0] + 2 * a * (1 - a) * cov[0, 1] + (1 - a) ** 2 * cov[1, 1])
            for a in grid
        )
        assert sr > 0.0
        assert sr >= best_grid * 0.999 - 1e-6


def test_skipped_required_check_does_not_report_paper_ready_pass(tmp_path, monkeypatch):
    from gammatrade import cli
    from gammatrade.config import RunConfig
    from gammatrade.verify.portfolio import solve_min_variance
    from gammatrade.verify.record import remember
    from gammatrade.verify.target import TradeLogTarget

    # Without a grid, --suite landscape skips walk_forward (required); must not say "Proceed to paper".
    report = verify(lab(0.5), suites=["landscape"])
    assert report["walk_forward"].status is Status.SKIP
    assert report.status is not Status.PASS
    assert "Proceed to paper" not in report.verdict
    assert "INCOMPLETE" in report.verdict or "FAILED" in report.verdict

    # Even when other required checks run and pass, skipping walk_forward marks verdict INCOMPLETE
    # and require_verified blocks live deployment.
    monkeypatch.setenv("GAMMATRADE_HOME", str(tmp_path / "home"))
    sma_lab = Lab("sma_crossover", prices(1, 0.5, 200), costs=CHEAP, workers=1)
    partial_req = verify(sma_lab, ["lookahead", "walk_forward"])
    assert partial_req["lookahead"].status is Status.PASS
    assert partial_req["walk_forward"].status is Status.SKIP
    assert partial_req.status is Status.WARN
    assert "INCOMPLETE" in partial_req.verdict
    remember(partial_req, "1d", source="coinbase")
    with pytest.raises(ValueError, match="skipped required"):
        cli._check_verified(
            RunConfig(
                strategy="sma_crossover",
                symbols=["X"],
                timeframe="1d",
                require_verified=True,
            )
        )

    # solve_min_variance stays accurate under 100x volatility ratios across 4 strategies
    vols = np.array([0.001, 0.002, 0.02, 0.10])
    corr = np.array(
        [
            [1.0, 0.2, 0.1, 0.0],
            [0.2, 1.0, 0.1, 0.0],
            [0.1, 0.1, 1.0, 0.3],
            [0.0, 0.0, 0.3, 1.0],
        ]
    )
    cov = np.outer(vols, vols) * corr
    w_mv = solve_min_variance(cov)
    exact = np.linalg.solve(cov, np.ones(4))
    exact = np.maximum(exact, 0.0)
    exact /= np.sum(exact)
    assert math.sqrt(float(w_mv @ cov @ w_mv)) <= math.sqrt(float(exact @ cov @ exact)) * 1.002

    # TradeLogTarget.from_csv sorts newest-first CSVs chronologically so drawdown matches oldest-first
    rows = [
        ("2025-01-01", 2000.0),
        ("2025-01-02", -5000.0),
        ("2025-01-03", -3000.0),
        ("2025-01-04", 4000.0),
        ("2025-01-05", -1000.0),
    ]
    fwd = tmp_path / "fwd.csv"
    rev = tmp_path / "rev.csv"
    fwd.write_text("exit_time,pnl\n" + "\n".join(f"{d},{p}" for d, p in rows), encoding="utf-8")
    rev.write_text("exit_time,pnl\n" + "\n".join(f"{d},{p}" for d, p in reversed(rows)), encoding="utf-8")
    assert TradeLogTarget.from_csv(fwd).baseline().drawdown == pytest.approx(
        TradeLogTarget.from_csv(rev).baseline().drawdown
    )

    # Sortino with zero losing bars scores high and finite (never -inf)
    from gammatrade.verify.lab import Outcome
    from gammatrade.verify.objectives import score_sortino

    no_loss = Outcome(returns=np.array([0.0, 0.01, 0.02, 0.0, 0.01]), trades=2)
    with_loss = Outcome(returns=np.array([0.0, 0.01, -0.005, 0.02, 0.01]), trades=3)
    lab_s = Lab.from_target(TradeLogTarget.from_csv(fwd), objective="sortino")
    s_no_loss = score_sortino(no_loss, lab_s.bars_per_year)
    s_with_loss = score_sortino(with_loss, lab_s.bars_per_year)
    assert math.isfinite(s_no_loss)
    assert s_no_loss > s_with_loss > 0
    assert lab_s.score(no_loss) == pytest.approx(s_no_loss)
    assert lab_s.score(no_loss) > lab_s.score(with_loss)

    # PortfolioLab min_variance gives 0 weight to an inactive (zero-variance) strategy and finite div ratio
    class NeverTrades(Strategy):
        def on_bar(self, bar):
            pass

    from gammatrade.verify.portfolio import PortfolioLab

    plab = PortfolioLab({"active": "sma_crossover", "flat": NeverTrades}, prices(1, 0.5, 250), costs=CHEAP)
    prep = plab.evaluate(allocator="min_variance", mc_paths=50)
    assert prep.weights["flat"] == pytest.approx(0.0)
    assert prep.weights["active"] == pytest.approx(1.0)
    assert prep.diversification_ratio == pytest.approx(1.0)

    # fingerprint() notices edits to local modules imported by the strategy file
    from gammatrade.verify.record import fingerprint

    helper = tmp_path / "my_signal_helper.py"
    strat_file = tmp_path / "uses_helper.py"
    helper.write_text("THRESHOLD = 1.0\n", encoding="utf-8")
    strat_file.write_text(
        "import my_signal_helper\n"
        "from gammatrade import Strategy\n"
        "class UsesHelper(Strategy):\n"
        "    def on_bar(self, bar):\n"
        "        _ = my_signal_helper.THRESHOLD\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    fp1 = fingerprint(str(strat_file), {}, "1h")
    helper.write_text("THRESHOLD = 2.0\n", encoding="utf-8")
    fp2 = fingerprint(str(strat_file), {}, "1h")
    assert fp1 != fp2


@pytest.mark.parametrize("objective", ["profit_factor", "expectancy"])
def test_walk_forward_scores_the_trades_of_the_test_periods(objective):
    finding = WalkForward().run(lab(1.0, grid={"lookback": [3, 5, 10]}, objective=objective))
    assert finding.numbers["oos_score"] > 0
