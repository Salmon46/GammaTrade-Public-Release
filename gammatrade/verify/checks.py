"""AlphaVerify checks for validity, parameter stability, risk, and execution stress."""

from __future__ import annotations

import itertools
import math
from dataclasses import dataclass, field
from enum import StrEnum
from statistics import NormalDist
from typing import Any, ClassVar

import numpy as np

from gammatrade.core.models import to_datetime
from gammatrade.plugins import Configurable, find, named
from gammatrade.verify.lab import Lab, Outcome, Run, drawdown, sharpe, with_params

NORMAL = NormalDist()


class Status(StrEnum):
    PASS = "pass"
    WARN = "warn"
    FAIL = "fail"
    SKIP = "skip"


@dataclass
class Finding:
    """Result of one check."""

    status: Status
    summary: str
    numbers: dict[str, float] = field(default_factory=dict)
    chart: dict[str, Any] = field(default_factory=dict)


class Check(Configurable):
    """Base class for AlphaVerify checks. Subclass to add a custom check."""

    _is_base: ClassVar[bool] = True
    _not_parameters: ClassVar[tuple[str, ...]] = ("name", "question", "required", "suite")
    name: ClassVar[str] = ""
    question: ClassVar[str] = ""
    suite: ClassVar[str] = "custom"  # validity | landscape | risk | stress | custom
    required: ClassVar[bool] = False

    def run(self, lab: Lab) -> Finding:
        raise NotImplementedError


def grade(good: bool, acceptable: bool) -> Status:
    return Status.PASS if good else Status.WARN if acceptable else Status.FAIL


# Suite 1: Statistical Validity


class Sample(Check):
    """Checks that there are enough closed trades to draw conclusions."""

    name = "sample"
    question = "Enough closed trades"
    suite = "validity"
    required = True
    enough = 100
    least = 30

    def run(self, lab: Lab) -> Finding:
        trades = lab.base.trades
        days = float(lab.times[-1] - lab.times[0]) / 86_400_000 if len(lab.times) >= 2 else 0.0
        return Finding(
            grade(trades >= self.enough, trades >= self.least),
            f"{trades} closed trades over {days:,.0f} days (minimum {self.least}, aim for {self.enough}).",
            {"trades": float(trades), "days": days},
        )


