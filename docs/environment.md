# Environment variables

Credentials and machine-specific settings are read from the environment rather than from `gammatrade.toml`, so that the settings file can be committed without secrets. The `gammatrade` command also reads a `.env` file in the current folder: each `KEY=value` line is added to the environment unless the variable is already set, which means a variable set in the shell takes precedence over the file. `.env.example` in the repository lists the common ones. Keep `.env` out of version control, and never give an API key permission to withdraw funds.

## GammaTrade

| Variable | Default | Meaning |
| --- | --- | --- |
| `GAMMATRADE_HOME` | `~/.gammatrade` | The folder for cached bars, sessions, and verification records |
| `GAMMATRADE_CORE_LIB` | the bundled library | Path of the C++ core library to load instead |
| `GAMMATRADE_WEBHOOK` | | A Discord, Slack, or Telegram webhook for session notifications, used when neither `--webhook` nor `webhook` in the settings is given |
| `GAMMATRADE_DEBUG` | | When set, errors print a full traceback instead of a one-line message |

## Venues

The details are in [Venues and routing](venues.md).

| Venue | Variables |
| --- | --- |
| Alpaca | `ALPACA_API_KEY`, `ALPACA_API_SECRET`; optional `ALPACA_DATA_FEED` (`iex` or `sip`) and `ALPACA_CRYPTO_FEE_BPS` (25) |
| Interactive Brokers | `IB_HOST` (`127.0.0.1`), `IB_PORT` (7497 paper, 7496 live), `IB_CLIENT_ID` (17) |
| OANDA | `OANDA_API_TOKEN`, `OANDA_ACCOUNT_ID` |
| CCXT exchanges | `<EXCHANGE>_API_KEY` and `<EXCHANGE>_API_SECRET`, such as `KRAKEN_API_KEY`; some exchanges also need `_API_PASSWORD`, `_API_UID`, `_WALLET_ADDRESS`, or `_PRIVATE_KEY` |
| FIX 4.4 | `FIX_HOST`, `FIX_PORT`, `FIX_SENDER_ID`, `FIX_TARGET_ID`, `FIX_USERNAME`, `FIX_PASSWORD`, `FIX_ACCOUNT`, `FIX_USE_TLS`, `FIX_SANDBOX`, `FIX_HEARTBEAT_SEC`, `FIX_SEQ_STORE`, `FIX_RESET_SEQ`, `FIX_INITIAL_CASH`, `FIX_SHORT_SELL_SIDE` |

## Docker services

The services of the Docker stack are configured entirely through the environment. Each variable is described in [Docker services](docker.md#configuration-and-custom-plugins).

| Used by | Variables |
| --- | --- |
| All services | `REDIS_HOST` (`localhost`), `REDIS_PORT` (6379), `LOG_LEVEL` (`INFO`), `METRICS_PORT` (8000) |
| market-data | `SYMBOLS`, `PRICE_SOURCE` |
| external-data | `EXTERNAL_ADAPTER`, `EXTERNAL_CHANNEL` |
| strategy | `STRATEGY`, `STRATEGY_PARAMS`, `STRATEGY_RULES`, `STRATEGY_OBSERVERS`, `STRATEGY_CASH`, `STRATEGY_MAX_DAILY_LOSS`, `STRATEGY_MAX_DRAWDOWN`, `STRATEGY_MAX_LEVERAGE`, `STRATEGY_ALLOW_SHORT`, `EXTERNAL_SOURCES`, `TIMEFRAME`, `SESSION`, `SYMBOLS`, `PRICE_SOURCE`, `VENUE`, `REAL_MONEY` |
| execution | `VENUE`, `REAL_MONEY`, `SYMBOLS`, `PRICE_SOURCE`, `PAPER_CASH`, `PAPER_COMMISSION_BPS`, `PAPER_MODEL` |
| router | `ACCOUNT_MAX_ORDER_SIZE`, `ACCOUNT_MAX_ORDER_VALUE`, `ACCOUNT_MAX_POSITION_VALUE`, `ACCOUNT_MAX_POSITIONS`, `ACCOUNT_MAX_DRAWDOWN`, `ACCOUNT_MAX_DAILY_LOSS`, `ACCOUNT_MAX_LEVERAGE`, `ACCOUNT_MAX_ORDERS_PER_SECOND`, `ACCOUNT_ALLOW_SHORT`, `ACCOUNT_RULES` |
| logger | `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD` |
| docker compose | `GAMMATRADE_VERSION` (image tag), `GRAFANA_PASSWORD`, `POSTGRES_PASSWORD` |
