"""Reproducible GammaTrade throughput and latency benchmark suite.

Measures core engine order throughput, lock-free SPSC ring transit latency, single-symbol
strategy replay across Python, C++ plugin, and standalone runner, and the shared-memory
pipeline demo.

Usage:
    python scripts/benchmark_suite.py [--bars 10000] [--messages 50000] [--runner path/to/gammatrade_runner]
"""

from __future__ import annotations

import argparse
import csv
import json
import platform
import statistics
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from gammatrade import CostConfig, benchmark, benchmark_ipc, check_parity
from gammatrade.data import synthetic_bars
from gammatrade.native import build


def run_suite(bars_count: int = 10_000, messages: int = 50_000, runner: str | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "platform": platform.platform(),
        "processor": platform.processor(),
        "python": platform.python_version(),
    }

    ns_per_order = benchmark(200_000)
    out["core_order_throughput"] = {
        "orders": 200_000,
        "ns_per_order": round(ns_per_order, 1),
        "orders_per_sec": round(1e9 / ns_per_order),
    }

    out["ipc_latency_ns"] = benchmark_ipc(messages)

    bars = synthetic_bars(["BTC/USD"], count=bars_count, timeframe="1h", seed=42)
    costs = CostConfig(cash=100_000.0, commission_bps=5.0, slippage_bps=2.0)
    with tempfile.TemporaryDirectory(prefix="gt-bench-", ignore_cleanup_errors=True) as tmp:
        ext = ".dll" if platform.system() == "Windows" else ".so"
        plugin_path = build(Path("examples/cpp/trend.cpp"), Path(tmp) / f"trend{ext}")
        parity = check_parity(
            "examples/cpp/trend_py.py:Trend",
            f"{plugin_path}:trend",
            bars,
            costs=costs,
            repeats=5,
        )
        out["python_vs_cpp_plugin"] = {
            "symbol": "BTC/USD",
            "bars": len(bars),
            "parity_matched": parity.matched,
            "final_equity": round(parity.reference.metrics.final_equity, 2),
            "python_ms": round(parity.reference_ms, 2),
            "cpp_plugin_ms": round(parity.candidate_ms, 2),
            "python_bars_per_sec": round(len(bars) / (parity.reference_ms / 1000.0)),
            "cpp_plugin_bars_per_sec": round(len(bars) / (parity.candidate_ms / 1000.0)),
            "speedup": round(parity.speedup, 2),
        }

        if runner and Path(runner).is_file():
            csv_path = Path(tmp) / "bars.csv"
            with csv_path.open("w", newline="", encoding="utf-8") as fh:
                writer = csv.writer(fh)
                writer.writerow(["timestamp_ms", "symbol", "open", "high", "low", "close", "volume"])
                for b in bars:
                    writer.writerow([b.timestamp_ms, b.symbol, b.open, b.high, b.low, b.close, b.volume])

            csv_times_ms: list[float] = []
            csv_last: dict[str, Any] = {}
            for _ in range(5):
                proc = subprocess.run(
                    [runner, "--plugin", f"{plugin_path}:trend", "--csv", str(csv_path), "--cash", "100000"],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                csv_last = json.loads(proc.stdout)
                csv_times_ms.append(float(csv_last["elapsed_ms"]))

            median_csv_ms = statistics.median(csv_times_ms)
            out["standalone_cpp_csv_runner"] = {
                "symbol": "BTC/USD",
                "bars": int(csv_last["bars"]),
                "orders": int(csv_last["orders"]),
                "fills": int(csv_last["fills"]),
                "final_equity": round(float(csv_last["final_equity"]), 2),
                "median_elapsed_ms": round(median_csv_ms, 3),
                "bars_per_sec": round(len(bars) / (median_csv_ms / 1000.0)),
                "speedup_over_python": round(parity.reference_ms / median_csv_ms, 2),
            }

            shm_proc = subprocess.run(
                [runner, "--plugin", f"{plugin_path}:trend", "--shm-demo", str(len(bars))],
                capture_output=True,
                text=True,
                check=True,
            )
            out["standalone_cpp_shm_pipeline"] = json.loads(shm_proc.stdout)

    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="Run reproducible GammaTrade benchmark suite")
    parser.add_argument("--bars", type=int, default=10_000)
    parser.add_argument("--messages", type=int, default=50_000)
    parser.add_argument("--runner", help="path to compiled standalone gammatrade_runner binary")
    args = parser.parse_args()
    print(json.dumps(run_suite(args.bars, args.messages, args.runner), indent=2))


if __name__ == "__main__":
    main()
