# GammaTrade

[![PyPI](https://img.shields.io/pypi/v/gammatrade)](https://pypi.org/project/gammatrade/)
[![CI](https://github.com/Salmon46/GammaTrade-Public-Release/actions/workflows/ci.yml/badge.svg)](https://github.com/Salmon46/GammaTrade-Public-Release/actions/workflows/ci.yml)
[![Docs](https://github.com/Salmon46/GammaTrade-Public-Release/actions/workflows/docs.yml/badge.svg)](https://salmon46.github.io/GammaTrade-Public-Release/)
[![Python 3.11 to 3.14](https://img.shields.io/badge/python-3.11%20to%203.14-blue)](https://www.python.org)
[![C++17](https://img.shields.io/badge/C%2B%2B-17-blue)](https://github.com/Salmon46/GammaTrade-Public-Release/tree/main/cpp)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](https://github.com/Salmon46/GammaTrade-Public-Release/blob/main/LICENSE)

GammaTrade is a modularized algorithmic trading library for designing, verifying, and deploying systematic strategies in Python and C++.

GammaTrade is built around the idea that a simulation only says something about the future if it is honest and the result is not a product of search luck. Backtests, paper sessions, and live sessions all run on the same C++17 engine, so a strategy is checked against the same risk limits and accounting everywhere it runs, whether the engine simulates its fills or a broker reports them. Before a strategy trades, AlphaVerify's eighteen checks test it for overfitting, lookahead, fragile parameters, and sensitivity to costs, and the live command can refuse real money until it passes.

**[Documentation](https://salmon46.github.io/GammaTrade-Public-Release/)** · [Installation](https://salmon46.github.io/GammaTrade-Public-Release/installation/) · [Quick start](https://salmon46.github.io/GammaTrade-Public-Release/quickstart/) · [AlphaVerify](https://salmon46.github.io/GammaTrade-Public-Release/verify/) · [C++ strategies](https://salmon46.github.io/GammaTrade-Public-Release/cpp/)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/Salmon46/GammaTrade-Public-Release/main/docs/assets/report-dark.png">
  <img alt="GammaTrade backtest report with summary metrics, an equity curve against buy-and-hold, and a drawdown chart" src="https://raw.githubusercontent.com/Salmon46/GammaTrade-Public-Release/main/docs/assets/report.png">
</picture>

## Features

- **One engine everywhere.** A C++17 engine checks every order against pre-trade risk limits, fills it in backtests and paper sessions, and keeps positions, cash, and P&L. In a live session the broker fills the order and the engine tracks what the broker reports.
- **Python first, C++ when it matters.** Strategies, risk rules, and execution models are written in Python. Any of them can be ported to C++ with the header-only SDK (`gammatrade/sdk.hpp`), and `gammatrade parity` confirms that the port makes the same trades and ends with the same equity.
- **AlphaVerify.** Eighteen checks in four suites (validity, landscape, risk, stress), including OHLC permutation tests, the Deflated Sharpe Ratio, Hansen's SPA test, purged CSCV, walk-forward analysis, Monte Carlo resampling, and cost and delay stress. It also accepts external backtesters and trade-log CSVs.
- **Brokers and exchanges.** Alpaca, Interactive Brokers, OANDA, the crypto exchanges in CCXT, an experimental FIX 4.4 adapter, and Yahoo Finance for historical prices. Several venues can be combined in one session with per-symbol routing and feed failover.
- **Live safety.** Sessions keep their state and an order-intent log in SQLite, reconcile with the broker on restart, keep stop losses at the venue where it supports them, and ask for confirmation before trading real money.
- **Distributed deployment.** An optional Docker Compose stack splits market data, strategies, an account-wide C++ risk router, and execution into services connected by Redis Streams, with TimescaleDB, Prometheus, and Grafana for monitoring.

## Installation

GammaTrade runs on Python 3.11, 3.12, 3.13, and 3.14.

```bash
pip install gammatrade
gammatrade info
```

The wheels include the compiled C++ engine for Linux (x86-64 and ARM64), Windows (x64), and macOS 11 or newer (Apple silicon and Intel), so no compiler is needed unless you write C++ strategies. On other platforms pip builds the engine from source, which needs CMake and a C++17 compiler.

Brokers and some data sources need optional packages, installed as extras, such as `pip install "gammatrade[alpaca,yahoo]"`. The extras are `alpaca`, `ib`, `oanda`, `yahoo`, `pandas`, `services`, and `all`. See [Installation](https://salmon46.github.io/GammaTrade-Public-Release/installation/) for details and for installing from source.

## Quick start

In an empty folder:

```bash
gammatrade new momentum        # writes momentum.py and gammatrade.toml
gammatrade backtest --open     # BTC/USD and ETH/USD from Coinbase, the last 180 days of 1h bars
gammatrade optimize            # searches the [grid] in gammatrade.toml, with out-of-sample results
gammatrade verify --open       # runs AlphaVerify and opens the report
gammatrade paper               # trades the strategy on live prices with simulated orders
```

None of these commands needs an account or an API key. Historical bars are downloaded once and cached in `~/.gammatrade`.

## A strategy

A strategy is a class with parameters as class attributes and an `on_bar` method. Indicators are created in `on_start` and are kept separately for each symbol.

```python
from gammatrade import Bar, Strategy
from gammatrade.indicators import EMA, crossed_above


class Trend(Strategy):
    fast = 12
    slow = 48
    allocation = 0.45  # part of the equity for each position

    def on_start(self) -> None:
        self.fast_ema = self.indicator(EMA, self.fast)
        self.slow_ema = self.indicator(EMA, self.slow)

    def on_bar(self, bar: Bar) -> None:
        fast, slow = self.fast_ema[bar.symbol], self.slow_ema[bar.symbol]
        if crossed_above(fast, slow):
            quantity = self.size(bar.symbol, self.allocation)
            self.buy(bar.symbol, quantity, stop_loss=bar.close * 0.95)
        elif fast.value < slow.value:
            self.close(bar.symbol)
```

```bash
gammatrade backtest trend.py --symbols BTC/USD,ETH/USD --param fast=20
gammatrade verify trend.py --symbols BTC/USD --grid fast=6,12,24 --grid slow=36,48,96
gammatrade live trend.py --symbols BTC/USD --venue alpaca --cash 1000   # Alpaca paper account
```

## How it fits together

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/Salmon46/GammaTrade-Public-Release/main/docs/assets/architecture-dark.png">
  <img alt="Market data and external data flow into a Python or C++ strategy, which sends orders to the C++ engine for risk checks, fills, and accounting; in live trading the engine sends orders to a broker and receives fills, and AlphaVerify reruns the engine under altered conditions" src="https://raw.githubusercontent.com/Salmon46/GammaTrade-Public-Release/main/docs/assets/architecture.png">
</picture>

Each box is a replaceable part. A part is chosen the same way in Python, in `gammatrade.toml`, and on the command line: by a built-in name such as `cooldown`, by a file such as `rules.py:MyRule`, by a module path, or by a compiled library such as `rules.so:daily_entries`. See [Architecture](https://salmon46.github.io/GammaTrade-Public-Release/architecture/).

## Venues

| Venue | Markets | Historical bars | Live prices | Trading | Status |
| --- | --- | --- | --- | --- | --- |
| `alpaca` | US stocks, crypto | Yes | Yes | Paper and live accounts | Verified on a paper account |
| `ib` | Stocks, currencies, crypto | Yes | Yes | Paper and live accounts, through TWS or IB Gateway | Verified on a paper account (stocks and currencies) |
| `oanda` | Currencies, metals | Yes | Yes | Practice and live accounts | Verified on a practice account |
| CCXT exchanges | Crypto spot | Yes | Yes, including L2 books | Test networks and live accounts | Integrated; live verification ongoing |
| `fix44` | Depends on the gateway | No | No | FIX 4.4 over TCP or TLS | Experimental; tested against a local acceptor only |
| `yahoo` | Stocks, indices, currencies, crypto | Yes | No | No | Historical data only |

`gammatrade venues` lists them, and `gammatrade venues --all` lists every CCXT exchange. See [Venues and routing](https://salmon46.github.io/GammaTrade-Public-Release/venues/).

## Documentation

- [Installation](https://salmon46.github.io/GammaTrade-Public-Release/installation/) and [Quick start](https://salmon46.github.io/GammaTrade-Public-Release/quickstart/)
- [Writing strategies](https://salmon46.github.io/GammaTrade-Public-Release/strategies/), [Backtesting](https://salmon46.github.io/GammaTrade-Public-Release/backtesting/), and [Orders and fills](https://salmon46.github.io/GammaTrade-Public-Release/orders-and-fills/)
- [AlphaVerify](https://salmon46.github.io/GammaTrade-Public-Release/verify/) and [PortfolioLab](https://salmon46.github.io/GammaTrade-Public-Release/portfolio/)
- [Paper and live trading](https://salmon46.github.io/GammaTrade-Public-Release/live/) and [Docker services](https://salmon46.github.io/GammaTrade-Public-Release/docker/)
- [C++ strategies and parity](https://salmon46.github.io/GammaTrade-Public-Release/cpp/)
- [Command line](https://salmon46.github.io/GammaTrade-Public-Release/cli/), [Configuration](https://salmon46.github.io/GammaTrade-Public-Release/configuration/), and [Python API](https://salmon46.github.io/GammaTrade-Public-Release/api/) reference

## Contributing

Bug reports, pull requests, and new venue adapters are welcome. Read [CONTRIBUTING.md](https://github.com/Salmon46/GammaTrade-Public-Release/blob/main/CONTRIBUTING.md) first, and see [ROADMAP.md](https://github.com/Salmon46/GammaTrade-Public-Release/blob/main/ROADMAP.md) for planned work. Report security problems privately as described in [SECURITY.md](https://github.com/Salmon46/GammaTrade-Public-Release/blob/main/SECURITY.md).

## Disclaimer

GammaTrade is software for research, education, and engineering. Nothing in this repository, its documentation, its examples, or its reports is financial, investment, tax, or legal advice. The built-in strategies are examples of how to use the library and are not meant to be profitable.

Trading carries a substantial risk of loss, including the loss of all capital. A backtest or a passing AlphaVerify report does not guarantee future results. The software is provided "as is", without warranty of any kind, as stated in the license. You are responsible for testing in paper or sandbox accounts, for following the rules of your broker and the laws where you live, and for any money you trade.

## License

GammaTrade is released under the [MIT License](https://github.com/Salmon46/GammaTrade-Public-Release/blob/main/LICENSE). The HTML reports embed [Lightweight Charts](https://github.com/tradingview/lightweight-charts) by TradingView, which is licensed under Apache 2.0; see [THIRD_PARTY_LICENSES.txt](https://github.com/Salmon46/GammaTrade-Public-Release/blob/main/THIRD_PARTY_LICENSES.txt).
