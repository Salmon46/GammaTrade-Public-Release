# Changelog

All notable changes to GammaTrade are recorded here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic Versioning](https://semver.org/).

## [1.0.0] - 2026-12-30

First public release.

### Engine and C++ core

- C++17 matching engine, Level-2 order book, and pre-trade risk manager, loaded from Python through a plain C ABI (`gammatrade_core`).
- Per-symbol instrument rules (`InstrumentSpec`) for tick size, lot size, minimum notional, and maker and taker fees.
- In-place order amendment, post-only orders, incremental order-book updates with sequence-gap detection, price collars, and stale-price checks.
- Header-only C++ SDK (`gammatrade/sdk.hpp`) for strategies, risk rules, and execution models, and `gammatrade parity` to compare a compiled strategy with its Python version trade for trade.
- Lock-free single-producer, single-consumer ring buffer and shared-memory channel, the standalone runner (`services/runner/`), and CMake package targets for `find_package(GammaTrade)`.

### Data, venues, and execution

- Separate `MarketAdapter`, `ExternalAdapter`, and `ExecutionAdapter` interfaces, with `CSVExternalAdapter` and `OpenMeteoAdapter`.
- Venues for Alpaca, Interactive Brokers, OANDA, Yahoo Finance, and exchanges through CCXT, including live order-book streams.
- Experimental FIX 4.4 adapter (`fix44`) in C++, with TLS, sequence persistence, resend and gap fill, amendment (`35=G`), and status requests (`35=H`).
- Event-driven `TWAP`, `VWAP`, and `POV` execution algorithms, and the `best_price` and `depth_aware` routers for combined venues.
- Live sessions with a write-ahead order-intent log in SQLite, reconciliation on startup (`halt`, `adopt`, `flatten`), stop losses kept at the venue, and comparison with a backtest (`gammatrade check`).
- Docker Compose stack with a C++ account-wide risk router that also prevents self-trades, Redis Streams, TimescaleDB, Prometheus, and Grafana.

### AlphaVerify and portfolios

- `gammatrade verify` and its Python API, with 18 checks in four suites (`validity`, `landscape`, `risk`, `stress`).
- Masters' OHLC permutation test, the Deflated Sharpe Ratio, Hansen's SPA and White's Reality Check, purged CSCV for the probability of backtest overfitting, external-data ablation, parameter sensitivity maps, Monte Carlo trade resampling, a stationary block bootstrap, and synthetic stress scenarios.
- Verification of other backtesters through `CallableTarget`, of trade logs through `TradeLogTarget`, and of return series through `ReturnSeriesTarget`, and batch runs of compiled strategies on a C++ thread pool.
- `gammatrade portfolio` with equal-weight, inverse-volatility, minimum-variance, and maximum-Sharpe allocation, a correlation stress test, and HTML reports, and Benjamini-Hochberg false-discovery control in `gammatrade compare --verify`.

[1.0.0]: https://github.com/Salmon46/GammaTrade-Public-Release/releases/tag/v1.0.0
