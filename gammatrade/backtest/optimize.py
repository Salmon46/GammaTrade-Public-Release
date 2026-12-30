"""Parameter search that keeps some data aside to check the winner on."""

from __future__ import annotations

import itertools
import math
import multiprocessing
import os
import pickle
import random
import sys
from collections.abc import Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from typing import Any

from gammatrade.backtest.metrics import Metrics, compute_metrics
from gammatrade.backtest.runner import BacktestResult, SimulatedBroker, backtest
from gammatrade.core.models import Bar, CostConfig, DataEvent, InstrumentSpec, RiskConfig
from gammatrade.strategy import Strategy, find_strategy

OBJECTIVES = ("sharpe", "sortino", "calmar", "return_pct", "profit_factor")


@dataclass(frozen=True)
class Trial:
    params: dict[str, Any]
    train: Metrics
    test: Metrics | None  # on bars that played no part in choosing the parameters
    test_start_ms: int = 0  # when those bars begin and end
    test_end_ms: int = 0


@dataclass(frozen=True)
class WalkForward:
    """The best parameters of each period, tested on the period after it."""

    windows: list[Trial]
    metrics: Metrics  # of trading all test periods one after another
    timestamps_ms: list[int]
    equity: list[float]

    @property
    def return_pct(self) -> float:
        return self.metrics.return_pct


@dataclass(frozen=True)
class _Job:
    strategy: type[Strategy] | str
    costs: CostConfig | None
    risk: RiskConfig | None
    instruments: Mapping[str, InstrumentSpec] | Sequence[InstrumentSpec] | None = None


# Each worker process gets the data once, instead of with every job
_bars: Sequence[Bar] = ()
_events: Sequence[DataEvent] = ()


def _set_data(bars: Sequence[Bar], events: Sequence[DataEvent]) -> None:
    global _bars, _events
    _bars, _events = bars, events


def _try(job: _Job, params: dict[str, Any]) -> Metrics | None:
    kind = find_strategy(job.strategy) if isinstance(job.strategy, str) else job.strategy
    try:
        strategy = kind(**params)
        strategy.start(SimulatedBroker(strategy, CostConfig(), RiskConfig()))
    except ValueError:
        return None  # a combination the strategy refuses, such as fast >= slow
    return _run(job, params, _bars, _events).metrics


def _run(
    job: _Job,
    params: dict[str, Any],
    bars: Sequence[Bar],
    events: Sequence[DataEvent],
    earlier: Sequence[Bar] = (),
) -> BacktestResult:
    kind = find_strategy(job.strategy) if isinstance(job.strategy, str) else job.strategy
    events = [e for e in events if e.timestamp_ms <= bars[-1].timestamp_ms]
    return backtest(
        kind(**params),
        bars,
        costs=job.costs,
        risk=job.risk,
        events=events,
        warm_up=earlier,
        keep_indicators=False,
        instruments=job.instruments,
    )


def _score(metrics: Metrics, objective: str) -> tuple[float, float]:
    """Sortable, with the return to decide between equals."""
    value = getattr(metrics, objective)
    if value is None:
        # Divided by the losses, and there were none
        measured = objective == "profit_factor" or metrics.annual_return_pct is not None
        value = math.inf if measured and metrics.trades and metrics.return_pct > 0 else -math.inf
    return value, metrics.return_pct


