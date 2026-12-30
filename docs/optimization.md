# Parameter optimization

The optimizer backtests a strategy over a grid of parameter values and ranks the combinations by an objective such as the Sharpe ratio. The best of many combinations partly fits the noise of the period it was chosen on, so the optimizer always holds back the later part of the data and reports how the top combinations did there as well. It does not correct for how many combinations were tried; [AlphaVerify](verify.md) does.

## Grid search with a held-out test

```bash
gammatrade optimize momentum.py --grid fast=6,12,24 --grid slow=36,48,96
gammatrade optimize                                    # uses the [grid] in gammatrade.toml
gammatrade optimize --grid period=10:60:5 --objective sortino --train 0.6
```

A grid value is a list such as `5,10,20`, or a range written as `first:last:step`, so `10:60:5` means 10, 15, and so on up to 60. In `gammatrade.toml`, the `[grid]` table holds the same lists:

```toml
[grid]
fast = [6, 12, 24]
slow = [36, 48, 96]
```

The optimizer then:

1. splits the bars in time at `--train`, by default after the first 70%;
2. backtests every combination on the first part and ranks them by `--objective`;
3. runs the ten best on the remaining part, which played no part in the ranking, with the first part as warm-up for the indicators.

```text
               Ranked by sharpe on the first 70% of the data
┌──────┬──────┬─────────┬────────┬────────────────────┬────────────────────┐
│ fast │ slow │  Return │ sharpe │ Return on new data │ sharpe on new data │
├──────┼──────┼─────────┼────────┼────────────────────┼────────────────────┤
│   24 │   96 │  -6.52% │  -0.45 │            -11.78% │              -7.33 │
│    6 │   48 │ -23.79% │  -2.03 │            -12.58% │              -2.88 │
│    6 │   36 │ -24.85% │  -2.18 │            -17.33% │              -3.75 │
...
```

The table is ranked by the in-sample column, but the right-hand columns are the ones to read. In this real run on the `gammatrade new` template, the best in-sample combination had the second-worst Sharpe ratio of the nine on new data, -7.33 against -2.88 for the runner-up, which is the pattern an overfitted search produces.

| Option | Default | Meaning |
| --- | --- | --- |
| `--grid NAME=VALUES` | | Values to try for one parameter; repeat for several |
| `--objective` | `sharpe` | `sharpe`, `sortino`, `calmar`, `return_pct`, or `profit_factor` |
| `--train` | `0.7` | Share of the bars used for the search |
| `--max-trials N` | all | Try N combinations chosen at random, for large grids |
| `--walk-forward N` | | Repeat over N rolling windows, as below |

The ratio objectives need at least 30 days of bars, since `sharpe`, `sortino`, and `calmar` are not computed for shorter runs. A combination without a value ranks last; if none has one, the optimizer says so and suggests `return_pct`. Ties are broken by the return.

## Walk-forward optimization

A single split tests one period. Walk-forward analysis repeats the search as time moves on: each window searches its training period, then trades the winner on the period that follows. The test periods follow each other without gaps, so together they form one out-of-sample equity curve, made only of decisions that could have been taken at the time.

```bash
gammatrade optimize --walk-forward 4 --objective return_pct
```

```text
           Best parameters of each period, and their result on the next one
┌──────┬──────┬─────────────┬────────────┬─────────┬────────────┬────────────────────┐
│ fast │ slow │ Tested from │ to         │  Return │ return_pct │ Return on new data │
├──────┼──────┼─────────────┼────────────┼─────────┼────────────┼────────────────────┤
│   24 │   96 │ 2026-09-08  │ 2026-10-06 │ +13.09% │      13.09 │             -4.04% │
│   24 │   96 │ 2026-10-06  │ 2026-11-03 │ +15.38% │      15.38 │             -9.10% │
│   24 │   96 │ 2026-11-03  │ 2026-12-02 │ -14.24% │     -14.24 │             -7.99% │
│   24 │   96 │ 2026-12-02  │ 2026-12-30 │ -18.16% │     -18.16 │             -6.00% │
└──────┴──────┴─────────────┴────────────┴─────────┴────────────┴────────────────────┘
All test periods together: -24.56%, buy and hold -37.11%, max drawdown 27.15%, Sharpe ratio -4.28, 31 trades
```

Each training period spans `train / (1 - train)` test periods, 2.33 with the default of 0.7. Where a training period is too short for a ratio objective, the return decides.

## From Python

```python
from gammatrade import load_bars, optimize, walk_forward

if __name__ == "__main__":
    bars = load_bars(["BTC/USD", "ETH/USD"], timeframe="4h", start="2025-01-01")
    grid = {"period": [24, 48, 96], "stop_atrs": [2.0, 3.0, 4.0]}

    for trial in optimize("donchian_breakout", bars, grid, objective="sharpe"):
        print(trial.params, trial.train.sharpe, trial.test.sharpe if trial.test else None)

    walk = walk_forward("donchian_breakout", bars, grid, windows=5)
    print(walk.metrics.return_pct, [w.params for w in walk.windows])
```

`optimize` returns a list of `Trial`s, best first, each with `params`, `train` and `test` metrics, and the test period's `test_start_ms` and `test_end_ms`. `test` is `None` when `train=1`. `walk_forward` returns a `WalkForward` with the `windows`, the combined `metrics`, and the combined `equity` curve over `timestamps_ms`.

Both functions accept `costs`, `risk`, `events`, `instruments`, `max_trials`, and `seed` (for the random sample, 1 by default); `optimize` also takes `top=10`.

### Worker processes

The search runs backtests in parallel, in one fewer process than the machine has cores unless `workers=` says otherwise. The processes are started fresh (the `spawn` method) and import the script again, so a script that calls `optimize` or `walk_forward` at the top level needs the `if __name__ == "__main__":` guard shown above, or `workers=1`. A strategy class defined in a notebook or an interactive session cannot be found by other processes, and the search then runs in one process by itself.

## After the search

A good result on held-out data is necessary, not sufficient. One split is a single sample, and choosing between many combinations on even a long test period still leaves room for luck. Pass the same grid to AlphaVerify, which knows how many variants were tried and accounts for them:

```bash
gammatrade verify momentum.py --grid fast=6,12,24 --grid slow=36,48,96
```

If variants were tried outside the grid, by hand or in another tool, `--tried N` tells AlphaVerify how many, so its selection-bias correction counts them too.
