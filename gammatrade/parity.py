"""Trade-for-trade parity checks and runtime benchmarks between Python and C++ strategies."""

from __future__ import annotations

import math
import statistics
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from gammatrade.backtest.metrics import Trade
from gammatrade.backtest.runner import BacktestResult, backtest
from gammatrade.core.models import Bar, CostConfig, DataEvent, InstrumentSpec, RiskConfig
from gammatrade.strategy import Strategy, load_strategy


@dataclass(frozen=True, slots=True)
class TradeDiff:
    """A field in which two trades differ."""

    index: int
    field: str
    reference: Any
    candidate: Any


@dataclass(frozen=True)
class ParityResult:
    """Whether two strategies made the same trades, and how long each took."""

    reference_name: str
    candidate_name: str
    bars_count: int
    events_count: int
    reference: BacktestResult
    candidate: BacktestResult
    max_equity_abs_diff: float
    max_equity_rel_diff: float
    trade_diffs: list[TradeDiff] = field(default_factory=list)
    reference_ms: float = 0.0
    candidate_ms: float = 0.0
    equity_tol: float = 1e-6

    @property
    def matched(self) -> bool:
        """True if trade sequences match exactly and equity stays within tolerance."""
        return not self.trade_diffs and self.max_equity_rel_diff <= self.equity_tol

    @property
    def speedup(self) -> float:
        """Wall-clock speedup factor of candidate over reference."""
        return self.reference_ms / self.candidate_ms if self.candidate_ms > 0 else 0.0

    @property
    def reference_us_per_bar(self) -> float:
        return (self.reference_ms * 1000.0) / max(1, self.bars_count)

    @property
    def candidate_us_per_bar(self) -> float:
        return (self.candidate_ms * 1000.0) / max(1, self.bars_count)

    def to_dict(self) -> dict[str, Any]:
        return {
            "reference": self.reference_name,
            "candidate": self.candidate_name,
            "matched": self.matched,
            "bars": self.bars_count,
            "events": self.events_count,
            "reference_trades": len(self.reference.trades),
            "candidate_trades": len(self.candidate.trades),
            "max_equity_abs_diff": self.max_equity_abs_diff,
            "max_equity_rel_diff": self.max_equity_rel_diff,
            "reference_ms": self.reference_ms,
            "candidate_ms": self.candidate_ms,
            "reference_us_per_bar": self.reference_us_per_bar,
            "candidate_us_per_bar": self.candidate_us_per_bar,
            "speedup": self.speedup,
            "trade_diffs": [
                {
                    "index": d.index,
                    "field": d.field,
                    "reference": str(d.reference),
                    "candidate": str(d.candidate),
                }
                for d in self.trade_diffs
            ],
        }


@dataclass(frozen=True)
class BenchmarkResult:
    """Multi-run throughput benchmark for a single strategy."""

    strategy: str
    is_native: bool
    bars_count: int
    runs: int
    median_ms: float
    min_ms: float
    p95_ms: float
    bars_per_second: float
    us_per_bar: float
    projected_verify_200_s: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy": self.strategy,
            "native_cpp": self.is_native,
            "bars": self.bars_count,
            "runs": self.runs,
            "median_ms": self.median_ms,
            "min_ms": self.min_ms,
            "p95_ms": self.p95_ms,
            "bars_per_second": self.bars_per_second,
            "us_per_bar": self.us_per_bar,
            "projected_verify_200_s": self.projected_verify_200_s,
        }


def _resolve(spec: Strategy | type[Strategy] | str, params: dict[str, Any]) -> Strategy:
    if isinstance(spec, str):
        return load_strategy(spec, **params)
    if isinstance(spec, type):
        return spec(**params)
    if params:
        return type(spec)(**{**spec.values(), **params})
    return type(spec)(**spec.values())


def _compare_trades(
    ref_trades: Sequence[Trade],
    cand_trades: Sequence[Trade],
    rel_tol: float,
) -> list[TradeDiff]:
    diffs: list[TradeDiff] = []
    if len(ref_trades) != len(cand_trades):
        diffs.append(TradeDiff(-1, "count", len(ref_trades), len(cand_trades)))
    for i, (r, c) in enumerate(zip(ref_trades, cand_trades, strict=False)):
        for exact_field in ("symbol", "side", "entry_ms", "exit_ms", "exit_reason"):
            rv, cv = getattr(r, exact_field), getattr(c, exact_field)
            if rv != cv:
                diffs.append(TradeDiff(i, exact_field, rv, cv))
        for num_field in ("quantity", "entry_price", "exit_price", "pnl", "commission"):
            rv, cv = float(getattr(r, num_field)), float(getattr(c, num_field))
            if not math.isclose(rv, cv, rel_tol=rel_tol, abs_tol=1e-6):
                diffs.append(TradeDiff(i, num_field, rv, cv))
        if len(diffs) >= 20:
            break
    return diffs


