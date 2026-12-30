# AlphaVerify

AlphaVerify tests whether a backtest result is likely to come from a real effect rather than luck or a flaw in the strategy. It reruns the strategy under altered conditions: on shuffled prices, at higher costs, with delayed fills, with noise added, through synthetic crashes, and on periods it was not tuned on. It also applies published corrections for selection bias and multiple testing. The result is a report with eighteen findings and a verdict, which `gammatrade live --real-money` can be configured to require.

The checks target the usual ways a backtest misleads. A strategy chosen as the best of many variants looks better than it is, one that uses future data looks far better than it is, and one that only works at one exact parameter value or at zero costs tends to fail once it trades.

## Running it

```bash
gammatrade verify momentum.py --symbols BTC/USD,ETH/USD --grid fast=6,12,24 --grid slow=36,48,96
gammatrade verify                                  # strategy, symbols, and [grid] from gammatrade.toml
gammatrade verify --suite validity --suite stress  # some suites only
gammatrade verify --check permutation:runs=500     # one check, with a parameter
gammatrade verify --trades-csv trades.csv          # a trade log from any backtester
gammatrade verify --open                           # also writes and opens the HTML report
```

| Option | Meaning |
| --- | --- |
| `--grid NAME=VALUES` | The parameter grid that was searched. Several checks need it, and the selection-bias corrections count it |
| `--tried N` | How many variants were tried by hand or elsewhere, in addition to the grid |
| `--objective` | What the checks score: `sharpe` (default), `sortino`, `calmar`, `profit_factor`, `total_return`, or `expectancy` |
| `--suite NAME` | Run only the checks of these suites; repeatable |
| `--check PART` | Run only these checks, with optional parameters; repeatable |
| `--trades-csv FILE` | Verify a CSV of closed trades instead of a strategy |
| `--report FILE`, `--open` | Write the HTML report (`<strategy>-verified.html` by default) and open it |
| `--json` | Print the whole report as JSON |

The command exits with status 1 when the verdict is FAIL, so it can stop a script or a CI pipeline.

Every check prints its finding as soon as it finishes. Part of a real run on the `gammatrade new` template:

```text
momentum.py on BTC/USD, ETH/USD, 2026-07-03 to 2026-12-30 (objective: sharpe)

WARN  Enough closed trades
     77 closed trades over 180 days (minimum 30, aim for 100).

PASS  No lookahead or randomness
     Same returns on a repeat run and across 4 shorter prefixes.

FAIL  Beats shuffled prices
     On 200 shuffled price series, best of 9 variants beat the real sharpe (-1.11) 104/200 times (p
     = 0.522). Could easily be luck (need p <= 0.05).

FAIL  Overfitting across parameter grid (CSCV)
     In-sample winner fell below median out-of-sample in 79.4% of 252 splits (9 variants, 43-bar
     gap at split seams; pure luck is ~50%).
...
Verification FAILED: required check(s) failed (permutation, selection bias, walk forward, costs).
```

## The verdict

Each check returns PASS, WARN, FAIL, or SKIP. Six of them are *required*; the others are advisory.

| Verdict | When |
| --- | --- |
| `Verification FAILED` | A required check failed. If no required check ran, any failed check |
| `Verification INCOMPLETE` | Every selected check was skipped, or a required check was skipped |
| `Verification PASSED with warnings` | No required check failed, but an advisory check failed or a check warned |
| `Selected checks PASSED` | Everything that ran passed, but not every check was selected |
| `Verification PASSED` | All eighteen ran, and none failed or warned |

A required check usually skips because an input is missing, most often the grid: `walk_forward` needs one to choose parameters in each window. The verdict then says which input to provide.

## The checks

The checks are grouped into four suites. Every parameter in the tables can be changed with `--check name:param=value`, or in the `checks` list of `gammatrade.toml`. A value that itself contains commas, such as the `steps` of `sensitivity`, has to go in the file, since commas separate parameters on the command line:

```toml
checks = ["permutation:runs=500", { use = "sensitivity", steps = "0.9,1.1" }, "costs"]
```

Listing checks this way runs only those checks, like `--check`.

### Validity

Whether the result is real at all.

