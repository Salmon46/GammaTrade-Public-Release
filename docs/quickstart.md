# Quick start

This page walks through the full cycle on one strategy: create it, backtest it, search its parameters, verify it, and paper trade it. None of the steps needs an account, because Coinbase prices are public and paper trading simulates the orders.

The outputs below are from a real run on December 30, 2026. Your numbers will differ, since the default period is the last 180 days.

## 1. Create a strategy

```bash
mkdir my-strategy && cd my-strategy
gammatrade new momentum
```

```text
Created momentum.py
Created gammatrade.toml

Try it:
  gammatrade backtest --open
```

`momentum.py` holds a strategy that buys when a fast EMA crosses above a slow EMA while the RSI is below 70, with a stop loss 5% below the entry, and closes the position when the fast EMA falls back below the slow one. `gammatrade.toml` holds the settings that every command in this folder uses:

```toml
# Settings for the gammatrade command in this folder. Options on the command line win.
strategy = "momentum.py"
symbols = ["BTC/USD", "ETH/USD"]
source = "coinbase"
timeframe = "1h"

[params]
# fast = 12

[grid]  # what `gammatrade optimize` tries
fast = [6, 12, 24]
slow = [36, 48, 96]

[costs]
cash = 10000
commission_bps = 25  # 0.25% of each trade
slippage_bps = 5

[risk]
max_drawdown = 0.25
```

Every setting can also be given on the command line, which takes precedence over the file. [Configuration](configuration.md) lists all of them.

## 2. Backtest it

```bash
gammatrade backtest --open
```

```text
Momentum on BTC/USD, ETH/USD, 2026-07-03 to 2026-12-30
Return          -25.02%    Trades                    77
Buy and hold    -14.97%    Win rate                  14.29%
Annual return   -44.26%    Profit factor             0.42
Max drawdown    25.80%     Average trade             -0.80%
Sharpe ratio    -2.47      Average time in a trade   33.5 hours
Sortino ratio   -3.37      Time in the market        39.36%
Final value     7,497.61   Commission                1,577.19
Trading stopped at a risk limit: down 25.14% from the peak
```

The first run downloads the bars and caches them in `~/.gammatrade/bars.db`, so later runs over the same period work offline. `--open` writes `Momentum.html` and opens it: a self-contained page with the equity curve, the drawdown, monthly returns, and every trade on a price chart.

This particular run lost money and stopped at the `max_drawdown = 0.25` limit from the `[risk]` section. Once equity falls 25% below its peak, the engine refuses every order that would open or add to a position, so the strategy can only close what it holds. The template is a starting point and is not meant to be profitable.

## 3. Search the parameters

```bash
gammatrade optimize
```

```text
               Ranked by sharpe on the first 70% of the data
┌──────┬──────┬─────────┬────────┬────────────────────┬────────────────────┐
│ fast │ slow │  Return │ sharpe │ Return on new data │ sharpe on new data │
├──────┼──────┼─────────┼────────┼────────────────────┼────────────────────┤
│   24 │   96 │  -6.52% │  -0.45 │            -11.78% │              -7.33 │
│    6 │   48 │ -23.79% │  -2.03 │            -12.58% │              -2.88 │
│    6 │   36 │ -24.85% │  -2.18 │            -17.33% │              -3.75 │
...
└──────┴──────┴─────────┴────────┴────────────────────┴────────────────────┘
Only the results on new data say something about the future.
```

`optimize` tries every combination in `[grid]` on the first 70% of the bars and ranks them. It then runs the best ten on the remaining 30%, which played no part in the ranking. The two right-hand columns are therefore the ones to read: a combination that ranks well in-sample and falls apart on new data has fitted noise. [Parameter optimization](optimization.md) covers random search and walk-forward windows.

## 4. Verify it

```bash
gammatrade verify --open
```

AlphaVerify runs eighteen checks and prints a line for each one as it finishes. For this strategy it ends with:

```text
FAIL  Sensitivity to price noise
     With 10% bar-range OHLC noise (30 runs): median sharpe -1.63 vs. -3.12 (0% kept).

PASS  Crash, volatility, and drought stress
     Worst synthetic stress drawdown: 26.2% (flash crash). Returns: flash crash -25.4%, vol shock
     -24.7%, liquidity drought -25.2%.

Verification FAILED: required check(s) failed (permutation, selection bias, walk forward, costs).
```

A failed verification exits with status 1, so it can stop a script or a CI job. The result is also saved under the strategy's fingerprint, a hash of its source file and the local modules it imports, its parameters, and the timeframe. With `require_verified = true` in `gammatrade.toml`, `gammatrade live --real-money` refuses to start until a verification of the same fingerprint has passed. [AlphaVerify](verify.md) explains each check and how to read the report.

## 5. Paper trade it

```bash
gammatrade paper --timeframe 1m
```

```text
Session Momentum-paper-1m-BTC/USD-ETH/USD. Press Ctrl+C to stop. The same command continues it.
2026-12-30 11:05:42 INFO     Momentum on BTC/USD, ETH/USD, 1m bars, paper trading at coinbase prices
2026-12-30 11:06:01 INFO     BTC/USD 48877.1  ema_12 48849.6  ema_48 48850.3  rsi_14 53.7673  equity 10000.00
                    INFO     ETH/USD 1576.28  ema_12 1575.97  ema_48 1577.45  rsi_14 49.7951  equity 10000.00
```

Each closed bar is logged with the latest value of every indicator and the session's equity. Fills, refusals, and problems such as a lost connection are logged too.

A paper session streams live trades from the price source, builds bars from them, and fills orders with the engine at live prices. Before the first new bar it loads 500 past bars, so the indicators are ready at once. The session's state is saved in `~/.gammatrade/sessions.db`; stopping it with Ctrl+C and running the same command again continues where it left off.

```bash
gammatrade sessions                                  # all sessions, with equity and positions
gammatrade sessions Momentum-paper-1m-BTC/USD-ETH/USD # the fills of one session
gammatrade check Momentum-paper-1m-BTC/USD-ETH/USD   # the session against a backtest of the same time
```

## Next steps

- [Writing strategies](strategies.md) covers the full strategy API: orders, exits, sizing, indicators on longer timeframes, and saved state.
- [Paper and live trading](live.md) covers brokers, real money, and what a session does after a crash.
- [C++ strategies and parity](cpp.md) shows how to port the strategy with `gammatrade new momentum --cpp`.
