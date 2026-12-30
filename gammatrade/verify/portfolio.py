"""Portfolio weighting, correlation stress, and Benjamini-Hochberg FDR control."""

from __future__ import annotations

import html
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from gammatrade.backtest.metrics import YEAR_MS
from gammatrade.backtest.runner import backtest
from gammatrade.core.models import Bar, CostConfig, DataEvent, InstrumentSpec, RiskConfig, to_datetime
from gammatrade.strategy import Strategy, load_strategy
from gammatrade.verify.lab import drawdown, sharpe


def _regularize_cov(cov: np.ndarray) -> np.ndarray:
    n = cov.shape[0]
    scale = max(float(np.trace(cov)) / max(n, 1), 1e-30)
    return cov + np.eye(n) * (scale * 1e-10)


def solve_min_variance(cov: np.ndarray, max_iter: int = 1000) -> np.ndarray:
    """Long-only minimum-variance weights (sum(w) = 1, w >= 0).

    Strategies with zero variance (e.g., never traded) receive zero weight when active strategies exist.
    """
    n = len(cov)
    if n == 0:
        return np.zeros(0, dtype=float)
    active = np.flatnonzero(np.diag(cov) > 1e-18)
    if len(active) == 0:
        return np.full(n, 1.0 / n)
    if len(active) < n:
        sub = cov[np.ix_(active, active)]
        w = np.zeros(n, dtype=float)
        w[active] = solve_max_sharpe(np.ones(len(active), dtype=float), sub, max_iter=max_iter)
        return w
    return solve_max_sharpe(np.ones(n, dtype=float), cov, max_iter=max_iter)


def _project_positive_hyperplane(z: np.ndarray, mu: np.ndarray) -> np.ndarray:
    """Euclidean projection of ``z`` onto ``{y >= 0 : mu @ y == 1}`` (requires ``max(mu) > 0``)."""

    def eval_dot(lam: float) -> float:
        return float(np.dot(mu, np.maximum(0.0, z + lam * mu)))

    lo, hi = -1.0, 1.0
    while eval_dot(lo) > 1.0:
        lo *= 2.0
    while eval_dot(hi) < 1.0:
        hi *= 2.0
    for _ in range(80):
        mid = 0.5 * (lo + hi)
        if eval_dot(mid) < 1.0:
            lo = mid
        else:
            hi = mid
    y = np.maximum(0.0, z + 0.5 * (lo + hi) * mu)
    denom = float(np.dot(mu, y))
    if denom > 0.0:
        y /= denom
    return y


def solve_max_sharpe(mean_returns: np.ndarray, cov: np.ndarray, max_iter: int = 1000) -> np.ndarray:
    """Long-only weights maximizing Sharpe ratio via the Charnes-Cooper convex QP."""
    n = len(mean_returns)
    reg = _regularize_cov(cov)
    max_mu = float(np.max(mean_returns))
    if max_mu <= 0.0:
        return solve_min_variance(reg)

    # Scale mu and cov so step sizes and tolerances are invariant to return magnitude.
    mu = mean_returns / max_mu
    cov_scale = max(float(np.trace(reg)) / n, 1e-30)
    sigma = reg / cov_scale

    # Start at the highest-Sharpe single positive-mean asset.
    def _sharpe(weights: np.ndarray) -> float:
        v = max(1e-24, float(weights @ reg @ weights))
        return float(weights @ mean_returns) / math.sqrt(v)

    best_w = np.zeros(n)
    best_sr = -math.inf
    best_idx = int(np.argmax(mu))
    for i in range(n):
        if mean_returns[i] > 0.0:
            e = np.zeros(n)
            e[i] = 1.0
            sr_i = _sharpe(e)
            if sr_i > best_sr:
                best_sr = sr_i
                best_w = e
                best_idx = i

    # Minimize y^T sigma y subject to y >= 0, mu^T y == 1 (strictly convex QP).
    y = np.zeros(n)
    y[best_idx] = 1.0 / mu[best_idx]
    eig_max = float(np.max(np.linalg.eigvalsh(sigma)))
    step = 1.0 / max(2.0 * eig_max, 1e-8)

    u = y.copy()
    t = 1.0
    prev_obj = float(y @ sigma @ y)
    for _ in range(max_iter):
        grad = 2.0 * (sigma @ u)
        y_next = _project_positive_hyperplane(u - step * grad, mu)
        obj = float(y_next @ sigma @ y_next)
        if obj > prev_obj + 1e-14:
            # Adaptive FISTA restart on non-monotone step
            y_next = _project_positive_hyperplane(y - step * (2.0 * (sigma @ y)), mu)
            obj = float(y_next @ sigma @ y_next)
            u = y_next.copy()
            t = 1.0
        else:
            t_next = 0.5 * (1.0 + math.sqrt(1.0 + 4.0 * t * t))
            u = y_next + ((t - 1.0) / t_next) * (y_next - y)
            t = t_next
        diff = float(np.max(np.abs(y_next - y)))
        y = y_next
        prev_obj = obj
        if diff < 1e-11:
            break

    total = float(np.sum(y))
    if total > 0.0:
        cand = y / total
        if _sharpe(cand) >= best_sr:
            best_w = cand
    return best_w