| Check | Required | What it does | Pass / warn |
| --- | --- | --- | --- |
| `sample` | yes | Counts closed trades | PASS at `enough=100`, WARN at `least=30` |
| `lookahead` | yes | Runs the strategy again, and on `cuts=4` shortened copies of the data, and requires identical returns up to each cut | Any difference fails |
| `permutation` | yes | Builds `runs=200` new price series by permuting the moves within bars and the gaps between them independently (Masters' method), and counts how often a shuffled series scores as well as the real one. The permutation keeps the first and last prices, the distribution of returns, the volatility, and the correlation between symbols, but destroys any pattern in their order. With a grid, the best of up to `most_variants=24` variants competes on each shuffle | PASS at p ≤ `significance=0.05`, WARN at p ≤ 0.15 |
| `selection_bias` | yes | The Deflated Sharpe Ratio of Bailey and López de Prado: the probability that the true Sharpe ratio is above zero, after allowing for the number of trials and for skewed, fat-tailed returns | PASS at ≥ `confidence=0.95`, WARN at ≥ 0.8 |
| `data_snooping` | | Hansen's Superior Predictive Ability test and White's Reality Check over the grid, with `runs=400` stationary-bootstrap samples of up to `most_variants=40` variants. Needs at least 3 variants | PASS at SPA p ≤ 0.05, WARN at ≤ 0.15 |
| `overfitting` | | The Probability of Backtest Overfitting by combinatorially symmetric cross-validation (CSCV): splits the data into `blocks=10` parts, and for every half-and-half combination measures how often the in-sample winner ranks below the median out of sample. `embargo_pct=0.01` of the data is purged at each seam. Needs at least 4 variants | PASS at PBO ≤ 0.2, WARN at ≤ 0.4 |
| `signal_ablation` | | For strategies with external data: compares the score with the events removed, and with their timing shuffled `runs=40` times | PASS if the data helps at p ≤ 0.05, WARN if it helps at all |

`lookahead` catches more than lookahead. A strategy that uses unseeded randomness, the wall clock, or state shared between runs also fails it, because its two identical runs differ. Since every other check compares reruns, a strategy that fails here makes the rest of the report unreliable.

The permutation test is the core of the suite. On shuffled prices, any pattern the strategy found is gone, so the shuffled scores show what the strategy, *including its parameter search*, achieves on noise. A p-value of 0.52, as in the run above, means that the real result was beaten by noise about half the time.

### Landscape

Whether the result depends on fragile parameter choices.

| Check | Required | What it does | Pass / warn |
| --- | --- | --- | --- |
| `walk_forward` | yes | Over `windows=5` rolling windows (or anchored ones with `anchored=true`), chooses the best of up to `most_variants=60` variants on each training part (`train=0.6`) and trades it on the next part | PASS if the joined out-of-sample return is positive and its score is at least half the in-sample score; WARN if only the return is positive |
| `sensitivity` | | With two or more numeric grid parameters, a heatmap of the score over the first two (at most `max_axis=10` values each); otherwise, each numeric parameter moved by the `steps` 0.8, 0.9, 1.1, and 1.2 | Heatmap: PASS if ≥ 60% of the cells keep half the baseline score, WARN at ≥ 35%. Steps: PASS if ≥ 80% do, WARN at ≥ 50% |

A strategy whose good result sits on a narrow peak, surrounded by poor neighbours, is likely to have found noise. A broad plateau is more convincing, since the market will not repeat the past exactly.

### Risk

What the distribution of outcomes looks like, beyond the one path the backtest took.

| Check | What it does | Pass / warn |
| --- | --- | --- |
| `monte_carlo` | Resamples the closed trades into `paths=2000` new sequences and reports the risk of ruin (a drawdown of `ruin_drawdown=0.5` or more), the 95% VaR and CVaR, and the range of returns. Needs 5 trades | PASS if the risk of ruin is ≤ `max_ruin_prob=0.05` and the median return is positive; WARN if the risk is ≤ 0.15 |
| `bootstrap` | A stationary block bootstrap of the bar returns over `paths=2000` paths, which keeps volatility clustering that trade resampling loses | PASS if the chance of a loss is ≤ 10% and the 95th-percentile drawdown is ≤ `most_drawdown=0.35`; WARN if the chance of a loss is ≤ 25% |
| `consistency` | Splits the period into `parts=8` and counts the profitable ones; also reports the Sharpe ratio in bull, bear, calm, and volatile phases of the market | PASS at ≥ 70% profitable, WARN at ≥ 50% |
| `concentration` | The share of net profit that comes from the best `part=0.05` of trades | PASS if it is under 100% of the profit, WARN under 200% |
| `benchmark` | Alpha, beta, and the t-statistic of alpha against equal-weight buy-and-hold | PASS at t ≥ 1.65, WARN if the strategy's Sharpe ratio is above buy-and-hold's |

`concentration` catches a strategy whose profit is really two or three lucky trades. If removing the best 5% of trades leaves a loss, the share is 100% or more.

### Stress

Whether the result survives conditions worse than the backtest assumed.

| Check | Required | What it does | Pass / warn |
| --- | --- | --- | --- |
| `costs` | yes | Reruns at 0, 1, 1.5, 2, 3, and 5 times the commission and slippage, and finds the highest multiple that stays profitable | PASS at 2× or more, WARN at 1.5× |
| `delay` | | Delays every fill by one bar | PASS if ≥ 60% of the score is kept, WARN at ≥ 30% |
| `noise` | | Adds random noise of `size=0.1` times the median bar range to every price, `runs=30` times | PASS if ≥ 70% of the score is kept (median), WARN at ≥ 40% |
| `regime_stress` | | Three synthetic scenarios: a 20% flash crash that recovers 60% over 12 bars, a volatility shock that triples returns over a quarter of the period, and a liquidity drought that cuts volume to 10% over 30% of it | PASS if the worst drawdown is ≤ `max_drawdown=0.4`, WARN at ≤ 0.56 |

The costs check is required because cost is where most small edges disappear. A strategy that only profits at exactly the assumed fees has no margin for a broker that charges a little more, or for a market that slips a little more than modeled.

## The report

`--open` writes a self-contained HTML page with every finding, its numbers, and a chart for most checks: the permutation and ablation distributions, the walk-forward equity curve, the sensitivity heatmap, the Monte Carlo and bootstrap fans, the sub-period returns, and the cost curve. Like the backtest report, it needs no network to view.

## Records and the real-money gate

After a full run on real data, AlphaVerify saves a record in `~/.gammatrade/verified/`. The file name is the start of a SHA-256 *fingerprint* of three things:

- the strategy's source file, together with every local Python file it imports (or the compiled library, for a C++ strategy);
- the parameter values;
- the timeframe.

Changing any line of the strategy, or of a local module it imports, therefore produces a new fingerprint, and the old verification no longer applies. No record is saved for runs on synthetic data, runs limited with `--suite` or `--check`, or trade logs.

`gammatrade live --real-money` looks up the record of the strategy it is about to run and prints its verdict. With `require_verified = true` in `gammatrade.toml`, it refuses to start unless a record exists and

- did not fail;
- did not skip a required check;
- covered every symbol of the live session;
- used costs at least as high as the live settings (commission, slippage, borrow rate, and latency), the same execution model, and a volume limit at least as strict;
- used leverage at least as high, and short selling if the live session allows it.

The last two conditions close an obvious loophole: verifying with zero costs and trading with real ones.

## External backtesters and trade logs

AlphaVerify does not require a GammaTrade strategy. Three *targets* let it test results from elsewhere.

### A trade log

```bash
gammatrade backtest donchian_breakout --trades trades.csv
gammatrade verify --trades-csv trades.csv
```

Any CSV with a `pnl` column and an `exit_time` column works, so logs from other backtesters can be tested too. A trade log cannot be replayed, so the checks that rerun the strategy skip; `sample`, `selection_bias`, `monte_carlo`, `bootstrap`, `consistency`, and `concentration` still run. In Python, `TradeLogTarget.from_csv(path, pnl_column="pnl", time_column="exit_time")` reads one.

### A return series

`ReturnSeriesTarget(returns, timestamps_ms=...)` tests a series of period returns, such as daily returns of a portfolio. It supports the same checks as a trade log.

### Any backtest function

`CallableTarget` wraps a function that runs a backtest, which gives AlphaVerify full replay. The function receives the bars, already shuffled, cut, noised, or stressed as the run requires, together with the parameters and the `Run`. It must apply `run.cost_factor` and `run.latency_ms` itself, and returns the period returns:

```python
from gammatrade.verify import CallableTarget, Lab, verify


def evaluate(bars, params, run):
    returns, pnls = my_backtester(bars, params, cost_multiplier=run.cost_factor, delay=run.latency_ms > 0)
    return {"returns": returns, "trades": len(pnls), "trade_pnls": pnls}


if __name__ == "__main__":
    target = CallableTarget(evaluate, bars, name="my_strategy", params={"lookback": 20})
    report = verify(Lab.from_target(target, grid={"lookback": [10, 20, 40]}))
    print(report.verdict)
```

If the function ignores the cost factor or the delay, the `costs` and `delay` checks notice that the results did not change and warn instead of passing.

## From Python

```python
from gammatrade import CostConfig, load_bars
from gammatrade.verify import Lab, verify

if __name__ == "__main__":
    bars = load_bars(["BTC/USD", "ETH/USD"], timeframe="1h")
    lab = Lab(
        "donchian_breakout",
        bars,
        params={"period": 48},
        grid={"period": [24, 48, 96], "stop_atrs": [2.0, 3.0, 4.0]},
        costs=CostConfig(commission_bps=25, slippage_bps=5),
    )
    report = verify(lab)  # all checks
    report = verify(lab, suites=["stress"])  # one suite
    report = verify(lab, ["permutation:runs=500"])  # chosen checks
    print(report.verdict, report["permutation"].numbers["p_value"])
    report.save("verified.html")
```

`Lab` also accepts `risk`, `events`, `instruments`, `tried`, `seed`, `workers`, and `objective`, which can be a built-in name or a function `(outcome, bars_per_year) -> float`. Like the optimizer, it runs in worker processes, so scripts need the `if __name__ == "__main__":` guard or `workers=1`. For a compiled C++ strategy without risk rules, execution models, or instrument specs, the runs execute on a C++ thread pool instead, except for the stress and ablation scenarios.

`report.status` is a `Status`. `report.steps` holds a `Step` for each check, with its `name`, `suite`, `required`, and `finding`; a `Finding` has a `status`, a `summary`, and `numbers`. `report["name"]` returns the finding of one check.

## Writing a check

A check is a subclass of `gammatrade.verify.Check` whose public attributes are its parameters:

```python
from gammatrade.verify import Check, Finding, Run, Status


class HalfCosts(Check):
    name = "half_costs"
    question = "Profitable at half the costs"
    suite = "stress"
    margin = 0.0

    def run(self, lab):
        outcome = lab.run([Run(cost_factor=0.5)])[0]
        profitable = outcome.growth - 1 > self.margin
        return Finding(
            Status.PASS if profitable else Status.FAIL, f"Return at half costs: {outcome.growth - 1:+.1%}"
        )
```

```bash
gammatrade verify --check checks.py:HalfCosts --check costs
```

Installed packages can register checks under the `gammatrade.checks` entry point.

## References

- D. H. Bailey and M. López de Prado, "The Deflated Sharpe Ratio: Correcting for Selection Bias, Backtest Overfitting, and Non-Normality," *Journal of Portfolio Management*, 40(5), 2014.
- D. H. Bailey, J. M. Borwein, M. López de Prado, and Q. J. Zhu, "The Probability of Backtest Overfitting," *Journal of Computational Finance*, 20(4), 2017.
- P. R. Hansen, "A Test for Superior Predictive Ability," *Journal of Business & Economic Statistics*, 23(4), 2005.
- H. White, "A Reality Check for Data Snooping," *Econometrica*, 68(5), 2000.
- D. N. Politis and J. P. Romano, "The Stationary Bootstrap," *Journal of the American Statistical Association*, 89(428), 1994.
- T. Masters, *Permutation and Randomization Tests for Trading System Development*, 2020.
- Y. Benjamini and Y. Hochberg, "Controlling the False Discovery Rate," *Journal of the Royal Statistical Society, Series B*, 57(1), 1995.