class Lookahead(Check):
    """Checks that repeated runs match and truncating future bars does not change earlier returns."""

    name = "lookahead"
    question = "No lookahead or randomness"
    suite = "validity"
    required = True
    cuts = 4

    def run(self, lab: Lab) -> Finding:
        if not lab.supports_replay:
            return Finding(Status.SKIP, "Needs bar replay; skipped for static trade or return logs.")
        times = lab.times
        cuts = [int(times[len(times) * i // (self.cuts + 1)]) for i in range(1, self.cuts + 1)]
        again, *shorter = lab.run([Run(), *(Run(end_ms=cut) for cut in cuts)])
        base = lab.base.returns
        if not _same(again.returns, base):
            return Finding(
                Status.FAIL,
                "Non-deterministic run: two identical runs returned different results. "
                "Check for unseeded randomness, wall-clock time, or shared state.",
            )
        for cut, run in zip(cuts, shorter, strict=True):
            if not _same(run.returns, base[: len(run.returns)]):
                return Finding(
                    Status.FAIL,
                    f"Cutting off future bars after {to_datetime(cut):%Y-%m-%d} changed earlier returns.",
                )
        return Finding(
            Status.PASS,
            f"Same returns on a repeat run and across {self.cuts} shorter prefixes.",
        )


def _same(a: np.ndarray, b: np.ndarray) -> bool:
    return len(a) == len(b) and bool(np.allclose(a, b, rtol=0, atol=1e-12))


class Permutation(Check):
    """Shuffles OHLC bars (Masters method) to see how often luck beats the strategy.

    When a parameter grid is given, every grid variant runs on each shuffled series so the
    p-value accounts for search bias.
    """

    name = "permutation"
    question = "Beats shuffled prices"
    suite = "validity"
    required = True
    runs = 200
    most_variants = 24
    significance = 0.05

    def run(self, lab: Lab) -> Finding:
        if not lab.supports_replay:
            return Finding(Status.SKIP, "Needs bar replay; skipped for static trade or return logs.")
        if not lab.base.trades:
            return Finding(Status.FAIL, "No trades were made.")
        variants = lab.variants(self.most_variants) if lab.supports_params and lab.grid else [{}]
        seeds = [lab.seed * 1_000_003 + i for i in range(self.runs)]
        found = lab.run([with_params(v, shuffle=seed) for seed in seeds for v in variants])
        size = len(variants)
        best = [max(lab.score(o) for o in found[i : i + size]) for i in range(0, len(found), size)]
        actual = lab.score(lab.base)
        if lab.grid and lab.supports_params:
            actual = max(actual, *(lab.score(o) for o in lab.run([with_params(v) for v in variants])))
        better = sum(score >= actual for score in best)
        p = (better + 1) / (self.runs + 1)
        scope = f"best of {size} variants" if (lab.grid and lab.supports_params) else "strategy"
        verdict = (
            f"Passes at p <= {self.significance:g}."
            if p <= self.significance
            else f"Could easily be luck (need p <= {self.significance:g})."
        )
        return Finding(
            grade(p <= self.significance, p <= 3 * self.significance),
            f"On {self.runs} shuffled price series, {scope} beat the real {lab.objective_name} "
            f"({actual:.2f}) {better}/{self.runs} times (p = {p:.3f}). {verdict}",
            {
                "p_value": p,
                "observed_score": actual,
                "null_median_score": float(np.median(best)),
                "runs": float(self.runs),
            },
            _histogram(
                best, actual, f"Null distribution ({lab.objective_name} on permuted bars)", "observed"
            ),
        )


class SelectionBias(Check):
    """Deflated Sharpe Ratio (Bailey & López de Prado) adjusted for trial count and non-normality."""

    name = "selection_bias"
    question = "Selection bias (Deflated Sharpe)"
    suite = "validity"
    required = True
    confidence = 0.95

    def run(self, lab: Lab) -> Finding:
        returns, n = lab.base.returns, len(lab.base.returns)
        trials = max(lab.tried, lab.variant_count)
        observed = lab.base.sharpe
        if n < 30 or observed == 0:
            return Finding(Status.FAIL, "Too few return bars or zero Sharpe.")
        spread = 1 / math.sqrt(n - 1)
        if lab.grid and lab.supports_replay and lab.supports_params:
            scores = [o.sharpe for o in lab.run([with_params(v) for v in lab.variants(200)]) if not o.refused]
            spread = max(spread, float(np.std(scores, ddof=1)) if len(scores) > 1 else 0.0)
        by_luck = expected_best(trials) * spread
        centered = returns - returns.mean()
        deviation = returns.std()
        skew = float((centered**3).mean() / deviation**3) if deviation > 1e-12 else 0.0
        kurtosis = float((centered**4).mean() / deviation**4) if deviation > 1e-12 else 3.0
        variance = max(1e-12, 1 - skew * observed + (kurtosis - 1) / 4 * observed**2)
        dsr = NORMAL.cdf((observed - by_luck) * math.sqrt((n - 1) / variance))
        note = "" if lab.grid or lab.tried else " Pass --grid or --tried to count manual attempts."
        return Finding(
            grade(dsr >= self.confidence, dsr >= 0.8),
            f"Deflated Sharpe = {dsr:.1%} over {trials} trial(s) "
            f"(Sharpe {lab.annual(observed):.2f} vs. expected best by chance "
            f"{lab.annual(by_luck):.2f}; skew {skew:.2f}, kurtosis {kurtosis:.2f}).{note}",
            {
                "dsr": dsr,
                "trials": float(trials),
                "observed_sharpe": lab.annual(observed),
                "expected_max_null_sharpe": lab.annual(by_luck),
                "skew": skew,
                "kurtosis": kurtosis,
            },
        )


def expected_best(trials: int) -> float:
    """Expected maximum of ``trials`` i.i.d. standard normal variables."""
    if trials <= 1:
        return 0.0
    euler = 0.5772156649
    return (1 - euler) * NORMAL.inv_cdf(1 - 1 / trials) + euler * NORMAL.inv_cdf(1 - 1 / (trials * math.e))


class DataSnooping(Check):
    """Hansen's Superior Predictive Ability (SPA) and White's Reality Check bootstrap test."""

    name = "data_snooping"
    suite = "validity"
    question = "Multiple-testing check (Hansen SPA / White RC)"
    required = False
    runs = 400
    most_variants = 40
    seed = 42

    def run(self, lab: Lab) -> Finding:
        if not (lab.supports_replay and lab.supports_params):
            return Finding(Status.SKIP, "Needs a strategy with parameters and bar replay.")
        outcomes = []
        if lab.grid:
            outcomes = [
                o
                for o in lab.run([with_params(v) for v in lab.variants(self.most_variants)])
                if not o.refused
            ]
        if len(outcomes) < 3:
            return Finding(Status.SKIP, "Requires at least 3 grid variants (provide --grid).")

        mat = np.column_stack([o.returns for o in outcomes])
        t_len, m = mat.shape
        if t_len < 30:
            return Finding(Status.SKIP, "Too few observations for stationary block bootstrap.")

        means = np.mean(mat, axis=0)
        stds = np.std(mat, axis=0, ddof=1)
        se = np.maximum(stds / math.sqrt(t_len), 1e-12)

        obs_rc = float(np.max(means))
        obs_spa = float(np.max(means / se))

        # Hansen (2005): variants that did much worse than zero are not centered, or they would make
        # a good result look like luck
        threshold = -math.sqrt(2.0 * math.log(max(2.0, math.log(max(3, t_len)))))
        spa_center = np.where(means / se >= threshold, means, 0.0)
        rc_centered = mat - means[None, :]
        spa_centered = mat - spa_center[None, :]

        block = max(5.0, 2.0 * t_len ** (1.0 / 3.0))
        rng = np.random.default_rng(self.seed + 717)
        boot_rc = np.empty(self.runs)
        boot_spa = np.empty(self.runs)
        for i in range(self.runs):
            new = np.asarray(rng.random(t_len) < 1.0 / block, dtype=bool)
            new[0] = True
            begins = np.flatnonzero(new)
            starts = rng.integers(0, t_len, len(begins))
            which = np.cumsum(new) - 1
            idx = (starts[which] + np.arange(t_len) - begins[which]) % t_len
            boot_rc[i] = float(np.max(np.mean(rc_centered[idx], axis=0)))
            boot_spa[i] = float(np.max(np.mean(spa_centered[idx], axis=0) / se))

        p_rc = float((1 + np.sum(boot_rc >= obs_rc)) / (self.runs + 1))
        p_spa = float((1 + np.sum(boot_spa >= obs_spa)) / (self.runs + 1))

        if p_spa <= 0.05:
            status = Status.PASS
            summary = (
                f"Best of {m} variants passes Hansen SPA (p = {p_spa:.3f}) and White RC (p = {p_rc:.3f})."
            )
        elif p_spa <= 0.15:
            status = Status.WARN
            summary = f"Borderline across {m} variants: Hansen SPA p = {p_spa:.3f}, White RC p = {p_rc:.3f}."
        else:
            status = Status.FAIL
            summary = (
                f"Best of {m} variants does not beat search luck: Hansen SPA p = {p_spa:.3f}, "
                f"White RC p = {p_rc:.3f}."
            )
        return Finding(
            status,
            summary,
            {
                "spa_p_value": round(p_spa, 4),
                "white_rc_p_value": round(p_rc, 4),
                "variants": m,
                "observed_spa_t": round(obs_spa, 3),
            },
            _histogram(boot_spa, obs_spa, "Hansen SPA bootstrap max t-statistic", label="observed"),
        )


class Overfitting(Check):
    """Estimates how often the in-sample winner ranks below median out-of-sample (purged CSCV)."""

    name = "overfitting"
    question = "Overfitting across parameter grid (CSCV)"
    suite = "validity"
    blocks = 10
    embargo_pct = 0.01  # fraction of total observations purged at train/test transition seams
    most_variants = 60

    def run(self, lab: Lab) -> Finding:
        if not (lab.supports_replay and lab.supports_params):
            return Finding(Status.SKIP, "Needs a strategy with parameters and bar replay.")
        outcomes = []
        if lab.grid:
            outcomes = [
                o
                for o in lab.run([with_params(v) for v in lab.variants(self.most_variants)])
                if not o.refused
            ]
        if len(outcomes) < 4:
            return Finding(Status.SKIP, "Needs at least 4 grid variants (pass --grid).")
        table = np.column_stack([o.returns for o in outcomes])
        n_obs = table.shape[0]
        embargo = max(0, round(self.embargo_pct * n_obs))
        parts = np.array_split(table, self.blocks)
        ranks = []
        for chosen in itertools.combinations(range(self.blocks), self.blocks // 2):
            chosen_set = set(chosen)
            is_blocks: list[np.ndarray] = []
            oos_blocks: list[np.ndarray] = []
            for b_idx, block in enumerate(parts):
                trimmed = block
                # Purge leading/trailing rows at train/test seam boundaries to prevent serial leakage
                if embargo > 0 and len(trimmed) > 2 * embargo + 2:
                    if b_idx > 0 and ((b_idx - 1) in chosen_set) != (b_idx in chosen_set):
                        trimmed = trimmed[embargo:]
                    if b_idx + 1 < self.blocks and ((b_idx + 1) in chosen_set) != (b_idx in chosen_set):
                        trimmed = trimmed[:-embargo]
                if b_idx in chosen_set:
                    is_blocks.append(trimmed)
                else:
                    oos_blocks.append(trimmed)
            first = np.vstack(is_blocks)
            second = np.vstack(oos_blocks)
            best = int(np.argmax([sharpe(column) for column in first.T]))
            other = np.array([sharpe(column) for column in second.T])
            ranks.append((np.sum(other < other[best]) + np.sum(other == other[best]) / 2) / len(other))
        pbo = float(np.mean(np.array(ranks) <= 0.5))
        return Finding(
            grade(pbo <= 0.2, pbo <= 0.4),
            f"In-sample winner fell below median out-of-sample in {pbo:.1%} of {len(ranks)} splits "
            f"({len(outcomes)} variants, {embargo}-bar gap at split seams; pure luck is ~50%).",
            {
                "pbo": pbo,
                "variants": float(len(outcomes)),
                "partitions": float(len(ranks)),
                "embargo_bars": float(embargo),
            },
            _histogram(ranks, 0.5, "Out-of-sample rank percentile of IS winner", "median (0.5)"),
        )


class SignalAblation(Check):
    """Checks whether attached external data feeds improve returns over price-only and shuffled runs."""

    name = "signal_ablation"
    question = "External data contribution"
    suite = "validity"
    runs = 40
    significance = 0.05

    def run(self, lab: Lab) -> Finding:
        if not lab.supports_replay or not lab.events:
            return Finding(Status.SKIP, "No historical external events attached.")
        actual = lab.score(lab.base)
        price_only = lab.run([Run(drop_events=True)])[0]
        ablation_score = lab.score(price_only)
        seeds = [lab.seed * 2654435 + i for i in range(self.runs)]
        permuted = lab.run([Run(shuffle_events=s) for s in seeds])
        null_scores = [lab.score(o) for o in permuted]
        better = sum(s >= actual for s in null_scores)
        p = (better + 1) / (self.runs + 1)
        lift = actual - ablation_score
        return Finding(
            grade(p <= self.significance and lift > 0, lift > 0),
            f"External data changed {lab.objective_name} by {lift:+.2f} vs. price-only "
            f"({ablation_score:.2f} to {actual:.2f}); shuffled external events beat it in "
            f"{better}/{self.runs} runs (p = {p:.3f}).",
            {
                "p_value": p,
                "observed_score": actual,
                "price_only_score": ablation_score,
                "signal_lift": lift,
                "null_median_score": float(np.median(null_scores)),
            },
            _histogram(
                null_scores,
                actual,
                f"Null distribution ({lab.objective_name} with shuffled O-Adapter)",
                "observed",
            ),
        )


# Suite 2: Parameter Landscape


class WalkForward(Check):
    """Rolling or anchored walk-forward check measuring out-of-sample efficiency."""

    name = "walk_forward"
    question = "Walk-forward out-of-sample"
    suite = "landscape"
    required = True
    windows = 5
    train = 0.6
    anchored = False
    most_variants = 60

    def run(self, lab: Lab) -> Finding:
        if not (lab.supports_replay and lab.supports_params):
            return Finding(Status.SKIP, "Needs a strategy with parameters and bar replay.")
        if not lab.grid:
            return Finding(Status.SKIP, "Requires a parameter grid (provide --grid or [grid] in config).")
        times, n = lab.times, len(lab.times)
        test = int(n / (self.windows + self.train / (1 - self.train)))
        if test < 20:
            return Finding(Status.SKIP, "Insufficient bars for walk-forward partitioning.")
        first = n - self.windows * test
        variants = lab.variants(self.most_variants)
        kept: list[np.ndarray] = []
        pnls: list[float] = []
        trained_scores: list[float] = []
        for w in range(self.windows):
            begin = 0 if self.anchored else w * test
            middle = first + w * test
            end = int(times[min(middle + test, n) - 1])
            tried = lab.run(
                [with_params(v, start_ms=int(times[begin]), end_ms=int(times[middle - 1])) for v in variants]
            )
            best = max(range(len(variants)), key=lambda i: lab.score(tried[i]))
            if tried[best].refused:
                return Finding(Status.SKIP, "No valid parameter combination accepted by strategy.")
            trained_scores.append(lab.score(tried[best]))
            oos = lab.run([with_params(variants[best], start_ms=int(times[middle]), end_ms=end)])[0]
            kept.append(oos.returns)
            pnls += oos.trade_pnls
        joined = np.concatenate(kept)
        oos_outcome = Outcome(joined, trades=len(pnls), trade_pnls=tuple(pnls), initial_cash=lab.initial_cash)
        is_mean = float(np.mean(trained_scores))
        oos_score = lab.score(oos_outcome)
        efficiency = oos_score / is_mean if is_mean > 0 else 0.0
        growth = float(np.prod(1 + joined))
        winning = sum(float(np.prod(1 + k)) > 1 for k in kept)
        mode = "anchored" if self.anchored else "rolling"
        return Finding(
            grade(growth > 1 and efficiency >= 0.5, growth > 1),
            f"Out-of-sample return {growth - 1:+.1%} across {self.windows} {mode} windows "
            f"({winning}/{self.windows} profitable); OOS/IS ratio = {efficiency:.2f} "
            f"({oos_score:.2f} vs. {is_mean:.2f} {lab.objective_name}).",
            {
                "oos_return": growth - 1,
                "wfe": efficiency,
                "oos_score": oos_score,
                "is_mean_score": is_mean,
                "winning_windows": float(winning),
            },
            {
                "kind": "line",
                "title": "Concatenated OOS equity curve",
                "values": _thin(np.cumprod(1 + joined)),
            },
        )


class Sensitivity(Check):
    """2D parameter heatmap when a multi-parameter grid is given, or 1D local perturbations."""

    name = "sensitivity"
    question = "Parameter sensitivity"
    suite = "landscape"
    steps = "0.8,0.9,1.1,1.2"
    max_axis = 10

    def run(self, lab: Lab) -> Finding:
        if not (lab.supports_replay and lab.supports_params):
            return Finding(Status.SKIP, "Needs a strategy with parameters and bar replay.")
        base_score = lab.score(lab.base)
        if base_score <= 0:
            return Finding(
                Status.FAIL,
                f"Baseline {lab.objective_name} ({base_score:.2f}) is non-positive; no profitable region to evaluate.",
            )

        grid_axes = [
            (name, _sample_axis(values, self.max_axis))
            for name, values in lab.grid.items()
            if len(values) >= 2
            and all(isinstance(v, int | float) and not isinstance(v, bool) for v in values)
        ]
        if len(grid_axes) >= 2:
            return self._run_2d_heatmap(lab, base_score, grid_axes[0], grid_axes[1])
        return self._run_1d_perturbation(lab, base_score)

    def _run_2d_heatmap(
        self,
        lab: Lab,
        base_score: float,
        axis_x: tuple[str, list[Any]],
        axis_y: tuple[str, list[Any]],
    ) -> Finding:
        x_name, x_vals = axis_x
        y_name, y_vals = axis_y
        pairs = [(xv, yv) for yv in y_vals for xv in x_vals]
        outcomes = lab.run([with_params({x_name: xv, y_name: yv}) for xv, yv in pairs])
        matrix: list[list[float | None]] = []
        valid_scores: list[float] = []
        idx = 0
        for _ in y_vals:
            row: list[float | None] = []
            for _ in x_vals:
                o = outcomes[idx]
                idx += 1
                if o.refused:
                    row.append(None)
                else:
                    s = lab.score(o)
                    row.append(round(s, 4) if math.isfinite(s) else None)
                    if math.isfinite(s):
                        valid_scores.append(s)
            matrix.append(row)

        if not valid_scores:
            return Finding(Status.FAIL, "All 2D parameter grid combinations were rejected by the strategy.")
        island_ratio = float(np.mean([s >= 0.5 * base_score for s in valid_scores]))
        positive_ratio = float(np.mean([s > 0 for s in valid_scores]))
        median_score = float(np.median(valid_scores))
        chosen_x = _nearest_index(x_vals, lab.values.get(x_name))
        chosen_y = _nearest_index(y_vals, lab.values.get(y_name))
        return Finding(
            grade(island_ratio >= 0.6, island_ratio >= 0.35),
            f"2D parameter surface ({x_name} x {y_name}, {len(valid_scores)} valid cells): "
            f"{island_ratio:.0%} of cells retain >= 50% of baseline {lab.objective_name} ({base_score:.2f}); "
            f"{positive_ratio:.0%} are positive (surface median {median_score:.2f}).",
            {
                "stability_island_ratio": island_ratio,
                "positive_cell_ratio": positive_ratio,
                "surface_median_score": median_score,
                "baseline_score": base_score,
            },
            {
                "kind": "heatmap",
                "title": f"2D Sensitivity Heatmap ({lab.objective_name}): {x_name} vs {y_name}",
                "x_name": x_name,
                "y_name": y_name,
                "x_labels": [f"{v:g}" for v in x_vals],
                "y_labels": [f"{v:g}" for v in y_vals],
                "matrix": matrix,
                "chosen_x": chosen_x,
                "chosen_y": chosen_y,
                "metric_label": lab.objective_name,
            },
        )

    def _run_1d_perturbation(self, lab: Lab, base_score: float) -> Finding:
        around: list[tuple[str, Any]] = []
        for name, value in lab.values.items():
            if isinstance(value, bool | str) or value == 0:
                continue
            for factor in (float(s) for s in self.steps.split(",")):
                near: Any = value * factor
                if isinstance(value, int):
                    near = round(near) if round(near) != value else value + (1 if factor > 1 else -1)
                if (name, near) not in around and near != value:
                    around.append((name, near))
        if not around:
            return Finding(Status.SKIP, "Strategy exposes no numeric parameters for perturbation.")
        found = [
            (name, near, lab.score(o))
            for (name, near), o in zip(around, lab.run([with_params({n: v}) for n, v in around]), strict=True)
            if not o.refused
        ]
        if not found:
            return Finding(Status.FAIL, "All perturbed parameter sets were rejected by the strategy.")
        kept = [s / base_score for _, _, s in found]
        stable = float(np.mean([k >= 0.5 for k in kept]))
        name, near, worst = min(found, key=lambda f: f[2])
        return Finding(
            grade(stable >= 0.8, stable >= 0.5),
            f"{stable:.0%} of {len(found)} local perturbations retain >= 50% of baseline {lab.objective_name} "
            f"({base_score:.2f}). Weakest neighbor: {name}={near:.4g} ({worst:.2f}).",
            {"stable_ratio": stable, "worst_score": worst, "baseline_score": base_score},
            {
                "kind": "bars",
                "title": f"Local parameter perturbation ({lab.objective_name})",
                "labels": [f"{n}={v:.4g}" for n, v, _ in found],
                "values": [s for _, _, s in found],
                "mark": base_score,
            },
        )


def _sample_axis(values: list[Any], max_items: int) -> list[Any]:
    if len(values) <= max_items:
        return list(values)
    indices = np.linspace(0, len(values) - 1, max_items, dtype=int)
    return [values[int(i)] for i in dict.fromkeys(indices)]


def _nearest_index(axis: list[Any], target: Any) -> int:
    if target is None or not isinstance(target, int | float):
        return -1
    return min(range(len(axis)), key=lambda i: abs(float(axis[i]) - float(target)))


# Suite 3: Risk and Tail Distribution


class MonteCarlo(Check):
    """Resamples closed trades to estimate Risk of Ruin, VaR, CVaR, and drawdowns."""

    name = "monte_carlo"
    question = "Monte Carlo drawdown and ruin risk"
    suite = "risk"
    paths = 2000
    ruin_drawdown = 0.50  # 50% equity drawdown treated as ruin threshold
    max_ruin_prob = 0.05

    def run(self, lab: Lab) -> Finding:
        pnls = np.asarray(lab.trade_pnls, dtype=float)
        if len(pnls) < 5:
            return Finding(Status.SKIP, "Requires at least 5 closed trades for trade-level resampling.")
        cash = lab.initial_cash
        n = len(pnls)
        rng = np.random.default_rng(lab.seed + 7919)

        indices = rng.integers(0, n, size=(self.paths, n))
        sampled = pnls[indices]
        equities = np.maximum(0.0, cash + np.cumsum(sampled, axis=1))
        peaks = np.maximum.accumulate(np.hstack([np.full((self.paths, 1), cash), equities]), axis=1)[:, 1:]
        drawdowns = np.where(peaks > 0, 1.0 - equities / peaks, 1.0)
        max_dds = drawdowns.max(axis=1)
        terminal_returns = equities[:, -1] / cash - 1.0

        risk_of_ruin = float(np.mean(max_dds >= self.ruin_drawdown))
        var_95 = float(-np.percentile(terminal_returns, 5))
        tail = terminal_returns[terminal_returns <= np.percentile(terminal_returns, 5)]
        cvar_95 = float(-np.mean(tail)) if len(tail) else var_95
        median_ret = float(np.median(terminal_returns))
        p5_ret = float(np.percentile(terminal_returns, 5))
        p95_ret = float(np.percentile(terminal_returns, 95))
        p95_dd = float(np.percentile(max_dds, 95))

        actual_curve = np.maximum(1e-6, cash + np.cumsum(pnls)) / cash
        sample_paths = [_thin(equities[i] / cash, 120) for i in range(min(40, self.paths))]
        return Finding(
            grade(risk_of_ruin <= self.max_ruin_prob and median_ret > 0, risk_of_ruin <= 0.15),
            f"Over {self.paths:,} resampled trade paths: chance of a {self.ruin_drawdown:.0%}+ drawdown = "
            f"{risk_of_ruin:.1%}, median return {median_ret:+.1%} (90% range {p5_ret:+.1%} to {p95_ret:+.1%}), "
            f"95% VaR {var_95:.1%}, CVaR {cvar_95:.1%}, 95th-pct drawdown {p95_dd:.1%}.",
            {
                "risk_of_ruin": risk_of_ruin,
                "median_return": median_ret,
                "p5_return": p5_ret,
                "p95_return": p95_ret,
                "var_95": var_95,
                "cvar_95": cvar_95,
                "p95_max_drawdown": p95_dd,
            },
            {
                "kind": "paths",
                "log": False,
                "title": f"Trade-Level Monte Carlo Equity Fan ({self.paths:,} resampled trade paths)",
                "paths": sample_paths,
                "values": _thin(actual_curve, 120),
            },
        )


class Bootstrap(Check):
    """Stationary block bootstrap on bar returns, keeping volatility clustering."""

    name = "bootstrap"
    question = "Block bootstrap return range"
    suite = "risk"
    paths = 2000
    most_drawdown = 0.35

    def run(self, lab: Lab) -> Finding:
        returns = lab.base.returns
        n = len(returns)
        if n < 10:
            return Finding(Status.SKIP, "Requires at least 10 return periods for block bootstrapping.")
        block = max(5.0, 2 * n ** (1 / 3))
        rng = np.random.default_rng(lab.seed)
        ends: list[float] = []
        falls: list[float] = []
        samples: list[np.ndarray] = []
        for _ in range(self.paths):
            new = rng.random(n) < 1 / block
            new[0] = True
            begins = np.flatnonzero(new)
            starts = rng.integers(0, n, len(begins))
            which = np.cumsum(new) - 1
            path = np.cumprod(1 + returns[(starts[which] + np.arange(n) - begins[which]) % n])
            ends.append(path[-1])
            falls.append(drawdown(path))
            if len(samples) < 40:
                samples.append(path)
        low, middle, high = (float(np.percentile(ends, q)) - 1 for q in (5, 50, 95))
        p95_dd = float(np.percentile(falls, 95))
        loss_prob = float(np.mean(np.array(ends) < 1))
        return Finding(
            grade(loss_prob <= 0.1 and p95_dd <= self.most_drawdown, loss_prob <= 0.25),
            f"Block bootstrap ({self.paths:,} paths): {loss_prob:.1%} chance of losing money, "
            f"90% return range [{low:+.1%}, {high:+.1%}], 95th-pct drawdown {p95_dd:.1%} "
            f"(backtest drawdown {lab.base.drawdown:.1%}).",
            {
                "prob_loss": loss_prob,
                "p5_return": low,
                "median_return": middle,
                "p95_return": high,
                "p95_drawdown": p95_dd,
            },
            {
                "kind": "paths",
                "log": True,
                "title": "Stationary Block Bootstrap Equity Trajectories",
                "paths": [_thin(p, 120) for p in samples],
                "values": _thin(np.cumprod(1 + returns), 120),
            },
        )


class Consistency(Check):
    """Checks return stability across equal sub-periods and market regimes."""

    name = "consistency"
    question = "Consistency across periods and regimes"
    suite = "risk"
    parts = 8

    def run(self, lab: Lab) -> Finding:
        returns = lab.base.returns
        if len(returns) < self.parts:
            return Finding(Status.SKIP, "Insufficient periods to partition time series.")
        pieces = [float(np.prod(1 + p)) - 1 for p in np.array_split(returns, self.parts)]
        winning = sum(p > 0 for p in pieces)
        by_phase: dict[str, float] = {}
        if lab.bars:
            market = _market_returns(lab)
            if len(market) == len(returns):
                window = max(20, len(market) // 40)
                trend, wild = _rolling(market, window)
                typical = float(np.median(wild))
                phases = {
                    "bull": trend > 0,
                    "bear": trend <= 0,
                    "low_vol": wild <= typical,
                    "high_vol": wild > typical,
                }
                by_phase = {
                    name: lab.annual(sharpe(returns[mask]))
                    for name, mask in phases.items()
                    if mask.sum() > 20
                }
        weakest = min(by_phase, key=by_phase.__getitem__, default="")
        regime_note = f" Weakest regime: {weakest} (Sharpe {by_phase[weakest]:.2f})." if weakest else ""
        return Finding(
            grade(winning >= 0.7 * self.parts, winning >= 0.5 * self.parts),
            f"{winning}/{self.parts} equal sub-periods were profitable.{regime_note}",
            {"winning_subperiods": float(winning), **{f"sharpe_{k}": v for k, v in by_phase.items()}},
            {
                "kind": "bars",
                "title": "Sub-period returns (%)",
                "labels": [f"P{i + 1}" for i in range(self.parts)],
                "values": [100 * p for p in pieces],
            },
        )


class Concentration(Check):
    """Checks how much of total profit comes from the top 5% of trades."""

    name = "concentration"
    question = "Profit concentration"
    suite = "risk"
    part = 0.05

    def run(self, lab: Lab) -> Finding:
        profits = sorted(lab.trade_pnls, reverse=True)
        if not profits:
            return Finding(Status.SKIP, "No individual trade PnLs available.")
        total = sum(profits)
        if total <= 0:
            return Finding(Status.FAIL, "Total closed-trade PnL is not positive.")
        best = max(1, round(self.part * len(profits)))
        share = sum(profits[:best]) / total
        note = " Removing these top trades turns net PnL negative." if share >= 1 else ""
        return Finding(
            grade(share < 1, share < 2),
            f"Top {best}/{len(profits)} trades ({self.part:.0%}) account for {share:.0%} of net PnL.{note}",
            {"top_trade_pnl_share": share, "top_trade_count": float(best)},
        )


class Benchmark(Check):
    """CAPM alpha, beta, and t-statistic against equal-weight buy-and-hold."""

    name = "benchmark"
    question = "Alpha and beta vs. buy-and-hold"
    suite = "risk"

    def run(self, lab: Lab) -> Finding:
        if not lab.bars:
            return Finding(Status.SKIP, "Requires underlying market bars for buy-and-hold benchmark.")
        returns, market = lab.base.returns, _market_returns(lab)
        if len(returns) != len(market) or len(returns) < 2:
            return Finding(Status.SKIP, "Return series length does not align with benchmark bars.")
        variance = float(np.var(market))
        beta = float(np.cov(returns, market, ddof=0)[0, 1]) / variance if variance > 0 else 0.0
        residual = returns - beta * market
        t_stat = sharpe(residual) * math.sqrt(len(residual))
        alpha = float(residual.mean()) * lab.bars_per_year
        own, held = lab.annual(sharpe(returns)), lab.annual(sharpe(market))
        return Finding(
            grade(t_stat >= 1.65, own > held),
            f"Strategy Sharpe {own:.2f} vs. buy-and-hold {held:.2f} "
            f"(annual alpha {alpha:+.1%}, beta {beta:.2f}, t = {t_stat:.2f}).",
            {"alpha": alpha, "beta": beta, "t_stat": t_stat, "benchmark_sharpe": held},
        )


# Suite 4: Execution Stress


class Costs(Check):
    """Scales commission and slippage multiples to find where returns turn negative."""

    name = "costs"
    question = "Sensitivity to higher costs"
    suite = "stress"
    required = True

    def run(self, lab: Lab) -> Finding:
        if not lab.supports_replay:
            return Finding(Status.SKIP, "Requires bar-replay target; skipped for static trade/return logs.")
        factors = [0.0, 1.0, 1.5, 2.0, 3.0, 5.0]
        found = lab.run([Run(cost_factor=f) for f in factors])
        growth = [o.growth - 1 for o in found]
        if (
            lab.target is not None
            and lab.base.trades > 0
            and np.allclose(found[0].returns, found[-1].returns, rtol=1e-12, atol=1e-12)
        ):
            return Finding(
                Status.WARN,
                "Target returned identical results at 0x and 5x costs; verify that it applies run.cost_factor.",
                {"cost_ceiling_multiple": 0.0, "return_at_2x": growth[3]},
            )
        profitable = [f for f, g in zip(factors, growth, strict=True) if g > 0]
        ceiling = max(profitable, default=0.0)
        if ceiling >= 1:
            lead = f"Stays profitable up to {ceiling:g}x costs."
        elif profitable:
            lead = "Only profitable before costs; loses money at 1x costs."
        else:
            lead = "Loses money even with zero costs."
        return Finding(
            grade(ceiling >= 2, ceiling >= 1.5),
            f"{lead} Return: {growth[0]:+.1%} (0x), {growth[1]:+.1%} (1x), {growth[3]:+.1%} (2x).",
            {"cost_ceiling_multiple": ceiling, "return_at_2x": growth[3]},
            {
                "kind": "bars",
                "title": "Cumulative return vs. transaction cost multiple (%)",
                "labels": [f"{f:g}x" for f in factors],
                "values": [100 * g for g in growth],
            },
        )


class Delay(Check):
    """Delays fills by one bar to check sensitivity to execution timing."""

    name = "delay"
    question = "Sensitivity to a 1-bar fill delay"
    suite = "stress"

    def run(self, lab: Lab) -> Finding:
        if not lab.supports_replay:
            return Finding(Status.SKIP, "Requires bar-replay target; skipped for static trade/return logs.")
        late, base = lab.run([Run(latency_ms=1)])[0], lab.base
        if (
            lab.target is not None
            and base.trades > 0
            and np.allclose(late.returns, base.returns, rtol=1e-12, atol=1e-12)
        ):
            return Finding(
                Status.WARN,
                "Target returned identical results with 1-bar fill delay; verify that it applies run.latency_ms.",
                {"retained_ratio": 1.0, "delayed_return": late.growth - 1, "delayed_score": lab.score(late)},
            )
        base_score = lab.score(base)
        late_score = lab.score(late)
        retained = late_score / base_score if base_score > 0 else 0.0
        return Finding(
            grade(retained >= 0.6, retained >= 0.3),
            f"With a 1-bar fill delay: return changes from {base.growth - 1:+.1%} to {late.growth - 1:+.1%} "
            f"({retained:.0%} of {lab.objective_name} kept).",
            {"retained_ratio": retained, "delayed_return": late.growth - 1, "delayed_score": late_score},
        )


class Noise(Check):
    """Adds small random OHLC noise to check sensitivity to feed differences."""

    name = "noise"
    question = "Sensitivity to price noise"
    suite = "stress"
    runs = 30
    size = 0.1  # fraction of median bar range

    def run(self, lab: Lab) -> Finding:
        if not lab.supports_replay:
            return Finding(Status.SKIP, "Requires bar-replay target; skipped for static trade/return logs.")
        base_score = lab.score(lab.base)
        found = [
            lab.score(o) for o in lab.run([Run(noise=(lab.seed + i, self.size)) for i in range(self.runs)])
        ]
        median_score = float(np.median(found))
        retained = median_score / base_score if base_score > 0 else 0.0
        return Finding(
            grade(retained >= 0.7, retained >= 0.4),
            f"With {self.size:.0%} bar-range OHLC noise ({self.runs} runs): median {lab.objective_name} "
            f"{median_score:.2f} vs. {base_score:.2f} ({retained:.0%} kept).",
            {"retained_ratio": retained, "median_score": median_score, "baseline_score": base_score},
            _histogram(found, base_score, f"Perturbed price distribution ({lab.objective_name})", "baseline"),
        )


class RegimeStress(Check):
    """Runs synthetic flash-crash, volatility-shock, and liquidity-drought scenarios."""

    name = "regime_stress"
    question = "Crash, volatility, and drought stress"
    suite = "stress"
    max_drawdown = 0.40

    def run(self, lab: Lab) -> Finding:
        if not lab.supports_replay:
            return Finding(Status.SKIP, "Requires bar-replay target; skipped for static trade/return logs.")
        scenarios = ("flash_crash", "volatility_shock", "liquidity_drought")
        outcomes = lab.run([Run(stress=name) for name in scenarios])
        dds = {name: o.drawdown for name, o in zip(scenarios, outcomes, strict=True)}
        rets = {name: o.growth - 1.0 for name, o in zip(scenarios, outcomes, strict=True)}
        worst_name = max(dds, key=dds.__getitem__)
        worst_dd = dds[worst_name]
        status = grade(worst_dd <= self.max_drawdown, worst_dd <= self.max_drawdown * 1.4)
        note = ""
        if (
            lab.target is not None
            and lab.base.trades > 0
            and np.allclose(outcomes[2].returns, lab.base.returns, rtol=1e-12, atol=1e-12)
        ):
            if status is Status.PASS:
                status = Status.WARN
            note = " Liquidity drought had no effect (target does not use bar volume)."
        return Finding(
            status,
            f"Worst synthetic stress drawdown: {worst_dd:.1%} ({worst_name.replace('_', ' ')}). "
            f"Returns: flash crash {rets['flash_crash']:+.1%}, vol shock {rets['volatility_shock']:+.1%}, "
            f"liquidity drought {rets['liquidity_drought']:+.1%}.{note}",
            {
                "worst_stress_drawdown": worst_dd,
                "flash_crash_dd": dds["flash_crash"],
                "volatility_shock_dd": dds["volatility_shock"],
                "liquidity_drought_dd": dds["liquidity_drought"],
            },
            {
                "kind": "bars",
                "title": "Max drawdown under synthetic stress regimes (%)",
                "labels": ["Flash Crash", "Vol Shock", "Liq Drought"],
                "values": [100 * dds[s] for s in scenarios],
                "mark": 100 * lab.base.drawdown,
            },
        )


def _market_returns(lab: Lab) -> np.ndarray:
    """Equal-weight buy-and-hold bar returns across all symbols."""
    index = {int(t): i for i, t in enumerate(lab.times)}
    total, count = np.zeros(len(index)), np.zeros(len(index))
    last: dict[str, float] = {}
    for bar in lab.bars:
        i = index[bar.timestamp_ms]
        total[i] += bar.close / last.get(bar.symbol, bar.open) - 1
        count[i] += 1
        last[bar.symbol] = bar.close
    return total / np.maximum(count, 1)


def _rolling(values: np.ndarray, window: int) -> tuple[np.ndarray, np.ndarray]:
    sums = np.cumsum(np.concatenate([[0.0], values]))
    squares = np.cumsum(np.concatenate([[0.0], values**2]))
    end = np.arange(1, len(values) + 1)
    begin = np.maximum(0, end - window)
    size = end - begin
    total = sums[end] - sums[begin]
    return total, np.sqrt(np.maximum(0.0, (squares[end] - squares[begin]) / size - (total / size) ** 2))


def _histogram(values: Any, mark: float, title: str, label: str = "observed") -> dict[str, Any]:
    finite = [v for v in values if math.isfinite(v)]
    counts, edges = np.histogram(finite, bins=30) if finite else (np.zeros(0), np.zeros(0))
    return {
        "kind": "histogram",
        "title": title,
        "counts": counts.tolist(),
        "edges": edges.tolist(),
        "mark": mark,
        "mark_label": label,
    }


def _thin(values: np.ndarray, most: int = 400) -> list[float]:
    step = max(1, len(values) // most)
    return [round(float(v), 5) for v in values[::step]]


CHECKS: dict[str, type[Check]] = named(
    [
        Sample,
        Lookahead,
        Permutation,
        SelectionBias,
        DataSnooping,
        Overfitting,
        SignalAblation,
        WalkForward,
        Sensitivity,
        MonteCarlo,
        Bootstrap,
        Consistency,
        Concentration,
        Benchmark,
        Costs,
        Delay,
        Noise,
        RegimeStress,
    ]
)

SUITES: dict[str, tuple[str, ...]] = {
    "validity": (
        "sample",
        "lookahead",
        "permutation",
        "selection_bias",
        "data_snooping",
        "overfitting",
        "signal_ablation",
    ),
    "landscape": ("walk_forward", "sensitivity"),
    "risk": ("monte_carlo", "bootstrap", "consistency", "concentration", "benchmark"),
    "stress": ("costs", "delay", "noise", "regime_stress"),
}


def find_check(spec: str) -> type[Check]:
    return find("check", Check, spec, CHECKS)