def check_parity(
    reference: Strategy | type[Strategy] | str,
    candidate: Strategy | type[Strategy] | str,
    bars: Sequence[Bar],
    *,
    params: dict[str, Any] | None = None,
    costs: CostConfig | None = None,
    risk: RiskConfig | None = None,
    events: Sequence[DataEvent] = (),
    warm_up: Sequence[Bar] = (),
    instruments: Mapping[str, InstrumentSpec] | Sequence[InstrumentSpec] | None = None,
    repeats: int = 3,
    equity_tol: float = 1e-6,
) -> ParityResult:
    """Compare a reference strategy (typically Python) against a candidate (typically compiled C++).

    Both run on the same engine, bars and events. The times are the median of ``repeats`` runs.
    """
    if not bars:
        raise ValueError("Parity check requires at least one bar")
    shared_params = dict(params or {})
    cost_cfg = costs or CostConfig()
    risk_cfg = risk or RiskConfig()
    runs = max(1, repeats)

    ref_times: list[float] = []
    cand_times: list[float] = []
    ref_result: BacktestResult | None = None
    cand_result: BacktestResult | None = None

    for _ in range(runs):
        s_ref = _resolve(reference, shared_params)
        t0 = time.perf_counter()
        ref_result = backtest(
            s_ref,
            bars,
            costs=cost_cfg,
            risk=risk_cfg,
            events=events,
            warm_up=warm_up,
            keep_indicators=False,
            instruments=instruments,
        )
        ref_times.append((time.perf_counter() - t0) * 1000.0)

        s_cand = _resolve(candidate, shared_params)
        t1 = time.perf_counter()
        cand_result = backtest(
            s_cand,
            bars,
            costs=cost_cfg,
            risk=risk_cfg,
            events=events,
            warm_up=warm_up,
            keep_indicators=False,
            instruments=instruments,
        )
        cand_times.append((time.perf_counter() - t1) * 1000.0)

    assert ref_result is not None and cand_result is not None
    eq_ref = np.asarray(ref_result.equity, dtype=float)
    eq_cand = np.asarray(cand_result.equity, dtype=float)
    if len(eq_ref) != len(eq_cand):
        max_abs = float("inf")
        max_rel = float("inf")
    else:
        abs_diff = np.abs(eq_ref - eq_cand)
        denom = np.maximum(np.abs(eq_ref), 1e-12)
        max_abs = float(np.max(abs_diff)) if len(abs_diff) else 0.0
        max_rel = float(np.max(abs_diff / denom)) if len(abs_diff) else 0.0

    diffs = _compare_trades(ref_result.trades, cand_result.trades, rel_tol=max(equity_tol, 1e-5))
    return ParityResult(
        reference_name=ref_result.strategy,
        candidate_name=cand_result.strategy,
        bars_count=len(bars),
        events_count=len(events),
        reference=ref_result,
        candidate=cand_result,
        max_equity_abs_diff=max_abs,
        max_equity_rel_diff=max_rel,
        trade_diffs=diffs,
        reference_ms=statistics.median(ref_times),
        candidate_ms=statistics.median(cand_times),
        equity_tol=equity_tol,
    )


def bench_strategy(
    strategy: Strategy | type[Strategy] | str,
    bars: Sequence[Bar],
    *,
    params: dict[str, Any] | None = None,
    costs: CostConfig | None = None,
    risk: RiskConfig | None = None,
    events: Sequence[DataEvent] = (),
    instruments: Mapping[str, InstrumentSpec] | Sequence[InstrumentSpec] | None = None,
    runs: int = 10,
) -> BenchmarkResult:
    """Measure repeated backtest execution throughput for a Python or compiled C++ strategy."""
    from gammatrade.native import NativeStrategy

    if not bars:
        raise ValueError("Benchmark requires at least one bar")
    shared_params = dict(params or {})
    cost_cfg = costs or CostConfig()
    risk_cfg = risk or RiskConfig()
    sample = _resolve(strategy, shared_params)
    is_native = isinstance(sample, NativeStrategy)
    label = getattr(sample, "name", type(sample).__name__)

    # The first run is slower, so it doesn't count
    backtest(
        sample,
        bars,
        costs=cost_cfg,
        risk=risk_cfg,
        events=events,
        keep_indicators=False,
        instruments=instruments,
    )

    durations_ms: list[float] = []
    for _ in range(max(1, runs)):
        instance = _resolve(strategy, shared_params)
        t0 = time.perf_counter()
        backtest(
            instance,
            bars,
            costs=cost_cfg,
            risk=risk_cfg,
            events=events,
            keep_indicators=False,
            instruments=instruments,
        )
        durations_ms.append((time.perf_counter() - t0) * 1000.0)

    median_ms = statistics.median(durations_ms)
    min_ms = min(durations_ms)
    p95_ms = float(np.percentile(durations_ms, 95))
    bars_per_sec = len(bars) / (median_ms / 1000.0) if median_ms > 0 else 0.0
    us_per_bar = (median_ms * 1000.0) / len(bars)
    return BenchmarkResult(
        strategy=label,
        is_native=is_native,
        bars_count=len(bars),
        runs=len(durations_ms),
        median_ms=median_ms,
        min_ms=min_ms,
        p95_ms=p95_ms,
        bars_per_second=bars_per_sec,
        us_per_bar=us_per_bar,
        projected_verify_200_s=(median_ms * 200.0) / 1000.0,
    )
