"""Runs a verification target across perturbed data, parameters, and execution settings."""

from __future__ import annotations

import dataclasses
import itertools
import math
import multiprocessing
import os
import random
from collections.abc import Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from functools import cached_property
from typing import Any

import numpy as np

from gammatrade.backtest.metrics import YEAR_MS
from gammatrade.backtest.optimize import _importable
from gammatrade.backtest.runner import BacktestResult, SimulatedBroker, backtest
from gammatrade.core.models import Bar, CostConfig, DataEvent, InstrumentSpec, RiskConfig
from gammatrade.strategy import Strategy, find_strategy
from gammatrade.verify.objectives import ObjectiveFn, bar_sharpe, resolve_objective
from gammatrade.verify.target import VerificationTarget


@dataclass(frozen=True)
class Run:
    """Settings for one AlphaVerify run."""

    params: tuple[tuple[str, Any], ...] | None = None
    shuffle: int | None = None  # seed for OHLC bar permutation
    noise: tuple[int, float] | None = None  # (seed, fraction of median bar range)
    start_ms: int = 0
    end_ms: int = 0  # truncate bars/events after this timestamp
    cost_factor: float = 1.0
    latency_ms: int = 0
    drop_events: bool = False  # O-Adapter price-only ablation
    shuffle_events: int | None = None  # seed for timestamp-permuted O-Adapter events
    stress: str | None = None  # "flash_crash" | "volatility_shock" | "liquidity_drought"


@dataclass(frozen=True)
class Outcome:
    """Result of one run from a verification target."""

    returns: np.ndarray  # period returns aligned to timestamps
    trades: int
    refused: bool = False  # True if the target rejected the parameter combination
    trade_pnls: tuple[float, ...] = ()  # closed-trade PnLs in account currency
    initial_cash: float = 100_000.0

    @property
    def growth(self) -> float:
        """Ending equity divided by starting equity."""
        return float(np.prod(1.0 + self.returns)) if len(self.returns) else 1.0

    @property
    def sharpe(self) -> float:
        """Per-bar Sharpe ratio (not annualized)."""
        return sharpe(self.returns)

    @property
    def drawdown(self) -> float:
        """Worst peak-to-trough drop as a positive fraction."""
        return drawdown(np.cumprod(1.0 + self.returns))


def sharpe(returns: np.ndarray) -> float:
    return bar_sharpe(returns)


def drawdown(equity: np.ndarray) -> float:
    if not len(equity):
        return 0.0
    peaks = np.maximum.accumulate(np.concatenate([[1.0], equity]))[1:]
    return float(np.max(1.0 - equity / peaks))