def _search(
    job: _Job,
    bars: Sequence[Bar],
    events: Sequence[DataEvent],
    candidates: list[dict[str, Any]],
    objective: str,
    workers: int,
) -> list[tuple[dict[str, Any], Metrics]]:
    if workers > 1 and len(candidates) > 1:
        ctx = multiprocessing.get_context("spawn")
        with ProcessPoolExecutor(
            workers, mp_context=ctx, initializer=_set_data, initargs=(bars, events)
        ) as pool:
            chunk = max(1, len(candidates) // (4 * workers))
            results = list(pool.map(_try, itertools.repeat(job), candidates, chunksize=chunk))
    else:
        _set_data(bars, events)
        results = [_try(job, params) for params in candidates]
    found = [(p, m) for p, m in zip(candidates, results, strict=True) if m is not None]
    if not found:
        raise ValueError("The strategy accepts none of these parameters")
    return sorted(found, key=lambda pair: _score(pair[1], objective), reverse=True)


def _candidates(grid: Mapping[str, Sequence[Any]], max_trials: int | None, seed: int) -> list[dict[str, Any]]:
    if not grid or not all(grid.values()):
        raise ValueError("Give at least one value for each parameter")
    total = math.prod(len(values) for values in grid.values())
    if max_trials is None or total <= max_trials:
        return [dict(zip(grid, values, strict=True)) for values in itertools.product(*grid.values())]
    picked = random.Random(seed).sample(range(total), max_trials)
    out = []
    for index in sorted(picked):
        params = {}
        for name, values in grid.items():
            index, position = divmod(index, len(values))
            params[name] = values[position]
        out.append(params)
    return out


def _check(strategy: Strategy | type[Strategy] | str, grid: Mapping[str, Any], objective: str) -> None:
    if objective not in OBJECTIVES:
        raise ValueError(f"objective must be one of {', '.join(OBJECTIVES)}")
    kind = find_strategy(strategy) if isinstance(strategy, str) else strategy
    unknown = set(grid) - set(kind.parameters())
    if unknown:
        raise ValueError(f"The strategy has no parameter {', '.join(sorted(unknown))}")


def optimize(
    strategy: type[Strategy] | str,
    bars: Sequence[Bar],
    grid: Mapping[str, Sequence[Any]],
    *,
    objective: str = "sharpe",
    train: float = 0.7,
    max_trials: int | None = None,
    costs: CostConfig | None = None,
    risk: RiskConfig | None = None,
    events: Sequence[DataEvent] = (),
    instruments: Mapping[str, InstrumentSpec] | Sequence[InstrumentSpec] | None = None,
    workers: int | None = None,
    top: int = 10,
    seed: int = 1,
) -> list[Trial]:
    """Try parameter combinations on the first part of the bars, best first.

    The ``top`` ones also run on the rest, which had no say in the ranking. If they do much
    worse there, the search has fitted noise. ``max_trials`` picks combinations at random.
    In scripts, guard top-level calls with ``if __name__ == "__main__":`` or pass ``workers=1``.
    """
    _check(strategy, grid, objective)
    if not 0 < train <= 1:
        raise ValueError("train is the fraction of the bars to search on, up to 1")
    job = _Job(strategy, costs, risk, instruments)
    first, rest = _split(bars, train)
    candidates = _candidates(grid, max_trials, seed)
    ranked = _search(job, first, events, candidates, objective, _workers(workers, strategy))
    if _score(ranked[0][1], objective)[0] == -math.inf:
        raise ValueError(
            f"No combination has a result for {objective}, because the bars cover less than 30 days or "
            "nothing was traded. Use more bars or objective='return_pct'"
        )
    if not rest:
        return [Trial(params, metrics, None) for params, metrics in ranked[:top]]
    begin, end = rest[0].timestamp_ms, rest[-1].timestamp_ms
    return [
        Trial(params, metrics, _run(job, params, rest, events, first).metrics, begin, end)
        for params, metrics in ranked[:top]
    ]


def walk_forward(
    strategy: type[Strategy] | str,
    bars: Sequence[Bar],
    grid: Mapping[str, Sequence[Any]],
    *,
    windows: int = 5,
    train: float = 0.7,
    objective: str = "sharpe",
    max_trials: int | None = None,
    costs: CostConfig | None = None,
    risk: RiskConfig | None = None,
    events: Sequence[DataEvent] = (),
    instruments: Mapping[str, InstrumentSpec] | Sequence[InstrumentSpec] | None = None,
    workers: int | None = None,
    seed: int = 1,
) -> WalkForward:
    """Repeat the search as time moves on, and trade each winner on the period that follows.

    Where a training period is too short for the objective, the return decides.
    In scripts, guard top-level calls with ``if __name__ == "__main__":`` or pass ``workers=1``.
    """
    _check(strategy, grid, objective)
    if windows < 1 or not 0 < train < 1:
        raise ValueError("windows must be at least 1, and train between 0 and 1")
    job = _Job(strategy, costs, risk, instruments)
    candidates = _candidates(grid, max_trials, seed)
    times = sorted({b.timestamp_ms for b in bars})
    # The test periods follow each other without gaps, and each has its training period before it
    test_size = int(len(times) / (windows + train / (1 - train)))
    train_size = len(times) - windows * test_size
    if test_size < 2 or train_size < 2:
        raise ValueError("There are too few bars for that many windows")
    trials: list[Trial] = []
    tests: list[BacktestResult] = []
    for index in range(windows):
        begin = index * test_size
        middle, end = begin + train_size, begin + train_size + test_size
        train_bars = [b for b in bars if times[begin] <= b.timestamp_ms < times[middle]]
        last = times[end] if end < len(times) else times[-1] + 1
        test_bars = [b for b in bars if times[middle] <= b.timestamp_ms < last]
        params, metrics = _search(
            job, train_bars, events, candidates, objective, _workers(workers, strategy)
        )[0]
        tests.append(_run(job, params, test_bars, events, train_bars))
        begin_ms, end_ms = test_bars[0].timestamp_ms, test_bars[-1].timestamp_ms
        trials.append(Trial(params, metrics, tests[-1].metrics, begin_ms, end_ms))
    return _join(trials, tests)


def _join(trials: list[Trial], tests: list[BacktestResult]) -> WalkForward:
    """Each test starts with the same cash. Together, each goes on with what the last one left."""
    cash = tests[0].portfolio.initial_cash
    timestamps: list[int] = []
    equity: list[float] = []
    commission, held = 0.0, 1.0
    for test in tests:
        scale = equity[-1] / cash if equity else 1.0
        timestamps += test.timestamps_ms
        equity += [scale * value for value in test.equity]
        commission += scale * test.portfolio.commission
        held *= 1 + test.metrics.buy_and_hold_pct / 100
    metrics = compute_metrics(
        timestamps,
        equity,
        [exposed for test in tests for exposed in test.exposed],
        [trade for test in tests for trade in test.trades],
        cash,
        commission,
        100 * (held - 1),
    )
    return WalkForward(trials, metrics, timestamps, equity)


def _split(bars: Sequence[Bar], fraction: float) -> tuple[Sequence[Bar], Sequence[Bar]]:
    times = sorted({b.timestamp_ms for b in bars})
    cut = round(len(times) * fraction)
    if cut >= len(times):
        return bars, []
    index = next(i for i, b in enumerate(bars) if b.timestamp_ms >= times[cut])
    return bars[:index], bars[index:]


def _workers(workers: int | None, strategy: type[Strategy] | str) -> int:
    if not isinstance(strategy, str) and not _importable(strategy):
        return 1
    return workers if workers is not None else max(1, (os.cpu_count() or 2) - 1)


def _importable(kind: type) -> bool:
    """Whether another process can find the class. One from a notebook only exists in this one."""
    if kind.__module__.startswith("gammatrade_user_"):
        return False
    if kind.__module__ == "__main__" and not hasattr(sys.modules["__main__"], "__file__"):
        return False
    try:
        pickle.dumps(kind)
    except (pickle.PicklingError, AttributeError):
        return False
    return True
