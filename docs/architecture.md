# Architecture

GammaTrade separates what a strategy decides from how its orders are carried out. A strategy only sees bars, ticks, order books, external data, and reports about its own orders. Everything between its decision and the market, such as risk limits, fills, fees, and accounting, belongs to one C++17 engine. Because that engine is the same object in a backtest, a paper session, and a live session, a strategy cannot behave differently in production merely because the simulation was looser than reality.

## Components

```mermaid
flowchart LR
    subgraph inputs[Inputs]
        M["MarketAdapter / Venue<br/>bars, ticks, L2 books"]
        X["ExternalAdapter<br/>DataEvent"]
    end
    S["Strategy<br/>Python or C++ plugin"]
    subgraph core[C++ engine]
        R["Risk checks<br/>RiskConfig + RiskRule"]
        F["Fills<br/>CostConfig + ExecutionModel"]
        A["Accounting<br/>positions, cash, P&L"]
    end
    V["ExecutionAdapter / Venue<br/>broker or exchange"]
    M --> S
    X --> S
    S -- "Order" --> R
    R --> F
    F --> A
    A -- "Report" --> S
    R -- "live only" --> V
    V -- "fills and status" --> A
```

| Component | Interface | Written in | Described in |
| --- | --- | --- | --- |
| Market data | `MarketAdapter`, `Venue` | Python | [Market and external data](data.md) |
| External data | `ExternalAdapter` | Python | [Market and external data](data.md#external-data) |
| Strategy | `Strategy` | Python, C++ | [Writing strategies](strategies.md) |
| Risk rules | `RiskConfig`, `RiskRule` | Python, C++ | [Orders and fills](orders-and-fills.md#risk-checks) |
| Fees, slippage, fills | `CostConfig`, `ExecutionModel` | Python, C++ | [Orders and fills](orders-and-fills.md#costs) |
| Matching and accounting | `Engine` | C++ | [Orders and fills](orders-and-fills.md) |
| Brokers and exchanges | `ExecutionAdapter`, `Venue` | Python (FIX 4.4 codec in C++) | [Venues and routing](venues.md) |
| Order routing | `Router` | Python | [Venues and routing](venues.md#routing-across-brokers) |
| Verification | `Lab`, `Check`, `VerificationTarget` | Python, C++ batch runner | [AlphaVerify](verify.md) |
| Session observers | `Observer` | Python | [Paper and live trading](live.md#observers-and-notifications) |

A `Venue` is both a `MarketAdapter` and an `ExecutionAdapter`, since most brokers provide prices and take orders. A data-only provider such as Yahoo Finance implements only the market-data half.

## The engine's three modes

The engine is created with two flags that decide who fills orders.

| Mode | Created by | Who fills orders | When |
| --- | --- | --- | --- |
| Backtest | `backtest()`, `gammatrade backtest` | The engine | From the next bar's prices |
| Paper | `gammatrade paper` | The engine | At the next live tick |
| Live | `gammatrade live` | The venue | Whenever the venue reports a fill |

In live mode the engine still checks every order before it is sent, and it books whatever the venue reports through `Engine.venue_update`. Positions, cash, realized P&L, drawdown, and the risk limits are therefore computed the same way in all three modes.

## The C++ core

The core lives in `cpp/` and is compiled into a shared library, `gammatrade_core` (`.dll`, `.so`, or `.dylib`). Python loads it with `ctypes` through the plain C interface in `cpp/include/gammatrade/c_api.h`. A plain C ABI was chosen over a Python extension module because it keeps one binary valid across Python versions and lets non-Python programs, such as the standalone runner and the order router, link the same code.

| Source | Contents |
| --- | --- |
| `src/engine.cpp`, `include/gammatrade/engine.hpp` | Matching, exits, accounting, margin calls, borrow costs |
| `src/risk_manager.cpp`, `include/gammatrade/risk_manager.hpp` | Pre-trade limits, drawdown and daily-loss halts, rate limiting |
| `include/gammatrade/order_book.hpp` | Level-2 book with incremental updates and sequence-gap detection |
| `src/plugins.cpp`, `include/gammatrade/plugin.h` | Loading compiled strategies, risk rules, and execution models |
| `src/batch.cpp` | Many backtests of a compiled strategy on a thread pool, for AlphaVerify |
| `src/fix44.cpp`, `include/gammatrade/fix/fix44.hpp` | FIX 4.4 encoding, decoding, and session state |
| `include/gammatrade/ipc/` | A lock-free single-producer, single-consumer ring and a shared-memory channel |
| `include/gammatrade/sdk.hpp` | The header-only SDK for writing plugins |

The library checks its ABI version when it is loaded, so a Python package and a core from different releases refuse to work together instead of misreading each other's structures.

## Python and C++ strategies

A Python strategy runs in the Python process, and the engine calls back into it once per bar. A compiled C++ strategy is different: `backtest()` hands the whole bar series to `gt_backtest`, which runs the strategy inside the engine without returning to Python until the end. This is why a compiled port of the same strategy runs about eight times faster on the same bars (see [Performance](performance.md)).

AlphaVerify goes one step further for compiled strategies. When the strategy is a compiled plugin and the run uses no risk rules, no execution model, and no instrument specs, `gt_batch_backtest` runs the verification scenarios across a C++ thread pool. The synthetic stress scenarios and the external-data ablations are the exception, and like every run of a Python strategy they are spread over Python worker processes instead.

## Parts and how they are found

Strategies, risk rules, execution models, external adapters, routers, observers, verification checks, and venues are all *parts*, and every kind is chosen the same way:

| Form | Example | Meaning |
| --- | --- | --- |
| Name | `cooldown` | A built-in part, or one registered by an installed package |
| Name with parameters | `cooldown:minutes=30` | The same, with parameters separated by commas |
| File | `rules.py` or `rules.py:NoFridays` | A class from a Python file; the class name is needed if the file has several |
| Module | `mypackage.rules:NoFridays` | A class from an importable module |
| Compiled library | `rules.so:daily_entries` | A plugin from a C++ library (`.dll`, `.so`, or `.dylib`) |

In `gammatrade.toml` a part can also be a table with a `use` key, for example `{ use = "cooldown", minutes = 30 }`. Parameters given as text, such as `minutes=30` on the command line, are converted to the type of the parameter's default value.

Installed packages register parts through entry points in groups named `gammatrade.strategies`, `gammatrade.risk_rules`, `gammatrade.execution_models`, `gammatrade.external_adapters`, `gammatrade.routers`, `gammatrade.checks`, `gammatrade.observers`, and `gammatrade.venues`. [Extending GammaTrade](extending.md) shows how.

## Ways to run

GammaTrade can run in three shapes. A Python strategy works in the first and the third, and a compiled C++ strategy in all three.

**One Python process.** The `gammatrade` command and the Python API run everything in one process: data, strategy, engine, and venue connection. This is the normal way to research, verify, and trade a single strategy.

**The standalone C++ runner.** `services/runner/` builds `gammatrade_runner`, a program that loads a compiled strategy and replays a CSV file, or reads market events from a shared-memory ring and writes order signals to another. It needs no Python at all. See [C++ strategies and parity](cpp.md#the-standalone-runner).

**Distributed services.** `docker-compose.yml` splits the work into services: market data, external data, one or more strategies, an account-wide order router written in C++, execution, and a logger. They communicate through Redis Streams with Protobuf messages defined in `proto/gammatrade.proto`. This shape exists for running several strategies against one brokerage account, where a limit such as the maximum drawdown has to hold for the account as a whole. See [Docker services](docker.md).

## Repository layout

```text
gammatrade/            Python package
  core/                engine wrapper, data types, risk rules and execution models
  backtest/            backtester, metrics, optimizer, HTML report
  verify/              AlphaVerify checks, targets, PortfolioLab
  live/                paper and live sessions, session store, observers
  venues/              venue adapters, combined venues, routers
  adapters/            MarketAdapter, ExternalAdapter, ExecutionAdapter
  data/                bar loading, CSV, cache
  services/            Docker services and Redis transport
  execution/           TWAP, VWAP, and POV execution algorithms
  strategy.py          the Strategy base class and strategy loading
  strategies.py        the built-in example strategies
  indicators.py        streaming indicators
  plugins.py           how parts are found by name, file, or entry point
  native.py            compiled C++ strategies and gammatrade build
  parity.py            Python and C++ parity checks and timing
  config.py            gammatrade.toml and .env
  cli.py               the gammatrade command
cpp/                   C++ core, SDK headers, C++ tests
services/router/       account-wide C++ order router
services/runner/       standalone C++ strategy runner
proto/                 Protobuf messages for the services
deploy/                Dockerfiles, Prometheus and Grafana configuration
examples/              example strategies in Python and C++
strategies/            mounted into the Docker services for your own parts
scripts/               benchmark suite and Protobuf code generation
docs/                  this documentation
tests/                 Python tests, including Docker integration tests
```
