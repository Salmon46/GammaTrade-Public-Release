"""Parent/child order slicing schedules (TWAP, VWAP, POV)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from gammatrade.core.models import Bar, OrderStatus, Report, Side, TimeInForce
from gammatrade.strategy import Strategy

_DEFAULT_VWAP_PROFILE: tuple[float, ...] = (0.16, 0.12, 0.09, 0.08, 0.08, 0.08, 0.09, 0.12, 0.18)


@dataclass(frozen=True, slots=True)
class ChildSlice:
    """Single child order instruction produced by an execution algorithm."""

    symbol: str
    side: Side
    quantity: float
    limit_price: float | None = None
    post_only: bool = False
    time_in_force: TimeInForce = TimeInForce.GTC


class ExecutionAlgo:
    """Splits a large order into smaller ones. Its state can be saved and continued."""

    kind: str = "base"

    def __init__(
        self,
        symbol: str,
        side: Side,
        total_quantity: float,
        *,
        limit_offset_bps: float = 0.0,
        post_only: bool = False,
        parent_id: str | None = None,
    ) -> None:
        if total_quantity <= 0:
            raise ValueError("total_quantity must be positive")
        self.parent_id = parent_id or f"algo-{uuid.uuid4().hex[:10]}"
        self.symbol = symbol
        self.side = side
        self.total_quantity = float(total_quantity)
        self.limit_offset_bps = float(limit_offset_bps)
        self.post_only = bool(post_only)

        self.filled_quantity = 0.0
        self.dispatched_quantity = 0.0
        self.cancelled = False
        self._child_filled: dict[str, float] = {}
        self._child_dispatched: dict[str, float] = {}
        self._active_children: set[str] = set()

    @property
    def remaining(self) -> float:
        return max(0.0, self.total_quantity - self.filled_quantity)

    @property
    def in_flight(self) -> float:
        return sum(
            max(0.0, self._child_dispatched.get(cid, 0.0) - self._child_filled.get(cid, 0.0))
            for cid in self._active_children
        )

    @property
    def unallocated(self) -> float:
        return max(0.0, self.total_quantity - self.filled_quantity - self.in_flight)

    @property
    def done(self) -> bool:
        return self.cancelled or self.remaining <= 1e-9 * max(1.0, self.total_quantity)

    def _limit_for(self, ref_price: float) -> float | None:
        if self.limit_offset_bps == 0.0 and not self.post_only:
            return None
        offset = self.limit_offset_bps / 10_000.0
        return ref_price * (1.0 - offset) if self.side is Side.BUY else ref_price * (1.0 + offset)

    def register_child(self, report: Report) -> None:
        cid = report.client_order_id
        self._child_dispatched[cid] = report.quantity
        self._child_filled[cid] = report.filled_quantity
        if report.filled_quantity > 0:
            self.filled_quantity = sum(self._child_filled.values())
        if not report.status.is_final:
            self._active_children.add(cid)
        else:
            self._active_children.discard(cid)

    def on_report(self, report: Report) -> bool:
        """Update parent accounting from a child order report. Returns True if owned."""
        cid = report.client_order_id
        if cid not in self._child_dispatched:
            return False
        self._child_filled[cid] = max(self._child_filled.get(cid, 0.0), report.filled_quantity)
        self.filled_quantity = sum(self._child_filled.values())
        if report.status.is_final:
            self._active_children.discard(cid)
        return True

    def next_slice(self, bar: Bar) -> ChildSlice | None:
        raise NotImplementedError

    def save_state(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "parent_id": self.parent_id,
            "symbol": self.symbol,
            "side": int(self.side),
            "total_quantity": self.total_quantity,
            "limit_offset_bps": self.limit_offset_bps,
            "post_only": self.post_only,
            "filled_quantity": self.filled_quantity,
            "dispatched_quantity": self.dispatched_quantity,
            "cancelled": self.cancelled,
            "child_dispatched": dict(self._child_dispatched),
            "child_filled": dict(self._child_filled),
            "active_children": sorted(self._active_children),
        }

    def load_state(self, state: dict[str, Any]) -> None:
        self.filled_quantity = float(state.get("filled_quantity", 0.0))
        self.dispatched_quantity = float(state.get("dispatched_quantity", 0.0))
        self.cancelled = bool(state.get("cancelled", False))
        self._child_dispatched = {str(k): float(v) for k, v in (state.get("child_dispatched") or {}).items()}
        self._child_filled = {str(k): float(v) for k, v in (state.get("child_filled") or {}).items()}
        self._active_children = {str(cid) for cid in (state.get("active_children") or ())}
        if self._child_filled:
            self.filled_quantity = max(self.filled_quantity, sum(self._child_filled.values()))


class TWAP(ExecutionAlgo):
    """Time-Weighted Average Price slicer across ``slices`` uniform bars or ``interval_ms`` buckets."""

    kind = "twap"

    def __init__(
        self,
        symbol: str,
        side: Side,
        total_quantity: float,
        *,
        slices: int = 10,
        interval_ms: int = 0,
        limit_offset_bps: float = 0.0,
        post_only: bool = False,
        parent_id: str | None = None,
    ) -> None:
        super().__init__(
            symbol,
            side,
            total_quantity,
            limit_offset_bps=limit_offset_bps,
            post_only=post_only,
            parent_id=parent_id,
        )
        if slices < 1:
            raise ValueError("slices must be >= 1")
        self.slices = int(slices)
        self.interval_ms = max(0, int(interval_ms))
        self._step = 0
        self._last_slice_ms = 0

    def next_slice(self, bar: Bar) -> ChildSlice | None:
        if self.done or bar.symbol != self.symbol or self.unallocated <= 1e-12:
            return None
        if (
            self.interval_ms > 0
            and self._last_slice_ms > 0
            and bar.timestamp_ms - self._last_slice_ms < self.interval_ms
        ):
            return None
        remaining_steps = max(1, self.slices - self._step)
        qty = self.unallocated if remaining_steps == 1 else self.unallocated / remaining_steps
        self._step += 1
        self._last_slice_ms = bar.timestamp_ms
        self.dispatched_quantity += qty
        return ChildSlice(
            symbol=self.symbol,
            side=self.side,
            quantity=qty,
            limit_price=self._limit_for(bar.close),
            post_only=self.post_only,
        )

    def save_state(self) -> dict[str, Any]:
        return {
            **super().save_state(),
            "slices": self.slices,
            "interval_ms": self.interval_ms,
            "step": self._step,
            "last_slice_ms": self._last_slice_ms,
        }

    def load_state(self, state: dict[str, Any]) -> None:
        super().load_state(state)
        self._step = int(state.get("step", 0))
        self._last_slice_ms = int(state.get("last_slice_ms", 0))


class VWAP(ExecutionAlgo):
    """Volume-Weighted Average Price slicer following a normalized historical volume profile."""

    kind = "vwap"

    def __init__(
        self,
        symbol: str,
        side: Side,
        total_quantity: float,
        *,
        profile: tuple[float, ...] = _DEFAULT_VWAP_PROFILE,
        interval_ms: int = 0,
        limit_offset_bps: float = 0.0,
        post_only: bool = False,
        parent_id: str | None = None,
    ) -> None:
        super().__init__(
            symbol,
            side,
            total_quantity,
            limit_offset_bps=limit_offset_bps,
            post_only=post_only,
            parent_id=parent_id,
        )
        weights = [max(0.0, float(w)) for w in profile]
        total_w = sum(weights)
        if total_w <= 0:
            raise ValueError("VWAP volume profile must have positive weight sum")
        self.profile = tuple(w / total_w for w in weights)
        self.interval_ms = max(0, int(interval_ms))
        self._step = 0
        self._last_slice_ms = 0

    def next_slice(self, bar: Bar) -> ChildSlice | None:
        if self.done or bar.symbol != self.symbol or self.unallocated <= 1e-12:
            return None
        if (
            self.interval_ms > 0
            and self._last_slice_ms > 0
            and bar.timestamp_ms - self._last_slice_ms < self.interval_ms
        ):
            return None
        if self._step >= len(self.profile) - 1:
            qty = self.unallocated
        else:
            remaining_weight = sum(self.profile[self._step :])
            share = self.profile[self._step] / remaining_weight if remaining_weight > 0 else 1.0
            qty = self.unallocated * share
        self._step += 1
        self._last_slice_ms = bar.timestamp_ms
        self.dispatched_quantity += qty
        return ChildSlice(
            symbol=self.symbol,
            side=self.side,
            quantity=qty,
            limit_price=self._limit_for(bar.close),
            post_only=self.post_only,
        )

    def save_state(self) -> dict[str, Any]:
        return {
            **super().save_state(),
            "profile": list(self.profile),
            "interval_ms": self.interval_ms,
            "step": self._step,
            "last_slice_ms": self._last_slice_ms,
        }

    def load_state(self, state: dict[str, Any]) -> None:
        super().load_state(state)
        self._step = int(state.get("step", 0))
        self._last_slice_ms = int(state.get("last_slice_ms", 0))


class POV(ExecutionAlgo):
    """Percentage-of-Volume slicer capping each child order at ``participation_rate * bar.volume``."""

    kind = "pov"

    def __init__(
        self,
        symbol: str,
        side: Side,
        total_quantity: float,
        *,
        participation_rate: float = 0.10,
        max_slice: float = 0.0,
        min_slice: float = 0.0,
        limit_offset_bps: float = 0.0,
        post_only: bool = False,
        parent_id: str | None = None,
    ) -> None:
        super().__init__(
            symbol,
            side,
            total_quantity,
            limit_offset_bps=limit_offset_bps,
            post_only=post_only,
            parent_id=parent_id,
        )
        if not 0 < participation_rate <= 1.0:
            raise ValueError("participation_rate must be in (0, 1]")
        self.participation_rate = float(participation_rate)
        self.max_slice = max(0.0, float(max_slice))
        self.min_slice = max(0.0, float(min_slice))

    def next_slice(self, bar: Bar) -> ChildSlice | None:
        if self.done or bar.symbol != self.symbol or self.unallocated <= 1e-12:
            return None
        if bar.volume <= 0:
            return None
        cap = bar.volume * self.participation_rate
        if self.max_slice > 0:
            cap = min(cap, self.max_slice)
        qty = min(self.unallocated, cap)
        if qty < self.min_slice and qty < self.unallocated - 1e-12:
            return None
        self.dispatched_quantity += qty
        return ChildSlice(
            symbol=self.symbol,
            side=self.side,
            quantity=qty,
            limit_price=self._limit_for(bar.close),
            post_only=self.post_only,
        )

    def save_state(self) -> dict[str, Any]:
        return {
            **super().save_state(),
            "participation_rate": self.participation_rate,
            "max_slice": self.max_slice,
            "min_slice": self.min_slice,
        }


class AlgoExecutor:
    """Manages active parent execution algorithms inside any ``Strategy`` (backtest or live)."""

    def __init__(self, strategy: Strategy) -> None:
        self._strategy = strategy
        self._algos: dict[str, ExecutionAlgo] = {}

    def submit(self, algo: ExecutionAlgo) -> str:
        self._algos[algo.parent_id] = algo
        return algo.parent_id

    def cancel(self, parent_id: str) -> None:
        algo = self._algos.get(parent_id)
        if algo is not None:
            algo.cancelled = True

    @property
    def active(self) -> list[ExecutionAlgo]:
        return [a for a in self._algos.values() if not a.done]

    def on_bar(self, bar: Bar) -> list[Report]:
        reports: list[Report] = []
        for algo in list(self._algos.values()):
            child = algo.next_slice(bar)
            if child is None:
                continue
            if child.side is Side.BUY:
                rep = self._strategy.buy(
                    child.symbol,
                    child.quantity,
                    limit=child.limit_price,
                    time_in_force=child.time_in_force,
                    post_only=child.post_only,
                )
            else:
                rep = self._strategy.sell(
                    child.symbol,
                    child.quantity,
                    limit=child.limit_price,
                    time_in_force=child.time_in_force,
                    post_only=child.post_only,
                )
            if rep.status is not OrderStatus.REJECTED:
                algo.register_child(rep)
            reports.append(rep)
        return reports

    def on_order(self, report: Report) -> None:
        for algo in self._algos.values():
            if algo.on_report(report):
                return

    def save_state(self) -> list[dict[str, Any]]:
        return [a.save_state() for a in self._algos.values() if not a.done]

    def load_state(self, items: Any) -> None:
        if not isinstance(items, list):
            return
        for item in items:
            kind = item.get("kind")
            side = Side(int(item["side"]))
            if kind == "twap":
                algo: ExecutionAlgo = TWAP(
                    item["symbol"],
                    side,
                    float(item["total_quantity"]),
                    slices=int(item.get("slices", 10)),
                    interval_ms=int(item.get("interval_ms", 0)),
                    limit_offset_bps=float(item.get("limit_offset_bps", 0.0)),
                    post_only=bool(item.get("post_only", False)),
                    parent_id=item["parent_id"],
                )
            elif kind == "vwap":
                algo = VWAP(
                    item["symbol"],
                    side,
                    float(item["total_quantity"]),
                    profile=tuple(item.get("profile", _DEFAULT_VWAP_PROFILE)),
                    interval_ms=int(item.get("interval_ms", 0)),
                    limit_offset_bps=float(item.get("limit_offset_bps", 0.0)),
                    post_only=bool(item.get("post_only", False)),
                    parent_id=item["parent_id"],
                )
            elif kind == "pov":
                algo = POV(
                    item["symbol"],
                    side,
                    float(item["total_quantity"]),
                    participation_rate=float(item.get("participation_rate", 0.10)),
                    max_slice=float(item.get("max_slice", 0.0)),
                    min_slice=float(item.get("min_slice", 0.0)),
                    limit_offset_bps=float(item.get("limit_offset_bps", 0.0)),
                    post_only=bool(item.get("post_only", False)),
                    parent_id=item["parent_id"],
                )
            else:
                continue
            algo.load_state(item)
            self._algos[algo.parent_id] = algo
