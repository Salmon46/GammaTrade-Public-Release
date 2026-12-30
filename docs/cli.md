# Command line

The `gammatrade` command is installed with the package; `python -m gammatrade` does the same. `gammatrade <command> --help` prints the options of any command, and `gammatrade --version` the version.

| Command | Does |
| --- | --- |
| [`new`](#new) | Creates a new Python or C++ strategy and `gammatrade.toml` |
| [`build`](#build) | Compiles a C++ strategy, risk rule, or execution model |
| [`backtest`](#backtest) | Runs a strategy on historical prices |
| [`parity`](#parity) | Checks that a C++ plugin makes the same trades as a Python strategy |
| [`bench`](#bench) | Measures strategy speed, engine throughput, or IPC latency |
| [`compare`](#compare) | Runs several strategies on the same prices |
| [`portfolio`](#portfolio) | Combines strategies with portfolio weights and correlation stress tests |
| [`optimize`](#optimize) | Searches parameter values with out-of-sample checks |
| [`verify`](#verify) | Runs AlphaVerify on a strategy or trade log |
| [`download`](#download) | Saves historical bars to a CSV file |
| [`paper`](#paper) | Paper trades a strategy on live prices |
| [`live`](#live) | Runs a strategy on a broker, on its paper account by default |
| [`sessions`](#sessions) | Lists or inspects saved sessions |
| [`check`](#check) | Compares a session with a backtest of the same period |
| [`stop`](#stop) | Stops a running session |
| [`parts`](#parts) | Lists available strategies, rules, models, adapters, routers, and checks |
| [`strategies`](#strategies) | Lists built-in and installed strategies |
| [`venues`](#venues) | Lists venues and data sources |
| [`info`](#info) | Shows versions, the C++ core, and a quick engine timing |

## Settings and precedence

Commands that run a strategy read `gammatrade.toml` in the current folder, or the file given with `-c`, and options on the command line take precedence over it. Where neither says anything, the defaults in [Configuration](configuration.md) apply. A `.env` file in the current folder is read for credentials.

An error prints a one-line message and exits with status 1. Setting the environment variable `GAMMATRADE_DEBUG` prints the full traceback instead.

## Common options

These options are shared by the commands that run strategies.

### Run options

Used by `backtest`, `parity`, `bench`, `compare`, `portfolio`, `optimize`, `verify`, `download`, `paper`, and `live`.

| Option | Meaning |
| --- | --- |
| `strategy` | A name, `my_strategy.py`, `file.py:Class`, `package.module:Class`, or a compiled library; defaults to `strategy` in `gammatrade.toml`, then `sma_crossover` |
| `-p`, `--param NAME=VALUE` | A strategy parameter; repeatable. Not on `compare`, `portfolio`, or `download` |
| `-c`, `--config FILE` | Settings file (default `gammatrade.toml`) |
| `-s`, `--symbols A,B` | Such as `BTC/USD,ETH/USD` or `AAPL` |
| `--source SOURCE` | Where prices come from (default `coinbase`); see `gammatrade venues` |
| `-t`, `--timeframe` | `1m`, `5m`, `15m`, `30m`, `1h`, `4h`, or `1d` (default `1h`) |
| `--cash CASH` | Starting cash |
| `--commission-bps N` | Commission in basis points; 25 means 0.25% of each trade |
| `--slippage-bps N` | Slippage in basis points |
| `--max-drawdown X` | `0.2` stops trading 20% below the peak |
| `--max-leverage X` | `2` allows positions worth twice the equity |
| `--allow-short` | Allows short positions |
| `--rule PART` | A risk rule, such as `rules.py:MyRule` or `cooldown:minutes=30`; repeatable |
| `--execution PART` | An execution model for fees, slippage, and fills |
| `--external PART` | An external data adapter, such as `csv_events:path=macro.csv` or `open_meteo`; repeatable |

### History options

Used by the commands that run on historical bars: all of the above except `paper` and `live`. `new` and `build` take none of these options.

| Option | Meaning |
| --- | --- |
| `--start DATE` | Such as `2026-01-31` (default: 180 days ago) |
| `--end DATE` | Default: now |
| `--csv FILE` | Reads prices from a CSV file instead of a venue |
| `--no-cache` | Downloads everything again |

### Session options

Used by `paper` and `live`.

| Option | Meaning |
| --- | --- |
| `--name NAME` | The session's name; running it again continues it |
| `--max-daily-loss X` | `0.05` stops trading for the day at -5% |
| `--close-on-exit` | Closes all positions when stopped |
| `--observer PART` | An observer that receives all prices and trades; repeatable |
| `--webhook URL` | A Discord, Slack, or Telegram address for notifications |
| `--duration SECONDS` | Stops after this time |
| `-v`, `--verbose` | Debug logging |

## new

```text
gammatrade new [--symbols SYMBOLS] [--source SOURCE] [--cpp] name
```

Creates `name.py`, or `name.cpp` with `--cpp`, from a template, and `gammatrade.toml` if the folder has none. The Python template is an EMA crossover with an RSI filter and stop loss; the settings file has a parameter grid, costs of 25 basis points commission and 5 slippage, 10,000 in cash, and a 25% drawdown limit. The name may contain letters, digits, and underscores.

## build

```text
gammatrade build [-o FILE] file
```

Compiles a C++ source file with the SDK into a shared library (`.dll`, `.so`, or `.dylib`) next to the source, or at `-o`, and lists the parts it contains. Needs CMake 3.16 or newer and a C++17 compiler. See [C++ strategies](cpp.md).

## backtest

```text
gammatrade backtest [run options] [history options] [--report FILE] [--open] [--trades FILE] [--json] [strategy]
```

| Option | Meaning |
| --- | --- |
| `--report FILE` | Writes an HTML report |
| `--open` | Writes the report (`<strategy>.html` by default) and opens it in the browser |
| `--trades FILE` | Writes the closed trades as CSV |
| `--json` | Prints the metrics as JSON |

See [Backtesting](backtesting.md).

## parity

```text
gammatrade parity [run options] [history options] [--repeats N] [--tol X] [--json] reference candidate
```

Backtests `reference` (such as `trend_py.py`) and `candidate` (such as `trend.so:trend`) on the same bars and compares their trades and equity. Exits with status 1 if they differ.

| Option | Default | Meaning |
| --- | --- | --- |
| `--repeats N` | `3` | Timed runs per strategy |
| `--tol X` | `1e-6` | Largest relative difference in equity |
| `--json` | | Prints timing and parity results as JSON |

## bench

```text
gammatrade bench [run options] [history options] [--runs N] [--orders N] [--ipc] [--messages N] [--json] [strategy]
```

Without `--orders` or `--ipc`, times a backtest of the strategy `--runs` times (default 10) and reports bars per second. `--orders N` instead times the C++ engine on N market orders, with risk checks and accounting. `--ipc` times the lock-free ring buffer with `--messages` messages (default 50,000). See [Performance](performance.md).

## compare

```text
gammatrade compare [run options] [history options] [--verify] [--perm-runs N] [strategies ...]
```

Runs several strategies, all built-in ones by default, on the same bars and prints their metrics side by side. `--verify` adds permutation p-values and Benjamini-Hochberg q-values, with `--perm-runs` permutations per strategy (default 50).

## portfolio

```text
gammatrade portfolio [run options] [history options] [--allocator NAME] [--stress-corr X] [--report FILE] [--json] [strategies ...]
```

| Option | Default | Meaning |
| --- | --- | --- |
| `--allocator` | `min_variance` | `equal_weight`, `inverse_vol`, `min_variance`, or `max_sharpe` |
| `--stress-corr X` | `0.85` | Correlation floor for the stress test |
| `--report FILE` | | Writes an HTML report |
| `--json` | | Prints the results as JSON |

See [Combining strategies](portfolio.md).

## optimize

```text
gammatrade optimize [run options] [history options] [--grid NAME=A,B,C] [--objective NAME] [--train X] [--max-trials N] [--walk-forward N] [strategy]
```

| Option | Default | Meaning |
| --- | --- | --- |
| `--grid NAME=VALUES` | `[grid]` in the settings | Values to try, as `5,10,20` or `5:50:5`; repeatable |
| `--objective` | `sharpe` | `sharpe`, `sortino`, `calmar`, `return_pct`, or `profit_factor` |
| `--train X` | `0.7` | Share of the bars used to choose parameters |
| `--max-trials N` | all | Random sample size for large grids |
| `--walk-forward N` | | Repeats over N rolling windows |

See [Parameter optimization](optimization.md).

## verify

```text
gammatrade verify [run options] [history options] [--grid NAME=A,B,C] [--tried N] [--objective NAME] [--suite NAME] [--check PART] [--trades-csv FILE] [--report FILE] [--open] [--json] [strategy]
```

| Option | Default | Meaning |
| --- | --- | --- |
| `--grid NAME=VALUES` | `[grid]` in the settings | The grid that was searched |
| `--tried N` | `0` | Variants tried by hand |
| `--objective` | `sharpe` | `sharpe`, `sortino`, `calmar`, `profit_factor`, `total_return`, or `expectancy` |
| `--suite NAME` | all | `validity`, `landscape`, `risk`, or `stress`; repeatable |
| `--check PART` | all | One check, with optional parameters; repeatable |
| `--trades-csv FILE` | | Verifies a CSV of closed trades instead of a strategy |
| `--report FILE` | | Writes an HTML report |
| `--open` | | Writes the report (`<strategy>-verified.html` by default) and opens it |
| `--json` | | Prints the whole report as JSON |

Exits with status 1 if the verdict is FAIL. A full run on real data saves a verification record. See [AlphaVerify](verify.md).

## download

```text
gammatrade download [run options] [history options] -o FILE
```

Writes the bars that a backtest with the same options would use to a CSV file with the columns `timestamp_ms`, `symbol`, `open`, `high`, `low`, `close`, and `volume`.

## paper

```text
gammatrade paper [run options] [session options] [strategy]
```

Trades the strategy on live prices from `--source`, with orders filled by the engine. See [Paper and live trading](live.md).

## live

```text
gammatrade live [run options] [session options] [--venue VENUE] [--router PART] [--stream-books] [--reconcile-policy POLICY] [--real-money] [--yes] [strategy]
```

| Option | Default | Meaning |
| --- | --- | --- |
| `--venue VENUE` | `--source` | Where orders go; several joined with `+` |
| `--router PART` | `first` | Picks the venue of each new position when there are several, such as `best_price` or `depth_aware` |
| `--stream-books` | | Streams Level-2 order books to `on_book` |
| `--reconcile-policy` | `halt` | `halt`, `adopt`, or `flatten`, for positions that differ from the account on startup |
| `--real-money` | | Trades on the real account instead of the paper account or test network |
| `--yes` | | Skips the confirmation question for `--real-money` |

The strategy's cash has to be given, with `--cash` or under `[costs]` in `gammatrade.toml`. See [Paper and live trading](live.md#live-trading).

## sessions

```text
gammatrade sessions [--delete] [name]
```

Without a name, lists every saved session with its status, equity, P&L, fills, and holdings. With a name, lists its fills. `--delete` removes a session's saved state without closing its positions.

## check

```text
gammatrade check [--trades FILE] name
```

Backtests a session's strategy over the period the session ran and compares the two. `--trades` writes the session's and the backtest's trades side by side as CSV.

## stop

```text
gammatrade stop [--close-positions] name
```

Asks a running session to stop, after closing its positions with `--close-positions`.

## parts

```text
gammatrade parts [library]
```

Lists every available strategy, external adapter, risk rule, execution model, router, and verification check, with descriptions and parameters. With a compiled library, lists the parts in it.

## strategies

Lists built-in and installed strategies with their parameters.

## venues

```text
gammatrade venues [--all]
```

Lists the built-in venues, installed ones, and a selection of CCXT exchanges, with the keys each needs. `--all` lists every CCXT exchange.

## info

Prints the version, the Python version, the path of the loaded C++ library, a quick engine timing, the data folder, and the default risk limits.
