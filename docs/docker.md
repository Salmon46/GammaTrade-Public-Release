# Docker services

`gammatrade live` runs a whole session in one process, which is the simplest way to trade one strategy. It has one limitation, however: each session knows only its own orders. When several strategies trade the same brokerage account, nothing in a single session can enforce a limit that has to hold for the account as a whole, such as a 20% maximum drawdown across everything.

The Docker Compose stack in the repository solves this by splitting the work into services. Strategies send their orders to a C++ order router, which checks them against account-wide limits before any reaches the broker, and the services exchange messages over Redis Streams. The same stack also brings a database and dashboards.

```bash
git clone https://github.com/Salmon46/GammaTrade-Public-Release.git gammatrade
cd gammatrade
docker compose up -d --build
```

Without any configuration, this starts paper trading of `sma_crossover` on live Coinbase prices for BTC/USD and ETH/USD, with dashboards at <http://localhost:3000>.

![Grafana dashboard with account value, strategy profit, positions, orders, prices, and service health](assets/dashboard.png)

## Services

```mermaid
flowchart LR
    V1["Exchange feed"] --> M["market-data"]
    EXT["External API"] --> O["external-data"]
    M -- "gt:ticks:&lt;source&gt;" --> S["strategy"]
    O -- "gt:external:&lt;source&gt;" --> S
    S -- "gt:orders" --> R["router (C++)"]
    R -- "gt:orders:&lt;venue&gt;" --> E["execution"]
    E <--> V2["Broker or exchange"]
    E -- "gt:updates" --> S
    E -- "gt:updates" --> R
    M & E --> L["logger"] --> DB[("TimescaleDB")]
    DB & P["Prometheus"] --> G["Grafana"]
```

| Service | Does |
| --- | --- |
| `redis` | Carries every message between the services |
| `market-data` | Streams prices from `PRICE_SOURCE` |
| `external-data` | Streams events from an external data adapter; started only with `--profile external` |
| `strategy` | Runs one strategy, Python or compiled C++, on those prices |
| `router` | Checks every order against the account-wide limits and rules, and refuses self-trades |
| `execution` | Places approved orders at `VENUE`, or fills them on a simulated paper account |
| `logger` | Writes prices, fills, and account snapshots to TimescaleDB |
| `timescaledb`, `prometheus`, `grafana` | Storage, metrics, and dashboards |
| `build` | Compiles C++ parts without a local compiler; started only when asked |

Every service is restarted automatically if it stops. The Python services all run from one image, `ghcr.io/salmon46/gammatrade-services`, and the router from `ghcr.io/salmon46/gammatrade-router`; `--build` builds both from the repository.

## Messages

Messages are Protobuf, defined in `proto/gammatrade.proto`.

| Key | Kind | Carries |
| --- | --- | --- |
| `gt:ticks:<source>` | Pub/Sub | Live prices |
| `gt:external:<source>` | Pub/Sub | External data events |
| `gt:orders` | Stream | Orders from strategies to the router |
| `gt:orders:<venue>` | Stream | Approved orders from the router to the execution service |
| `gt:updates` | Stream | What became of each order |
| `gt:order:<id>` | Key, kept 7 days | The latest state of an order |
| `gt:account:<venue>` | Key | The venue's latest equity, cash, exposure, and positions |
| `gt:halt`, `gt:resume` | | Stop and resume new positions across the account |

Orders and updates travel on streams read through consumer groups, so a service that restarts first processes the entries it had not finished. The execution service writes each order's state to Redis before sending it to the venue, and looks up any order whose fate is unknown by its client order id, which makes an order survive a restart of any service at any moment. The router refuses orders older than 15 seconds, and refuses all orders for a venue whose execution service has not reported the account in the last 60 seconds.

