# GammaTrade

GammaTrade is a modularized algorithmic trading library for designing, verifying, and deploying systematic strategies in Python and C++.

GammaTrade is built around the idea that a simulation only says something about the future if it is honest and the result is not a product of search luck. Backtests, paper sessions, and live sessions all run on the same C++17 engine, so a strategy is checked against the same risk limits and accounting everywhere it runs, whether the engine simulates its fills or a broker reports them. Before a strategy trades, AlphaVerify's eighteen checks test it for overfitting, lookahead, fragile parameters, and sensitivity to costs, and the live command can refuse real money until it passes.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/report-dark.png">
  <img alt="Backtest report with summary metrics, an equity curve against buy-and-hold, and a drawdown chart" src="assets/report.png">
</picture>

## What it includes

- A C++17 engine for order matching, pre-trade risk checks, and accounting, used by backtests, paper trading, live trading, and the Docker services.
- A Python strategy API with 19 streaming indicators, bracket exits (stop loss, take profit, trailing stop), position sizing helpers, and hooks for bars, ticks, Level-2 order books, external data, and order reports.
- A header-only C++ SDK for porting strategies, risk rules, and execution models, and a `gammatrade parity` command that confirms a port makes the same trades as the Python original.
- AlphaVerify and PortfolioLab for verifying single strategies and combining several of them.
- Venue adapters for Alpaca, Interactive Brokers, OANDA, CCXT exchanges, FIX 4.4, and Yahoo Finance, with multi-venue sessions and order routing.
- Live session safety: persistent state, an order-intent log, broker reconciliation on restart, and stop losses kept at the venue where it supports them.
- An optional Docker Compose stack with an account-wide C++ risk router, Redis Streams, TimescaleDB, Prometheus, and Grafana.

## Where to start

| If you want to | Read |
| --- | --- |
| Install the package and run a first backtest | [Installation](installation.md), then [Quick start](quickstart.md) |
| Understand how the pieces connect | [Architecture](architecture.md) |
| Write a strategy | [Writing strategies](strategies.md) and [Indicators](indicators.md) |
| Know exactly how orders fill in a backtest | [Orders and fills](orders-and-fills.md) |
| Test a strategy before trusting it | [AlphaVerify](verify.md) |
| Trade on a broker or exchange | [Paper and live trading](live.md) and [Venues and routing](venues.md) |
| Port a strategy to C++ | [C++ strategies and parity](cpp.md) |
| Run several strategies against one account | [Docker services](docker.md) |
| Look up a command or setting | [Command line](cli.md) and [Configuration](configuration.md) |

## A short example

```python
from gammatrade import Bar, Strategy
from gammatrade.indicators import EMA, crossed_above


class Trend(Strategy):
    fast = 12
    slow = 48

    def on_start(self) -> None:
        self.fast_ema = self.indicator(EMA, self.fast)
        self.slow_ema = self.indicator(EMA, self.slow)

    def on_bar(self, bar: Bar) -> None:
        fast, slow = self.fast_ema[bar.symbol], self.slow_ema[bar.symbol]
        if crossed_above(fast, slow):
            self.buy(bar.symbol, self.size(bar.symbol, 0.45), stop_loss=bar.close * 0.95)
        elif fast.value < slow.value:
            self.close(bar.symbol)
```

```bash
gammatrade backtest trend.py --symbols BTC/USD,ETH/USD --open
gammatrade verify trend.py --symbols BTC/USD --grid fast=6,12,24 --grid slow=36,48,96 --open
gammatrade paper trend.py --symbols BTC/USD,ETH/USD
```

!!! warning "Disclaimer"
    GammaTrade is software for research, education, and engineering. Nothing in it is financial, investment, tax, or legal advice. Trading carries a substantial risk of loss, and neither a backtest nor a passing AlphaVerify report guarantees future results. The software is provided "as is", without warranty of any kind. You are responsible for testing in paper or sandbox accounts and for any money you trade.