def solve_inverse_vol(cov: np.ndarray) -> np.ndarray:
    n = len(cov)
    if n == 0:
        return np.zeros(0, dtype=float)
    active = np.flatnonzero(np.diag(cov) > 1e-18)
    if len(active) == 0:
        return np.full(n, 1.0 / n)
    w = np.zeros(n, dtype=float)
    vols = np.sqrt(np.diag(cov)[active])
    inv = 1.0 / vols
    w[active] = inv / float(np.sum(inv))
    return w


ALLOCATORS = ("equal_weight", "inverse_vol", "min_variance", "max_sharpe")


def benjamini_hochberg(p_values: Sequence[float], alpha: float = 0.05) -> list[tuple[float, bool]]:
    """Benjamini-Hochberg adjusted q-values and reject flags at level ``alpha``."""
    m = len(p_values)
    if m == 0:
        return []
    order = sorted(range(m), key=lambda i: p_values[i])
    adjusted = [0.0] * m
    running_min = 1.0
    for rank_idx in range(m - 1, -1, -1):
        orig = order[rank_idx]
        rank = rank_idx + 1
        val = min(running_min, p_values[orig] * m / rank)
        running_min = min(1.0, val)
        adjusted[orig] = running_min
    return [(adj, adj <= alpha) for adj in adjusted]


