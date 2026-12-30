"""Targets that AlphaVerify can score: GammaTrade strategies, Python callables, trade logs, and return series."""

from __future__ import annotations

import csv
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

import numpy as np

from gammatrade.core.models import Bar

if TYPE_CHECKING:
    from gammatrade.verify.lab import Outcome, Run


@runtime_checkable
class VerificationTarget(Protocol):
    """Interface for anything AlphaVerify can test."""

    @property
    def name(self) -> str: ...

    @property
    def params(self) -> dict[str, Any]: ...

    @property
    def symbols(self) -> list[str]: ...

    @property
    def times(self) -> np.ndarray: ...

    @property
    def bars(self) -> Sequence[Bar]: ...

    @property
    def initial_cash(self) -> float: ...

    @property
    def supports_replay(self) -> bool:
        """True if the target can re-run under modified bars, costs, latency, or truncation."""
        ...

    @property
    def supports_params(self) -> bool:
        """True if the target accepts parameter overrides for grid/WFA/sensitivity sweeps."""
        ...

    def baseline(self) -> Outcome: ...

    def evaluate(self, runs: Sequence[Run]) -> list[Outcome]: ...

    def close(self) -> None: ...


@dataclass
class CallableTarget:
    """Wraps a Python backtest function for AlphaVerify.

    ``evaluator(bars, params, run)`` returns an `Outcome` or a dict with ``"returns"``
    (and optionally ``"trades"``, ``"trade_pnls"``, or ``"refused"``).
    """

    evaluator: Callable[[Sequence[Bar], Mapping[str, Any], Run], Any]
    bars: Sequence[Bar]
    name: str = "external_strategy"
    params: dict[str, Any] = field(default_factory=dict)
    initial_cash: float = 100_000.0
    supports_replay: bool = True
    supports_params: bool = True
    _base: Outcome | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        if not self.bars:
            raise ValueError("CallableTarget requires a non-empty sequence of bars")

    @property
    def symbols(self) -> list[str]:
        return sorted({b.symbol for b in self.bars})

    @property
    def times(self) -> np.ndarray:
        return np.unique(np.fromiter((b.timestamp_ms for b in self.bars), np.int64, len(self.bars)))

    def baseline(self) -> Outcome:
        from gammatrade.verify.lab import Run

        if self._base is None:
            self._base = self.evaluate([Run()])[0]
        return self._base

    def evaluate(self, runs: Sequence[Run]) -> list[Outcome]:
        from gammatrade.verify.lab import add_noise, apply_stress, shuffle_bars

        results: list[Outcome] = []
        for run in runs:
            bars = self.bars
            if run.start_ms or run.end_ms:
                end = run.end_ms or float("inf")
                bars = [b for b in bars if run.start_ms <= b.timestamp_ms <= end]
            if run.stress is not None:
                bars = apply_stress(bars, run.stress)
            if run.shuffle is not None:
                bars = shuffle_bars(bars, run.shuffle)
            if run.noise is not None:
                bars = add_noise(bars, *run.noise)
            merged_params = {**self.params, **dict(run.params or ())}
            raw = self.evaluator(bars, merged_params, run)
            results.append(_coerce_outcome(raw, self.initial_cash))
        return results

    def close(self) -> None:
        pass


