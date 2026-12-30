# Backtesting

A backtest replays historical bars through a strategy and the C++ engine, and reports what the account would have done. This page covers running backtests from the command line and from Python, and reading their results. How the engine fills each order is described in [Orders and fills](orders-and-fills.md), which is worth reading before trusting any number on this page.

## From the command line

```bash
gammatrade backtest                                   # the strategy and settings in gammatrade.toml
gammatrade backtest donchian_breakout -s BTC/USD,ETH/USD -t 4h --start 2025-01-01
gammatrade backtest momentum.py -p fast=8 -p slow=30 --cash 10000 --commission-bps 25
gammatrade backtest momentum.py --csv prices.csv --open
```

| Option | Does |
| --- | --- |
| `--report FILE` | Writes an HTML report |
| `--open` | Writes the report (as `<strategy>.html` unless `--report` is given) and opens it |
| `--trades FILE` | Writes the closed trades as CSV |
| `--json` | Prints the metrics as JSON instead of the table |

Every option for data, costs, and risk is listed in [Command line](cli.md#common-options). A real run on six months of hourly Coinbase data looks like this:

```text
$ gammatrade backtest sma_crossover -s BTC/USD,ETH/USD --start 2026-06-01 --end 2026-12-01
sma_crossover on BTC/USD, ETH/USD, 2026-06-01 to 2026-12-01
Return          -5.84%      Trades                    103
Buy and hold    -18.03%     Win rate                  30.10%
Annual return   -11.32%     Profit factor             0.89
Max drawdown    23.82%      Average trade             -0.06%
Sharpe ratio    -0.22       Average time in a trade   41.3 hours
Sortino ratio   -0.37       Time in the market        56.22%
Final value     94,161.42   Commission                4,880.94
Still open at the end: 25.8591 ETH/USD, -261.81
```

The last line lists positions that were still open when the data ended, with their unrealized profit or loss. They count in the final value but not among the trades.

## From Python

```python
from gammatrade import CostConfig, RiskConfig, backtest, load_bars

bars = load_bars(["BTC/USD", "ETH/USD"], timeframe="4h", start="2025-01-01")
result = backtest(
    "donchian_breakout",
    bars,
    costs=CostConfig(cash=10_000, commission_bps=25, slippage_bps=5),
    risk=RiskConfig(max_drawdown=0.25),
)
print(result)
print(result.metrics.sharpe, result.metrics.max_drawdown_pct)
result.save_report("report.html")
```

`backtest(strategy, bars, *, cash=100_000, costs=None, risk=None, events=(), warm_up=(), keep_indicators=True, instruments=None)` accepts:

| Argument | Meaning |
| --- | --- |
| `strategy` | A `Strategy` instance or class, or a name in any of the forms in [Loading a strategy](strategies.md#loading-a-strategy) |
| `bars` | Bars of one or more symbols, sorted by time, at most one per symbol and time |
| `cash` | Starting cash, used only when `costs` is not given |
| `costs` | A `CostConfig` with cash, commission, slippage, and the other cost settings |
| `risk` | A `RiskConfig`; by default only `max_leverage = 1` applies |
| `events` | `DataEvent`s for `on_data`, in any order |
| `warm_up` | Earlier bars that only fill the indicators, so trading can start with the first of `bars` |
| `keep_indicators` | Whether to record every indicator value for the report; turn off to save memory on long runs |
| `instruments` | `InstrumentSpec`s, as a list or a dictionary by symbol |

The bars are checked before the run. A missing or non-positive price, a high below the open or close, a low above them, negative volume, or bars out of order raises a `ValueError` that names the symbol and the time.

## The result

`backtest` returns a `BacktestResult`:

| Member | Contents |
| --- | --- |
| `metrics` | A `Metrics` object, described below |
| `trades` | The closed trades, as `Trade` objects |
| `equity`, `timestamps_ms` | The equity after each time step |
| `exposed` | For each time step, whether a position was open |
| `reports` | Every `Report` of the run, in order |
| `rejections` | The refused orders among them |
| `positions` | Positions still open at the end |
| `portfolio` | The final `Portfolio` |
| `halt_reason` | Why trading stopped at a risk limit, or an empty string |
| `bars`, `indicators` | The bars and indicator values by symbol, for the report |
| `seconds` | How long the run took |
| `to_dataframe()` | The trades as a pandas data frame (needs the `pandas` extra) |
| `save_trades(path)` | Writes the trades as CSV |
| `save_report(path)` | Writes the HTML report |

### Trades

A `Trade` is a position from its first fill until it is flat again. Adding to a position, or closing it in parts, still makes one trade, with average entry and exit prices. A position that is still open at the end of the run is not a trade; it appears in `positions` and in the final equity.

The trade CSV has the columns `symbol`, `side` (`long` or `short`), `quantity`, `entry_time`, `exit_time`, `entry_price`, `exit_price`, `pnl` (after commission), `return_pct`, `commission`, and `exit_reason` (`signal`, `stop loss`, `take profit`, `trailing stop`, or `margin call`). AlphaVerify can read the same file back with `--trades-csv`.

### Metrics

Percentages are in percent, so `12.5` means 12.5%.

| Metric | Definition |
| --- | --- |
| `return_pct` | Final equity over starting cash, minus one |
| `buy_and_hold_pct` | Equal amounts of every symbol, bought at the first open and held to the last close, without costs |
| `annual_return_pct` | The return compounded to one year |
| `annual_volatility_pct` | Standard deviation of daily returns, scaled to a year |
| `sharpe` | Mean over standard deviation of daily returns, scaled to a year, without a risk-free rate |
| `sortino` | Like `sharpe`, but divided by the downside deviation only |
| `calmar` | `annual_return_pct` over `max_drawdown_pct` |
| `max_drawdown_pct` | The largest fall of equity from an earlier peak |
| `longest_drawdown_days` | The longest time equity stayed below an earlier peak |
| `exposure_pct` | Share of the time with an open position |
| `trades`, `win_rate_pct`, `profit_factor` | Number of trades, share of winners, and gross profit over gross loss |
| `average_trade_pct`, `best_trade_pct`, `worst_trade_pct`, `average_trade_hours` | Per trade |
| `commission`, `final_equity` | Totals |

Daily returns use the last equity value of each UTC day, and the yearly scaling uses the number of days that actually had data. A stock market that is closed at weekends is therefore scaled by its own number of trading days, not by 365.

The five annual figures (`annual_return_pct`, `annual_volatility_pct`, `sharpe`, `sortino`, and `calmar`) are `None` for runs shorter than 30 days. Annualizing a few weeks multiplies noise into a large, confident-looking number, and leaving the value out is more honest than printing it. The per-trade figures are `None` without trades, and `profit_factor` is `None` without a losing trade.

## The HTML report

`--open` and `save_report` write one self-contained HTML file that needs no network to view, with eight sections: a summary, the equity curve against buy-and-hold, the drawdown, the price of each symbol with every entry and exit marked, monthly returns, the full statistics, the parameters, and a table of closed trades. The charts use TradingView's Lightweight Charts, embedded in the file.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="../assets/report-dark.png">
  <img alt="The top of an HTML backtest report" src="../assets/report.png">
</picture>

## Comparing strategies

```bash
gammatrade compare sma_crossover donchian_breakout trend_momentum -s BTC/USD,ETH/USD
gammatrade compare sma_crossover donchian_breakout trend_momentum -s BTC/USD --verify
```

`compare` runs several strategies on the same bars and settings and prints their metrics side by side. Without names, it compares all built-in strategies. With `--verify`, it adds a permutation test for each one and corrects the p-values for the number of strategies compared (Benjamini-Hochberg), since among enough strategies one will look significant by chance. `--perm-runs` sets the number of permutations, 50 by default.

## Checking a session against a backtest

`gammatrade check <session>` backtests the strategy of a paper or live session on the same period and compares the two. A large difference points to something the backtest does not model, such as fills that were worse than expected, missed bars, or a different fee schedule. See [Paper and live trading](live.md#checking-a-session).

## Pitfalls

A backtest cannot protect against every mistake. The most common ones are worth naming:

- **Too few trades.** Ten trades say little about a strategy, however good they look. AlphaVerify's `sample` check fails below 30.
- **Searching until something works.** Every additional variant tried raises the chance that the best one is luck. [Parameter optimization](optimization.md) and the selection-bias checks in [AlphaVerify](verify.md) exist for this.
- **Costs set too low.** The defaults, 5 basis points of commission and 2 of slippage, suit liquid markets and small orders. Exchange fees for small accounts are often 25 basis points or more, and `gammatrade new` writes those into `gammatrade.toml` for that reason.
- **Data stamped with opening times.** A CSV whose times are the start of each bar makes every signal one bar early. See [From a CSV file](data.md#from-a-csv-file).
- **External data stamped with the period instead of the release.** See [How events are timed](data.md#how-events-are-timed-in-a-backtest).