@dataclass(frozen=True)
class PortfolioReport:
    """Weights, correlation matrix, and stressed risk stats for a multi-strategy portfolio."""

    allocator: str
    strategies: list[str]
    weights: dict[str, float]
    correlation_matrix: dict[str, dict[str, float]]
    avg_pairwise_correlation: float
    diversification_ratio: float
    annual_return: float
    annual_volatility: float
    sharpe: float
    max_drawdown: float
    stressed_volatility: float
    stressed_sharpe: float
    stress_corr: float
    risk_of_ruin: float
    var_95: float
    cvar_95: float
    p95_drawdown: float
    equity_curve: tuple[float, ...] = ()
    symbols: list[str] = field(default_factory=list)
    start_ms: int = 0
    end_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "allocator": self.allocator,
            "strategies": self.strategies,
            "symbols": self.symbols,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "weights": self.weights,
            "correlation_matrix": self.correlation_matrix,
            "avg_pairwise_correlation": self.avg_pairwise_correlation,
            "diversification_ratio": self.diversification_ratio,
            "annual_return": self.annual_return,
            "annual_volatility": self.annual_volatility,
            "sharpe": self.sharpe,
            "max_drawdown": self.max_drawdown,
            "stress_corr": self.stress_corr,
            "stressed_volatility": self.stressed_volatility,
            "stressed_sharpe": self.stressed_sharpe,
            "risk_of_ruin": self.risk_of_ruin,
            "var_95": self.var_95,
            "cvar_95": self.cvar_95,
            "p95_drawdown": self.p95_drawdown,
        }

    def save(self, path: str | Path) -> Path:
        """Write an offline HTML portfolio report."""
        out_path = Path(path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(_render_portfolio_html(self), encoding="utf-8")
        return out_path


class PortfolioLab:
    """Runs several strategies on the same bars and computes portfolio weights and correlation stress."""

    def __init__(
        self,
        strategies: Mapping[str, Strategy | type[Strategy] | str] | Sequence[str],
        bars: Sequence[Bar],
        *,
        costs: CostConfig | None = None,
        risk: RiskConfig | None = None,
        events: Sequence[DataEvent] = (),
        instruments: Mapping[str, InstrumentSpec] | Sequence[InstrumentSpec] | None = None,
        seed: int = 1,
    ) -> None:
        if not bars:
            raise ValueError("PortfolioLab requires a non-empty sequence of bars")
        if isinstance(strategies, Mapping):
            self.strategies: dict[str, Strategy | type[Strategy] | str] = dict(strategies)
        else:
            self.strategies = {spec: spec for spec in strategies}
        if len(self.strategies) < 2:
            raise ValueError("PortfolioLab requires at least 2 strategies")
        self.bars = bars
        self.costs = costs or CostConfig()
        self.risk = risk or RiskConfig()
        self.events = events
        self.instruments = instruments
        self.seed = seed
        self._returns_matrix: np.ndarray | None = None
        self._names: list[str] = []
        self._bars_per_year: float = 252.0

    def _compute_matrix(self) -> tuple[list[str], np.ndarray, float]:
        if self._returns_matrix is not None:
            return self._names, self._returns_matrix, self._bars_per_year
        names: list[str] = []
        cols: list[np.ndarray] = []
        times: list[int] = []
        for label, spec in self.strategies.items():
            strat = (
                load_strategy(spec) if isinstance(spec, str) else (spec() if isinstance(spec, type) else spec)
            )
            res = backtest(
                strat,
                self.bars,
                costs=self.costs,
                risk=self.risk,
                events=self.events,
                keep_indicators=False,
                instruments=self.instruments,
            )
            eq = np.array([res.portfolio.initial_cash, *res.equity], dtype=float)
            before = np.where(eq[:-1] > 0, eq[:-1], 1.0)
            rets = np.maximum(np.where(eq[:-1] > 0, np.diff(eq) / before, 0.0), -1.0)
            names.append(label)
            cols.append(rets)
            times = res.timestamps_ms
        mat = np.column_stack(cols)
        span = (times[-1] - times[0]) if len(times) >= 2 else 0
        bpy = (len(times) - 1) * YEAR_MS / span if span > 0 else 252.0
        self._names, self._returns_matrix, self._bars_per_year = names, mat, bpy
        return names, mat, bpy

    def evaluate(
        self,
        allocator: str = "min_variance",
        *,
        stress_corr: float = 0.85,
        mc_paths: int = 1000,
        ruin_drawdown: float = 0.40,
    ) -> PortfolioReport:
        """Compute optimal weights, diversification metrics, Monte Carlo tail risk, and correlation stress."""
        if allocator not in ALLOCATORS:
            raise ValueError(f"Unknown allocator {allocator!r}. Choose from: {', '.join(ALLOCATORS)}")
        names, mat, bpy = self._compute_matrix()
        n = len(names)
        means = np.mean(mat, axis=0)
        cov = np.cov(mat, rowvar=False, ddof=1)
        if cov.ndim == 0:
            cov = np.array([[float(cov)]])
        raw_stds = np.sqrt(np.maximum(np.diag(cov), 0.0))
        safe_stds = np.where(raw_stds > 1e-12, raw_stds, 1.0)
        corr = np.clip(cov / np.outer(safe_stds, safe_stds), -1.0, 1.0)
        for i in range(n):
            if raw_stds[i] <= 1e-12:
                corr[i, :] = 0.0
                corr[:, i] = 0.0
        np.fill_diagonal(corr, 1.0)

        if allocator == "equal_weight":
            w = np.full(n, 1.0 / n)
        elif allocator == "inverse_vol":
            w = solve_inverse_vol(cov)
        elif allocator == "min_variance":
            w = solve_min_variance(cov)
        else:
            w = solve_max_sharpe(means, cov)

        port_rets = mat @ w
        ann_ret = float(np.mean(port_rets)) * bpy
        port_std = float(np.std(port_rets, ddof=1))
        ann_vol = port_std * math.sqrt(bpy)
        port_sr = sharpe(port_rets) * math.sqrt(bpy)
        mdd = drawdown(np.cumprod(1.0 + port_rets))

        weighted_vol = float(w @ raw_stds)
        div_ratio = (weighted_vol / port_std) if port_std > 1e-12 else 1.0
        off_diag = corr[~np.eye(n, dtype=bool)]
        avg_corr = float(np.mean(off_diag)) if len(off_diag) else 0.0

        # Tail-correlation stress: push off-diagonal correlations up to stress_corr
        stressed_corr = np.maximum(corr, stress_corr)
        np.fill_diagonal(stressed_corr, 1.0)
        stressed_cov = stressed_corr * np.outer(raw_stds, raw_stds)
        stressed_vol = math.sqrt(max(0.0, float(w @ stressed_cov @ w))) * math.sqrt(bpy)
        stressed_sr = ann_ret / stressed_vol if stressed_vol > 1e-12 else 0.0

        # Joint stationary block bootstrap on portfolio returns
        t_len = len(port_rets)
        block = max(5.0, 2.0 * t_len ** (1.0 / 3.0))
        rng = np.random.default_rng(self.seed + 31337)
        ends = np.empty(mc_paths)
        dds = np.empty(mc_paths)
        for i in range(mc_paths):
            new = rng.random(t_len) < 1.0 / block
            new[0] = True
            begins = np.flatnonzero(new)
            starts = rng.integers(0, t_len, len(begins))
            which = np.cumsum(new) - 1
            sample = port_rets[(starts[which] + np.arange(t_len) - begins[which]) % t_len]
            path = np.cumprod(1.0 + sample)
            ends[i] = path[-1] - 1.0
            dds[i] = drawdown(path)

        ror = float(np.mean(dds >= ruin_drawdown))
        p5 = float(np.percentile(ends, 5))
        tail = ends[ends <= p5]
        cvar_95 = float(-np.mean(tail)) if len(tail) else -p5

        curve = np.cumprod(1.0 + port_rets)
        step = max(1, len(curve) // 400)
        thinned = tuple(round(float(v), 6) for v in curve[::step])
        corr_dict = {names[i]: {names[j]: round(float(corr[i, j]), 4) for j in range(n)} for i in range(n)}
        symbols = sorted({b.symbol for b in self.bars})
        start_ms = min(b.timestamp_ms for b in self.bars)
        end_ms = max(b.timestamp_ms for b in self.bars)
        return PortfolioReport(
            allocator=allocator,
            strategies=names,
            weights={names[i]: round(float(w[i]), 6) for i in range(n)},
            correlation_matrix=corr_dict,
            avg_pairwise_correlation=avg_corr,
            diversification_ratio=div_ratio,
            annual_return=ann_ret,
            annual_volatility=ann_vol,
            sharpe=port_sr,
            max_drawdown=mdd,
            stressed_volatility=stressed_vol,
            stressed_sharpe=stressed_sr,
            stress_corr=stress_corr,
            risk_of_ruin=ror,
            var_95=-p5,
            cvar_95=cvar_95,
            p95_drawdown=float(np.percentile(dds, 95)),
            equity_curve=thinned,
            symbols=symbols,
            start_ms=start_ms,
            end_ms=end_ms,
        )


def _render_portfolio_html(rep: PortfolioReport) -> str:
    svg = ""
    if len(rep.equity_curve) >= 2:
        vals = rep.equity_curve
        lo, hi = min(vals), max(vals)
        span = max(hi - lo, 1e-9)
        w, h = 840.0, 230.0
        left, right, top, bottom = 58.0, 16.0, 14.0, 28.0
        plot_w = w - left - right
        plot_h = h - top - bottom
        grid_lines = []
        for k in range(5):
            v = lo + span * k / 4.0
            y = top + plot_h * (1.0 - k / 4.0)
            grid_lines.append(
                f'<line x1="{left}" x2="{w - right}" y1="{y:.1f}" y2="{y:.1f}" '
                f'stroke="var(--grid)" stroke-dasharray="2,2"/>'
                f'<line x1="{left - 4}" x2="{left}" y1="{y:.1f}" y2="{y:.1f}" stroke="var(--spine)"/>'
                f'<text x="{left - 7}" y="{y + 3.5:.1f}" text-anchor="end">{v:.2f}x</text>'
            )
        pts = " ".join(
            f"{left + plot_w * i / (len(vals) - 1):.1f},{top + plot_h * (1.0 - (v - lo) / span):.1f}"
            for i, v in enumerate(vals)
        )
        svg = (
            f'<figure><svg viewBox="0 0 {int(w)} {int(h)}" role="img" aria-label="Portfolio Equity Curve">'
            + "".join(grid_lines)
            + f'<rect x="{left}" y="{top}" width="{plot_w:.1f}" height="{plot_h:.1f}" '
            f'fill="none" stroke="var(--spine)" stroke-width="1"/>'
            f'<polyline fill="none" stroke="var(--blue)" stroke-width="1.8" points="{pts}"/></svg>'
            f"<figcaption>Figure 1: Combined portfolio equity curve ({html.escape(rep.allocator)}).</figcaption></figure>"
        )

    weight_rows = "".join(
        f"<tr><td>{html.escape(name)}</td><td>{100 * wt:.2f}%</td>"
        f'<td><div style="background:var(--blue);height:9px;width:{max(1.0, 100 * wt):.1f}%;"></div></td></tr>'
        for name, wt in rep.weights.items()
    )

    headers = "".join(f"<th>{html.escape(s)}</th>" for s in rep.strategies)
    corr_rows = ""
    for row_s in rep.strategies:
        cells = ""
        for col_s in rep.strategies:
            v = rep.correlation_matrix[row_s][col_s]
            alpha = min(0.40, abs(v) * 0.36)
            bg = f"rgba(214,39,40,{alpha:.2f})" if v > 0 else f"rgba(31,119,180,{alpha:.2f})"
            cells += f'<td style="background:{bg};text-align:center;">{v:+.2f}</td>'
        corr_rows += f"<tr><th>{html.escape(row_s)}</th>{cells}</tr>"

    meta_parts: list[str] = []
    if rep.symbols:
        meta_parts.append(", ".join(rep.symbols))
    if rep.start_ms and rep.end_ms:
        first = to_datetime(rep.start_ms).strftime("%Y-%m-%d")
        last = to_datetime(rep.end_ms).strftime("%Y-%m-%d")
        meta_parts.append(f"{first} to {last} (UTC)")
    meta_parts.append(f"Allocator: {rep.allocator}")
    meta_parts.append(f"{len(rep.strategies)} strategies")
    subtitle = " | ".join(meta_parts)

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>GammaTrade PortfolioLab Report ({html.escape(rep.allocator)})</title>
<style>
:root {{
  color-scheme: light;
  --bg: #ffffff;
  --text: #111111;
  --muted: #555555;
  --spine: #222222;
  --grid: #e5e5e5;
  --rule: #cccccc;
  --blue: #1f77b4;
}}
@media (prefers-color-scheme: dark) {{
  :root {{
    color-scheme: dark;
    --bg: #141414;
    --text: #eaeaea;
    --muted: #a3a3a3;
    --spine: #bdbdbd;
    --grid: #2b2b2b;
    --rule: #383838;
    --blue: #5aa9e6;
  }}
}}
* {{ box-sizing: border-box; }}
body {{
  margin: 0;
  background: var(--bg);
  color: var(--text);
  font: 15px/1.6 "Latin Modern Roman", "Computer Modern", "STIX Two Text", Georgia, "Times New Roman", serif;
}}
main {{ max-width: 900px; margin: 0 auto; padding: 36px 28px 64px; }}
header {{ text-align: center; padding-bottom: 14px; border-bottom: 1px solid var(--spine); margin-bottom: 24px; }}
h1 {{ font-size: 24px; font-weight: 500; margin: 0 0 4px; }}
h2 {{ font-size: 16px; font-weight: 600; margin: 0 0 8px; }}
.muted {{ color: var(--muted); font-size: 13px; }}
section {{ margin-top: 28px; }}
figure {{ margin: 0; }}
figcaption {{ margin-top: 6px; font-size: 12.5px; color: var(--muted); text-align: center; font-style: italic; }}
svg {{ display: block; width: 100%; height: auto; background: var(--bg); }}
svg text {{ fill: var(--text); font-size: 10.5px; font-family: "Latin Modern Roman", Georgia, serif; }}
table {{
  width: 100%;
  border-collapse: collapse;
  font-size: 13px;
  font-variant-numeric: tabular-nums;
  border-top: 1.5px solid var(--spine);
  border-bottom: 1.5px solid var(--spine);
}}
th, td {{ padding: 4px 8px; text-align: right; }}
th {{ font-weight: 600; color: var(--text); border-bottom: 0.8px solid var(--spine); }}
td {{ font-family: "Latin Modern Mono", ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12px; }}
th:first-child, td:first-child {{ text-align: left; font-family: inherit; font-size: 13px; }}
table.nums th:first-child, table.nums td:first-child {{ text-align: right; }}
table.nums td:first-child {{ font-family: "Latin Modern Mono", ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12px; }}
</style>
</head>
<body>
<main>
  <header>
    <h1>GammaTrade PortfolioLab Report</h1>
    <div class="muted">{html.escape(subtitle)}</div>
  </header>
  <section>
    <h2>1 &nbsp; Summary</h2>
    <table class="nums">
      <thead><tr><th>Annual Return</th><th>Volatility</th><th>Sharpe</th><th>Max Drawdown</th><th>Div. Ratio</th><th>Stressed Sharpe (r={rep.stress_corr:.2f})</th><th>95% VaR / CVaR</th><th>Risk of Ruin</th></tr></thead>
      <tbody><tr>
        <td>{100 * rep.annual_return:+.2f}%</td>
        <td>{100 * rep.annual_volatility:.2f}%</td>
        <td>{rep.sharpe:.2f}</td>
        <td>{100 * rep.max_drawdown:.2f}%</td>
        <td>{rep.diversification_ratio:.2f}</td>
        <td>{rep.stressed_sharpe:.2f}</td>
        <td>{100 * rep.var_95:.1f}% / {100 * rep.cvar_95:.1f}%</td>
        <td>{100 * rep.risk_of_ruin:.2f}%</td>
      </tr></tbody>
    </table>
  </section>
  <section><h2>2 &nbsp; Portfolio Equity Curve</h2>{svg}</section>
  <section><h2>3 &nbsp; Allocation Weights</h2>
    <table><thead><tr><th>Strategy</th><th>Weight</th><th>Share</th></tr></thead><tbody>{weight_rows}</tbody></table>
  </section>
  <section><h2>4 &nbsp; Pairwise Return Correlation Matrix</h2>
    <table><thead><tr><th></th>{headers}</tr></thead><tbody>{corr_rows}</tbody></table>
  </section>
</main>
</body>
</html>
"""
