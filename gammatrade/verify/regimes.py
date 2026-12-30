"""Synthetic market stress scenarios (crashes, volatility shocks, liquidity droughts) for AlphaVerify."""

from __future__ import annotations

import math
from collections.abc import Sequence

import numpy as np

from gammatrade.core.models import Bar, timeframe_ms


def _by_symbol(bars: Sequence[Bar]) -> dict[str, list[Bar]]:
    grouped: dict[str, list[Bar]] = {}
    for b in bars:
        grouped.setdefault(b.symbol, []).append(b)
    return grouped


def flash_crash(
    bars: Sequence[Bar],
    *,
    drop_pct: float = 0.20,
    recovery_bars: int = 12,
    at_fraction: float = 0.5,
) -> list[Bar]:
    """Drop prices by ``drop_pct`` at one point, then recover 60% over ``recovery_bars``."""
    if not bars:
        return []
    out: list[Bar] = []
    for series in _by_symbol(bars).values():
        n = len(series)
        idx = max(1, min(n - 2, int(n * at_fraction)))
        rec = max(1, min(recovery_bars, n - idx - 1))
        for i, b in enumerate(series):
            if i < idx:
                scale = 1.0
            elif i == idx:
                scale = 1.0 - drop_pct
            elif i <= idx + rec:
                progress = (i - idx) / rec
                scale = (1.0 - drop_pct) + 0.60 * drop_pct * progress
            else:
                scale = 1.0 - 0.40 * drop_pct
            op, hi, lo, cl = b.open * scale, b.high * scale, b.low * scale, b.close * scale
            if i == idx:
                # Opening gaps smoothly from pre-crash level before collapsing intrabar
                op = b.open
                hi = max(op, hi, cl)
                lo = min(op, lo, cl)
            out.append(
                Bar(b.symbol, b.timestamp_ms, op, max(op, hi, lo, cl), min(op, hi, lo, cl), cl, b.volume)
            )
    return sorted(out, key=lambda b: b.timestamp_ms)


def volatility_shock(
    bars: Sequence[Bar],
    *,
    multiplier: float = 3.0,
    window_fraction: float = 0.25,
    at_fraction: float = 0.5,
) -> list[Bar]:
    """Scale log-returns by ``multiplier`` across a contiguous slice of the bars."""
    if not bars:
        return []
    out: list[Bar] = []
    for series in _by_symbol(bars).values():
        n = len(series)
        start = max(1, min(n - 2, int(n * at_fraction)))
        end = min(n, start + max(2, int(n * window_fraction)))
        out.append(series[0])
        prev_close = series[0].close
        for i in range(1, n):
            b = series[i]
            orig_prev = series[i - 1].close
            mult = multiplier if start <= i < end else 1.0
            gap = math.log(b.open / orig_prev) * mult
            move = math.log(b.close / b.open) * mult
            up = math.log(b.high / b.open) * mult
            down = math.log(b.low / b.open) * mult

            op = prev_close * math.exp(gap)
            cl = op * math.exp(move)
            hi = max(op, cl, op * math.exp(up))
            lo = min(op, cl, op * math.exp(down))
            out.append(Bar(b.symbol, b.timestamp_ms, op, hi, lo, cl, b.volume))
            prev_close = cl
    return sorted(out, key=lambda b: b.timestamp_ms)


def liquidity_drought(
    bars: Sequence[Bar],
    *,
    volume_factor: float = 0.10,
    window_fraction: float = 0.30,
    at_fraction: float = 0.5,
) -> list[Bar]:
    """Scale bar volume down by ``volume_factor`` across a slice of the bars."""
    if not bars:
        return []
    out: list[Bar] = []
    for series in _by_symbol(bars).values():
        n = len(series)
        start = max(1, min(n - 2, int(n * at_fraction)))
        end = min(n, start + max(2, int(n * window_fraction)))
        for i, b in enumerate(series):
            vol = b.volume * volume_factor if start <= i < end else b.volume
            out.append(Bar(b.symbol, b.timestamp_ms, b.open, b.high, b.low, b.close, vol))
    return sorted(out, key=lambda b: b.timestamp_ms)


def regime_switching_bars(
    symbols: Sequence[str],
    count: int = 1000,
    *,
    timeframe: str = "1h",
    seed: int = 1,
    calm_vol: float = 0.008,
    turbulent_vol: float = 0.028,
    calm_drift: float = 0.0004,
    turbulent_drift: float = -0.0008,
    p_calm_to_turb: float = 0.015,
    p_turb_to_calm: float = 0.045,
) -> list[Bar]:
    """Generate synthetic OHLCV bars switching between a calm regime and a volatile regime."""
    rng = np.random.default_rng(seed)
    step = timeframe_ms(timeframe)
    start_ms = 1_700_000_000_000
    # Shared macro regime state across symbols
    states = np.zeros(count, dtype=np.int32)
    for i in range(1, count):
        if states[i - 1] == 0:
            states[i] = 1 if rng.random() < p_calm_to_turb else 0
        else:
            states[i] = 0 if rng.random() < p_turb_to_calm else 1

    bars: list[Bar] = []
    for s_idx, symbol in enumerate(symbols):
        price = 100.0 * (1.0 + 0.25 * s_idx)
        for i in range(count):
            turb = bool(states[i])
            drift = turbulent_drift if turb else calm_drift
            vol = turbulent_vol if turb else calm_vol
            ret = drift + vol * float(rng.standard_normal())
            close = max(1e-3, price * math.exp(ret))
            wick = abs(float(rng.standard_normal())) * vol * 0.5
            high = max(price, close) * (1.0 + wick)
            low = min(price, close) * max(0.01, 1.0 - wick)
            volume = float(rng.uniform(200, 800) * (2.5 if turb else 1.0))
            bars.append(Bar(symbol, start_ms + (i + 1) * step, price, high, low, close, volume))
            price = close
    return sorted(bars, key=lambda b: b.timestamp_ms)