@dataclass
class TradeLogTarget:
    """Tests an existing trade log (CSV or PnL list) without replaying bars.

    Replay, parameter, and benchmark checks are skipped; sample size, Deflated Sharpe,
    Monte Carlo, bootstrap, sub-period consistency, and concentration checks run.
    """

    trade_pnls: Sequence[float]
    timestamps_ms: Sequence[int] = ()
    name: str = "trade_log"
    symbols: list[str] = field(default_factory=lambda: ["PORTFOLIO"])
    params: dict[str, Any] = field(default_factory=dict)
    initial_cash: float = 100_000.0
    bars: Sequence[Bar] = ()
    supports_replay: bool = False
    supports_params: bool = False

    def __post_init__(self) -> None:
        if not self.trade_pnls:
            raise ValueError("TradeLogTarget requires at least one trade PnL")

    @classmethod
    def from_csv(
        cls,
        path: str | Path,
        *,
        pnl_column: str = "pnl",
        time_column: str = "exit_time",
        initial_cash: float = 100_000.0,
        name: str = "",
    ) -> TradeLogTarget:
        """Load trades from a CSV file (such as output from ``gammatrade backtest --trades``)."""
        from gammatrade.adapters.external import _parse_timestamp_ms

        file = Path(path)
        if not file.is_file():
            raise ValueError(f"Trade log CSV not found: {file}")
        entries: list[tuple[int, int, float]] = []
        symbols: set[str] = set()
        with file.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            if not reader.fieldnames:
                raise ValueError(f"{file}: empty trade log")
            cols = {c.strip().lower(): c for c in reader.fieldnames}
            pnl_col = cols.get(pnl_column.lower())
            if not pnl_col:
                raise ValueError(f"{file}: column {pnl_column!r} not found")
            time_col = cols.get(time_column.lower())
            sym_col = cols.get("symbol")
            for idx, row in enumerate(reader):
                raw_pnl = row.get(pnl_col, "").strip()
                if not raw_pnl:
                    continue
                ts = (
                    _parse_timestamp_ms(row[time_col])
                    if time_col and row.get(time_col, "").strip()
                    else (idx + 1) * 86_400_000
                )
                entries.append((ts, idx, float(raw_pnl)))
                if sym_col and row.get(sym_col, "").strip():
                    symbols.add(row[sym_col].strip())
        entries.sort(key=lambda item: (item[0], item[1]))
        times = [item[0] for item in entries]
        pnls = [item[2] for item in entries]
        return cls(
            trade_pnls=pnls,
            timestamps_ms=times,
            name=name or file.stem,
            symbols=sorted(symbols) or ["PORTFOLIO"],
            initial_cash=initial_cash,
        )

    @property
    def times(self) -> np.ndarray:
        if self.timestamps_ms:
            return np.asarray(self.timestamps_ms, dtype=np.int64)
        return np.arange(1, len(self.trade_pnls) + 1, dtype=np.int64) * 86_400_000

    def baseline(self) -> Outcome:
        from gammatrade.verify.lab import Outcome

        equity = self.initial_cash
        returns: list[float] = []
        for pnl in self.trade_pnls:
            ret = pnl / equity if equity > 0 else 0.0
            returns.append(max(-1.0, ret))
            equity = max(0.0, equity + pnl)
        return Outcome(
            returns=np.asarray(returns, dtype=float),
            trades=len(self.trade_pnls),
            trade_pnls=tuple(float(p) for p in self.trade_pnls),
            initial_cash=self.initial_cash,
        )

    def evaluate(self, runs: Sequence[Run]) -> list[Outcome]:
        base = self.baseline()
        return [base for _ in runs]

    def close(self) -> None:
        pass


@dataclass
class ReturnSeriesTarget:
    """Tests a standalone return series (such as daily portfolio returns)."""

    returns: Sequence[float] | np.ndarray
    timestamps_ms: Sequence[int] = ()
    trade_pnls: Sequence[float] = ()
    name: str = "return_series"
    symbols: list[str] = field(default_factory=lambda: ["PORTFOLIO"])
    params: dict[str, Any] = field(default_factory=dict)
    initial_cash: float = 100_000.0
    bars: Sequence[Bar] = ()
    supports_replay: bool = False
    supports_params: bool = False

    def __post_init__(self) -> None:
        if len(self.returns) < 2:
            raise ValueError("ReturnSeriesTarget requires at least 2 return observations")

    @property
    def times(self) -> np.ndarray:
        if self.timestamps_ms:
            return np.asarray(self.timestamps_ms, dtype=np.int64)
        return np.arange(1, len(self.returns) + 1, dtype=np.int64) * 86_400_000

    def baseline(self) -> Outcome:
        from gammatrade.verify.lab import Outcome

        arr = np.maximum(np.asarray(self.returns, dtype=float), -1.0)
        pnls = tuple(float(p) for p in self.trade_pnls)
        return Outcome(
            returns=arr,
            trades=len(pnls) if pnls else len(arr),
            trade_pnls=pnls,
            initial_cash=self.initial_cash,
        )

    def evaluate(self, runs: Sequence[Run]) -> list[Outcome]:
        base = self.baseline()
        return [base for _ in runs]

    def close(self) -> None:
        pass


def _coerce_outcome(raw: Any, initial_cash: float) -> Outcome:
    from gammatrade.verify.lab import Outcome

    if isinstance(raw, Outcome):
        return raw
    if isinstance(raw, Mapping):
        returns = np.maximum(np.asarray(raw.get("returns", ()), dtype=float), -1.0)
        trade_pnls = tuple(float(p) for p in raw.get("trade_pnls", ()))
        trades = int(raw.get("trades", len(trade_pnls)))
        return Outcome(
            returns=returns,
            trades=trades,
            refused=bool(raw.get("refused", False)),
            trade_pnls=trade_pnls,
            initial_cash=float(raw.get("initial_cash", initial_cash)),
        )
    raise TypeError(f"Evaluator must return an Outcome or mapping, got {type(raw).__name__}")