Other programs can publish or read on the same keys. `examples/cpp/market_adapter_redis.cpp` is a market data adapter in C++ that publishes ticks without Python. For co-located C++ processes that need lower latency than Redis offers, see [the standalone runner](cpp.md#the-standalone-runner).

## Configuration and custom plugins

Settings go in `.env`, which `docker compose` reads; copy `.env.example` to start. Your own strategies, rules, observers, and adapters go in `strategies/`, which is mounted into every service.

```bash
STRATEGY=strategies/my_strategy.py
STRATEGY_PARAMS={"fast": 10, "slow": 30}
SYMBOLS=BTC/USD,ETH/USD
TIMEFRAME=5m
PRICE_SOURCE=kraken+coinbase
VENUE=alpaca
STRATEGY_RULES=cooldown:minutes=30;strategies/rules.py:NoFridays
```

### Prices and orders

| Variable | Default | Meaning |
| --- | --- | --- |
| `SYMBOLS` | `BTC/USD,ETH/USD` | What to trade |
| `PRICE_SOURCE` | `coinbase` | Where prices come from; any venue, or several joined with `+` |
| `VENUE` | `paper` | `paper` for the simulated account, or a venue name from `gammatrade venues` |
| `REAL_MONEY` | `false` | With `true`, orders go to the venue's real account instead of its paper account or test network |
| `PAPER_CASH` | `100000` | Starting cash of the simulated account |
| `PAPER_COMMISSION_BPS` | `10` | Commission of the simulated account |
| `PAPER_MODEL` | | An execution model for the simulated account, such as `maker_taker:maker_bps=10,taker_bps=25` |

Venue credentials go in the same `.env`, with the names listed in [Venues and routing](venues.md). One execution service places orders at one venue; a combined venue has to assign each symbol to one broker, as in `alpaca[AAPL]+oanda[EUR/USD]`.

### The strategy

| Variable | Default | Meaning |
| --- | --- | --- |
| `STRATEGY` | `sma_crossover` | A built-in name, or a file such as `strategies/my_strategy.py` or `strategies/trend.so:trend` |
| `STRATEGY_PARAMS` | `{}` | Parameters, as JSON |
| `TIMEFRAME` | `1m` | Bar length |
| `STRATEGY_CASH` | `10000` | The strategy's part of the account |
| `STRATEGY_MAX_DAILY_LOSS` | `0.05` | The strategy's own daily loss limit |
| `STRATEGY_MAX_DRAWDOWN` | `0` (off) | The strategy's own drawdown limit |
| `STRATEGY_MAX_LEVERAGE` | `1` | The strategy's own leverage limit |
| `STRATEGY_ALLOW_SHORT` | `false` | Whether the strategy may sell short |
| `STRATEGY_RULES` | | Risk rules, separated by semicolons |
| `STRATEGY_OBSERVERS` | | Observers, separated by semicolons |
| `EXTERNAL_SOURCES` | | External data sources to subscribe to, separated by commas |
| `SESSION` | `<strategy>-<venue>` | The session name, which keeps state apart between strategies |
| `GAMMATRADE_WEBHOOK` | | A Discord, Slack, or Telegram webhook for notifications |

### External data

```bash
EXTERNAL_ADAPTER=open_meteo:latitude=40.71,longitude=-74.01
EXTERNAL_SOURCES=open_meteo
```

```bash
docker compose --profile external up -d
```

`EXTERNAL_ADAPTER` is the part the `external-data` service runs, `open_meteo` by default, and `EXTERNAL_CHANNEL` overrides the name it publishes under, which is the adapter's name otherwise.

### Compiling C++ parts

```bash
docker compose run --rm build strategies/rules.cpp
```

The `build` service runs `gammatrade build` in a container with CMake and a compiler, and writes the library next to the source in `strategies/`. The result is a Linux `.so`, which is what the containers load.

## Running several strategies

```bash
docker compose run -d -e STRATEGY=donchian_breakout -e SESSION=breakout strategy
docker compose run -d -e STRATEGY=strategies/my_strategy.py -e SESSION=mine strategy
```

Each additional strategy is another container of the `strategy` service with its own `SESSION`. They share the market data, the router, and the execution service, so the account-wide limits apply to all of them together. Prometheus scrapes the service named `strategy`, so the dashboards show the strategy started by `docker compose up`; the others still appear in the logger's tables and in the account figures.

## Account-wide limits

Each strategy checks its own limits, as in a single-process session. The router then checks every order again against limits for the whole account, using the engine's risk manager with the account's figures from the execution service:

| Variable | Default | Meaning |
| --- | --- | --- |
| `ACCOUNT_MAX_DRAWDOWN` | `0.2` | Halts new positions 20% below the account's peak |
| `ACCOUNT_MAX_DAILY_LOSS` | `0.05` | Halts new positions for the day after a 5% loss |
| `ACCOUNT_MAX_LEVERAGE` | `1` | Total exposure over equity |
| `ACCOUNT_MAX_ORDERS_PER_SECOND` | `50` | Across all strategies |
| `ACCOUNT_MAX_ORDER_SIZE`, `ACCOUNT_MAX_ORDER_VALUE`, `ACCOUNT_MAX_POSITION_VALUE`, `ACCOUNT_MAX_POSITIONS` | `0` (off) | As in `RiskConfig` |
| `ACCOUNT_ALLOW_SHORT` | `false` | Whether the account may be short |
| `ACCOUNT_RULES` | | Compiled C++ risk rules, such as `strategies/rules.so:daily_entries:most=3` |

The router also refuses an order whose price would cross an opposite order for the same symbol and venue that is still in flight (stop orders aside), since the two would trade against each other at the broker's fees.

### Halting by hand

```bash
docker compose exec strategy python -m gammatrade.services halt "macro event"
docker compose exec strategy python -m gammatrade.services resume
```

`halt` makes the router refuse every new position until `resume`, with the given reason. Orders that reduce positions still go through, so strategies can still close. `resume` also clears the drawdown and daily-loss halts.

## Monitoring

Grafana at <http://localhost:3000> opens on the GammaTrade dashboard, with panels for account value, strategy profit after fees, open positions, orders today, service health, prices, positions, strategy value, the latest orders, prices received per second, the router's time per order, and the time from decision to venue answer. Prometheus is at <http://localhost:9090>. Every Python service and the router export metrics on port 8000 inside the network, all prefixed `gammatrade_`:

| Metric | Meaning |
| --- | --- |
| `gammatrade_price`, `gammatrade_ticks_total`, `gammatrade_tick_delay_seconds`, `gammatrade_reconnects_total` | Market data |
| `gammatrade_external_events_total`, `gammatrade_external_errors_total` | External data |
| `gammatrade_strategy_equity`, `gammatrade_strategy_pnl`, `gammatrade_strategy_position`, `gammatrade_strategy_halted`, `gammatrade_indicator` | Each strategy |
| `gammatrade_orders_total`, `gammatrade_order_seconds` | Orders |
| `gammatrade_account_cash`, `gammatrade_account_equity`, `gammatrade_account_position` | The account |

TimescaleDB, at `localhost:5432` with database, user, and password `gammatrade` by default, holds the history that the dashboards query.

## Security

All published ports are bound to `127.0.0.1`, so nothing is reachable from other machines by default. Grafana allows anonymous viewing, and its admin password is `admin` unless `GRAFANA_PASSWORD` says otherwise. Before making any port reachable from elsewhere, set `GRAFANA_PASSWORD` and `POSTGRES_PASSWORD`, and keep Redis on the private container network, since anything that can write to Redis can place orders.

## Without Docker

The same services run directly with the `services` extra installed and a Redis server available:

```bash
pip install "gammatrade[services]"
python -m gammatrade.services market-data
python -m gammatrade.services strategy
python -m gammatrade.services execution
python -m gammatrade.services logger
```

They read the same environment variables, plus `REDIS_HOST` and `REDIS_PORT`, `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_DB`, `POSTGRES_USER`, and `POSTGRES_PASSWORD`, `METRICS_PORT` (8000), and `LOG_LEVEL`. The router is built from `services/router/` with CMake and needs hiredis, Protobuf, prometheus-cpp, and spdlog.
