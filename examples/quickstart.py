"""Backtest, search for parameters and write a report, all from Python.

python examples/quickstart.py
"""

from gammatrade import CostConfig, backtest, load_bars, optimize

if __name__ == "__main__":  # optimize() starts worker processes, which import this file again
    bars = load_bars(["BTC/USD", "ETH/USD"], timeframe="4h", start="2025-01-01")
    costs = CostConfig(cash=10_000, commission_bps=25, slippage_bps=5)

    result = backtest("donchian_breakout", bars, costs=costs)
    print(result)

    # Searches the first 70% of the bars, and tries the best ones on the rest
    trials = optimize(
        "donchian_breakout", bars, {"period": [20, 40, 60, 80], "stop_atrs": [2, 3, 4]}, costs=costs, top=3
    )
    for trial in trials:
        print(trial.params, f"{trial.train.return_pct:+.1f}%, then {trial.test.return_pct:+.1f}% on new data")

    result.save_report("report.html")