@dataclass
class Lab:
    """Runs a strategy or external target across AlphaVerify checks."""

    strategy: str | type[Strategy] | None = None
    bars: Sequence[Bar] = ()
    params: dict[str, Any] = field(default_factory=dict)
    grid: dict[str, list[Any]] = field(default_factory=dict)
    costs: CostConfig = field(default_factory=CostConfig)
    risk: RiskConfig = field(default_factory=RiskConfig)
    events: Sequence[DataEvent] = ()
    instruments: Mapping[str, InstrumentSpec] | Sequence[InstrumentSpec] = ()
    tried: int = 0  # number of previously evaluated variants if no grid is provided
    seed: int = 1
    workers: int | None = None
    objective: str | ObjectiveFn = "sharpe"
    target: VerificationTarget | None = None
    _pool: ProcessPoolExecutor | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        self._objective_name, self._objective_fn = resolve_objective(self.objective)
        if self.target is not None:
            self.bars = self.target.bars
            return
        if self.strategy is None:
            raise ValueError("Lab requires either `strategy` + `bars` or a `target`")
        if not self.bars:
            raise ValueError("Lab requires a non-empty sequence of bars")
        unknown = set(self.grid) - set(self.kind.parameters())
        if unknown:
            raise ValueError(f"Unknown strategy parameter(s) in grid: {', '.join(sorted(unknown))}")

    @classmethod
    def from_target(
        cls,
        target: VerificationTarget,
        *,
        grid: dict[str, list[Any]] | None = None,
        tried: int = 0,
        seed: int = 1,
        objective: str | ObjectiveFn = "sharpe",
    ) -> Lab:
        """Build a Lab from any external target (callable, trade log, or return series)."""
        return cls(
            strategy=None,
            bars=target.bars,
            params=dict(target.params),
            grid=dict(grid or {}),
            tried=tried,
            seed=seed,
            workers=1,
            objective=objective,
            target=target,
        )

    def __enter__(self) -> Lab:
        return self

    def __exit__(self, *_: object) -> None:
        if self._pool:
            self._pool.shutdown(cancel_futures=True)
            self._pool = None
        if self.target is not None:
            self.target.close()

    @property
    def objective_name(self) -> str:
        return self._objective_name

    @property
    def supports_replay(self) -> bool:
        return self.target.supports_replay if self.target is not None else True

    @property
    def supports_params(self) -> bool:
        return self.target.supports_params if self.target is not None else True

    @property
    def strategy_name(self) -> str:
        if self.target is not None:
            return self.target.name
        return self.result.strategy

    @property
    def initial_cash(self) -> float:
        if self.target is not None:
            return self.target.initial_cash
        return self.costs.cash

    @cached_property
    def kind(self) -> type[Strategy]:
        if self.strategy is None:
            raise RuntimeError("External VerificationTarget has no GammaTrade Strategy class")
        return find_strategy(self.strategy) if isinstance(self.strategy, str) else self.strategy

    @cached_property
    def values(self) -> dict[str, Any]:
        """Strategy parameters after merging explicit overrides with defaults."""
        if self.target is not None:
            return dict(self.target.params)
        return self.kind(**self.params).values()

    @cached_property
    def result(self) -> BacktestResult:
        """Baseline backtest result (only for GammaTrade strategies)."""
        if self.target is not None:
            raise RuntimeError("Full BacktestResult is only available for GammaTrade strategy targets")
        return _backtest(self._settings, self.bars, self.events, Run())

    @cached_property
    def base(self) -> Outcome:
        """Baseline evaluation outcome."""
        if self.target is not None:
            return self.target.baseline()
        return _outcome(self.result)

    @property
    def trade_pnls(self) -> tuple[float, ...]:
        """Closed-trade PnLs from the baseline run."""
        return self.base.trade_pnls

    @cached_property
    def times(self) -> np.ndarray:
        """Sorted unique timestamps (epoch ms)."""
        if self.target is not None:
            return self.target.times
        return np.unique(np.fromiter((b.timestamp_ms for b in self.bars), np.int64, len(self.bars)))

    @property
    def symbols(self) -> list[str]:
        if self.target is not None:
            return list(self.target.symbols)
        return sorted({b.symbol for b in self.bars})

    @property
    def bars_per_year(self) -> float:
        if len(self.times) < 2:
            return 252.0
        span = int(self.times[-1] - self.times[0])
        return (len(self.times) - 1) * YEAR_MS / span if span > 0 else 252.0

    def annual(self, bar_sharpe_value: float) -> float:
        """Annualize a per-bar Sharpe ratio by sqrt(bars_per_year)."""
        return bar_sharpe_value * math.sqrt(self.bars_per_year)

    def score(self, outcome: Outcome) -> float:
        """Score ``outcome`` using the chosen objective."""
        if outcome.refused:
            return -math.inf
        value = self._objective_fn(outcome, self.bars_per_year)
        return -math.inf if math.isnan(value) else value

    @cached_property
    def _settings(self) -> _Settings:
        return _Settings(self.kind, self.params, self.costs, self.risk, self.instruments)

    def run(self, runs: Sequence[Run]) -> list[Outcome]:
        """Run a batch of scenarios (C++ thread pool for native plugins, else Python workers)."""
        if self.target is not None:
            return self.target.evaluate(runs)
        if self._can_use_native_batch(runs):
            # In parts, because the results of all runs together can be too large for the memory
            size = max(1, 32_000_000 // (len(self.times) + len(self.bars)))
            return [o for i in range(0, len(runs), size) for o in self._run_native_batch(runs[i : i + size])]
        workers = self.workers if self.workers is not None else max(1, (os.cpu_count() or 2) - 1)
        assert self.strategy is not None
        if not isinstance(self.strategy, str) and not _importable(self.strategy):
            workers = 1
        if workers <= 1 or len(runs) < 4:
            return [_try(self._settings, self.bars, self.events, run) for run in runs]
        if self._pool is None:
            data = (
                self.strategy,
                self.params,
                self.costs,
                self.risk,
                self.instruments,
                self.bars,
                self.events,
            )
            self._pool = ProcessPoolExecutor(
                workers,
                mp_context=multiprocessing.get_context("spawn"),
                initializer=_set_data,
                initargs=data,
            )
        return list(self._pool.map(_in_worker, runs, chunksize=max(1, len(runs) // (4 * workers))))

    def _can_use_native_batch(self, runs: Sequence[Run]) -> bool:
        from gammatrade.native import NativeStrategy

        if not runs or not issubclass(self.kind, NativeStrategy):
            return False
        if self.costs.model is not None or self.risk.rules or self.instruments:
            return False
        return all(r.stress is None and not r.drop_events and r.shuffle_events is None for r in runs)

    def _run_native_batch(self, runs: Sequence[Run]) -> list[Outcome]:
        from ctypes import byref, c_double

        from gammatrade.core import _native
        from gammatrade.core._native import lib
        from gammatrade.core.parts import bars_to_c, events_to_c

        n_runs = len(runs)
        max_rets = len(self.times)
        max_pnls = len(self.bars) + 64
        c_bars = bars_to_c(self.bars)
        c_events, keep_ev = events_to_c(self.events)

        ec = _native.EngineConfig(
            self.costs.cash,
            self.costs.slippage_bps,
            self.costs.commission_bps,
            self.costs.max_volume_share,
            self.costs.borrow_rate,
            self.costs.factor,
            self.costs.latency_ms,
            0,
            0,
        )
        rc = _native.RiskConfig(
            self.risk.max_order_size,
            self.risk.max_order_value,
            self.risk.max_position_value,
            self.risk.max_drawdown,
            self.risk.max_daily_loss,
            self.risk.max_leverage,
            self.risk.max_positions,
            self.risk.max_orders_per_second,
            int(self.risk.allow_short),
            self.risk.max_price_deviation_pct,
            self.risk.max_staleness_ms,
        )
        scenarios = (_native.BatchScenario * n_runs)()
        keep_params: list[Any] = [c_bars, keep_ev]
        for i, run in enumerate(runs):
            merged = {**self.params, **dict(run.params or ())}
            p_arr = (_native.Param * len(merged))()
            for j, (k, v) in enumerate(merged.items()):
                kb = k.encode()
                keep_params.append(kb)
                p_arr[j] = _native.Param(kb, float(v))
            keep_params.append(p_arr)
            scenarios[i] = _native.BatchScenario(
                p_arr if merged else None,
                len(merged),
                -1 if run.shuffle is None else int(run.shuffle),
                -1 if run.noise is None else int(run.noise[0]),
                0.0 if run.noise is None else float(run.noise[1]),
                int(run.start_ms),
                int(run.end_ms),
                float(run.cost_factor),
                int(run.latency_ms),
            )

        outcomes_c = (_native.BatchOutcome * n_runs)()
        ret_buf = (c_double * (n_runs * max_rets))()
        pnl_buf = (c_double * (n_runs * max_pnls))()
        workers = self.workers if self.workers is not None else 0
        done = lib.gt_batch_backtest(
            byref(self.kind._info),  # type: ignore[attr-defined]
            byref(ec),
            byref(rc),
            c_bars,
            len(self.bars),
            c_events,
            len(self.events),
            scenarios,
            n_runs,
            workers,
            outcomes_c,
            ret_buf,
            max_rets,
            pnl_buf,
            max_pnls,
        )
        del keep_params
        if done < 0:
            raise RuntimeError("Native C++ batch backtest failed")

        ret_arr = np.ctypeslib.as_array(ret_buf).reshape((n_runs, max_rets))
        pnl_arr = np.ctypeslib.as_array(pnl_buf).reshape((n_runs, max_pnls))
        results: list[Outcome] = []
        for i in range(n_runs):
            oc = outcomes_c[i]
            if oc.refused:
                results.append(Outcome(np.zeros(0), 0, refused=True, initial_cash=self.costs.cash))
            else:
                rets = ret_arr[i, : oc.return_count].copy()
                if oc.pnl_count < oc.trades:  # more than fit, which takes several trades in every bar
                    results.append(_try(self._settings, self.bars, self.events, runs[i]))
                    continue
                pnls = tuple(float(x) for x in pnl_arr[i, : oc.pnl_count])
                results.append(
                    Outcome(
                        returns=rets,
                        trades=int(oc.trades),
                        trade_pnls=pnls,
                        initial_cash=self.costs.cash,
                    )
                )
        return results

    def variants(self, most: int) -> list[dict[str, Any]]:
        """Parameter combinations from ``grid`` (sampled to ``most`` if larger), always including the active one."""
        found = self._combinations
        if len(found) > most:
            found = [self._chosen, *random.Random(self.seed).sample(found, most - 1)]
        return found

    @property
    def variant_count(self) -> int:
        return len(self._combinations)

    @cached_property
    def _combinations(self) -> list[dict[str, Any]]:
        if not self.grid:
            return [{}]
        found = [dict(zip(self.grid, v, strict=True)) for v in itertools.product(*self.grid.values())]
        return found if self._chosen in found else [self._chosen, *found]

    @property
    def _chosen(self) -> dict[str, Any]:
        return {name: self.values[name] for name in self.grid if name in self.values}


def with_params(params: Mapping[str, Any], **other: Any) -> Run:
    return Run(params=tuple(params.items()), **other)


@dataclass(frozen=True)
class _Settings:
    kind: type[Strategy]
    params: dict[str, Any]
    costs: CostConfig
    risk: RiskConfig
    instruments: Mapping[str, InstrumentSpec] | Sequence[InstrumentSpec] = ()


_data: tuple[_Settings, Sequence[Bar], Sequence[DataEvent]]


def _set_data(
    strategy: str | type[Strategy],
    params: dict[str, Any],
    costs: CostConfig,
    risk: RiskConfig,
    instruments: Mapping[str, InstrumentSpec] | Sequence[InstrumentSpec],
    bars: Sequence[Bar],
    events: Sequence[DataEvent],
) -> None:
    global _data
    kind = find_strategy(strategy) if isinstance(strategy, str) else strategy
    _data = _Settings(kind, params, costs, risk, instruments), bars, events


def _in_worker(run: Run) -> Outcome:
    return _try(*_data, run)


def _try(settings: _Settings, bars: Sequence[Bar], events: Sequence[DataEvent], run: Run) -> Outcome:
    if run.params is not None:
        try:
            strategy = settings.kind(**{**settings.params, **dict(run.params)})
            strategy.start(SimulatedBroker(strategy, CostConfig(), RiskConfig()))
        except ValueError:
            return Outcome(np.zeros(0), 0, refused=True, initial_cash=settings.costs.cash)
    return _outcome(_backtest(settings, bars, events, run))


def apply_stress(bars: Sequence[Bar], stress: str | None) -> Sequence[Bar]:
    """Apply a named synthetic stress scenario to bars."""
    if stress is None:
        return bars
    from gammatrade.verify.regimes import flash_crash, liquidity_drought, volatility_shock

    if stress == "flash_crash":
        return flash_crash(bars)
    if stress == "volatility_shock":
        return volatility_shock(bars)
    if stress == "liquidity_drought":
        return liquidity_drought(bars)
    return bars


def _backtest(
    settings: _Settings, bars: Sequence[Bar], events: Sequence[DataEvent], run: Run
) -> BacktestResult:
    earlier: Sequence[Bar] = ()
    if run.start_ms:
        earlier = [b for b in bars if b.timestamp_ms < run.start_ms]
    if run.start_ms or run.end_ms:
        end = run.end_ms or math.inf
        bars = [b for b in bars if run.start_ms <= b.timestamp_ms <= end]
        events = [e for e in events if e.timestamp_ms <= end]
    if run.drop_events:
        events = ()
    elif run.shuffle_events is not None and events:
        events = shuffle_events(events, run.shuffle_events)
    if run.stress is not None:
        bars = apply_stress(bars, run.stress)
    if run.shuffle is not None:
        bars = shuffle_bars(bars, run.shuffle)
    if run.noise is not None:
        bars = add_noise(bars, *run.noise)
    # Liquidity drought only restricts fills when volume participation or spread widens;
    # enforce a volume cap and widened slippage if the baseline left max_volume_share unlimited.
    drought_cap = (
        (settings.costs.max_volume_share or 0.05)
        if run.stress == "liquidity_drought"
        else settings.costs.max_volume_share
    )
    drought_factor = 2.0 if run.stress == "liquidity_drought" else 1.0
    costs = dataclasses.replace(
        settings.costs,
        factor=settings.costs.factor * run.cost_factor * drought_factor,
        latency_ms=settings.costs.latency_ms + run.latency_ms,
        max_volume_share=drought_cap,
    )
    return backtest(
        settings.kind(**{**settings.params, **dict(run.params or ())}),
        bars,
        costs=costs,
        risk=settings.risk,
        events=events,
        warm_up=earlier,
        keep_indicators=False,
        instruments=settings.instruments,
    )


def _outcome(result: BacktestResult) -> Outcome:
    equity = np.array([result.portfolio.initial_cash, *result.equity])
    before = np.where(equity[:-1] > 0, equity[:-1], 1.0)
    returns = np.where(equity[:-1] > 0, np.diff(equity) / before, 0.0)
    return Outcome(
        returns=np.maximum(returns, -1.0),
        trades=len(result.trades),
        trade_pnls=tuple(t.pnl for t in result.trades),
        initial_cash=result.portfolio.initial_cash,
    )


# Synthetic market transformations


def shuffle_bars(bars: Sequence[Bar], seed: int) -> list[Bar]:
    """Permute intrabar returns and overnight/inter-bar gaps independently (Timothy Masters).

    Preserves start/end price levels, marginal return distribution, volatility, and cross-asset
    contemporaneous correlation while destroying serial autocorrelation.
    """
    rng = np.random.default_rng(seed)
    times = np.unique(np.fromiter((b.timestamp_ms for b in bars), np.int64, len(bars)))
    inside, between = rng.random(len(times)), rng.random(len(times))
    by_symbol: dict[str, list[Bar]] = {}
    for bar in bars:
        by_symbol.setdefault(bar.symbol, []).append(bar)
    changed: list[Bar] = []
    for symbol, series in by_symbol.items():
        when = np.array([b.timestamp_ms for b in series])
        o, h, low, c = np.log([[b.open, b.high, b.low, b.close] for b in series]).T
        volume = np.array([b.volume for b in series])
        at = np.searchsorted(times, when[1:])
        moves, gaps = np.argsort(inside[at]), np.argsort(between[at])
        up, down, move = (h - o)[1:][moves], (low - o)[1:][moves], (c - o)[1:][moves]
        gap = (o[1:] - c[:-1])[gaps]
        close = c[0] + np.cumsum(gap + move)
        start = close - move
        prices = np.exp(np.column_stack([start, start + up, start + down, close]))
        changed.append(series[0])
        for ts, (a, b, d, e), v in zip(when[1:], prices.tolist(), volume[1:][moves].tolist(), strict=True):
            changed.append(Bar(symbol, int(ts), a, max(a, b, e), min(a, d, e), e, v))
    return sorted(changed, key=lambda b: b.timestamp_ms)


def add_noise(bars: Sequence[Bar], seed: int, size: float) -> list[Bar]:
    """Perturb OHLC prices with clipped Gaussian noise scaled to each symbol's median bar range."""
    rng = np.random.default_rng(seed)
    ranges: dict[str, list[float]] = {}
    for bar in bars:
        ranges.setdefault(bar.symbol, []).append((bar.high - bar.low) / bar.close)
    usual = {symbol: float(np.median(values)) for symbol, values in ranges.items()}
    out = []
    for bar, change in zip(bars, rng.normal(0.0, size, (len(bars), 4)).tolist(), strict=True):
        by = [1 + usual[bar.symbol] * max(-4.0, min(4.0, c)) for c in change]
        o, h, low, c = (p * f for p, f in zip((bar.open, bar.high, bar.low, bar.close), by, strict=True))
        out.append(Bar(bar.symbol, bar.timestamp_ms, o, max(o, h, low, c), min(o, h, low, c), c, bar.volume))
    return out


def shuffle_events(events: Sequence[DataEvent], seed: int) -> list[DataEvent]:
    """Permute O-Adapter event payloads within each source across its timestamps."""
    if len(events) <= 1:
        return list(events)
    rng = np.random.default_rng(seed)
    by_source: dict[str, list[DataEvent]] = {}
    for ev in sorted(events, key=lambda e: e.timestamp_ms):
        by_source.setdefault(ev.source, []).append(ev)
    out: list[DataEvent] = []
    for source, group in by_source.items():
        if len(group) <= 1:
            out.extend(group)
            continue
        perm = rng.permutation(len(group))
        for i, ev in enumerate(group):
            out.append(DataEvent(source, ev.timestamp_ms, group[int(perm[i])].values))
    return sorted(out, key=lambda e: e.timestamp_ms)
