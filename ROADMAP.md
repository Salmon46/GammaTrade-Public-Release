# Roadmap

This is the work planned for GammaTrade 1.1 and later. Nothing here is promised for a particular date. To propose a change or follow its progress, open an [issue](https://github.com/Salmon46/GammaTrade-Public-Release/issues).

## Engine and accounting (1.1)

- Perpetual futures and margined derivatives in the engine: funding-rate accrual, isolated and cross margin, and liquidation at the maintenance margin.
- Wallets in several currencies, with positions in pairs such as EUR/JPY or BTC/ETH valued in the account currency.
- One-cancels-other and bracket orders linked in the matching engine.

## Data and adapters

- A historical catalog on Parquet, Arrow, or DuckDB for large tick and order-book datasets.
- Corporate actions for stocks (splits, dividends, and symbol changes) and universes without survivorship bias.
- More built-in external data adapters: FRED macroeconomic series, economic calendars, on-chain flows, and news.
- Market data over FIX 4.4 (`35=V`, `35=W`, `35=X`), next to the order messages that exist already.
- Tests of paper accounts and test networks on more CCXT exchanges: Coinbase, Kraken, Binance, OKX, Bybit, and KuCoin.

## AlphaVerify and operations

- Continuous fuzzing of the FIX parser and the engine with libFuzzer or OSS-Fuzz, in addition to the current fuzz and Hypothesis property tests.
- An optional web interface for AlphaVerify records, portfolio reports, and the Redis telemetry of the Docker stack.
