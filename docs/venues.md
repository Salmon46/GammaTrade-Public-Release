# Venues and routing

A *venue* is a broker, an exchange, or a data provider. Each one implements the same interface, so a strategy runs unchanged whether its prices come from Coinbase or Yahoo Finance and whether its orders go to Alpaca or Kraken. `gammatrade venues` lists the built-in ones and a selection of crypto exchanges, and `gammatrade venues --all` lists every exchange CCXT supports.

## Overview

| Venue | Markets | Historical bars | Live prices | Trading | Status |
| --- | --- | --- | --- | --- | --- |
| `alpaca` | US stocks, crypto | Yes | Yes | Paper and live accounts | Verified on a paper account |
| `ib` | Stocks, currencies, crypto | Yes | Yes | Paper and live accounts | Verified on a paper account (stocks and currencies) |
| `oanda` | Currencies, metals | Yes | Yes | Practice and live accounts | Verified on a practice account |
| CCXT exchanges | Crypto spot | Yes | Yes, with L2 books | Test networks and live accounts | Integrated; live verification ongoing |
| `fix44` | Depends on the gateway | No | No | FIX 4.4 over TCP or TLS | Experimental |
| `yahoo` | Stocks, indices, currencies, crypto | Yes | No | No | Historical data only |

The *Status* column describes how far each adapter has been tested against the real service, beyond the automated tests in the repository, which use simulated venues. Report any problem you meet on a venue as an [issue](https://github.com/Salmon46/GammaTrade-Public-Release/issues).

Every venue trades on its paper account, practice account, or test network unless `--real-money` is given. Credentials come from environment variables, which can also be set in a `.env` file in the current folder; variables already set in the environment take precedence over the file. `.env.example` in the repository lists all of them.

## Symbols

Symbols are written the same way on every venue:

| Kind | Form | Examples |
| --- | --- | --- |
| Stocks and ETFs | The ticker | `AAPL`, `SPY` |
| Currency pairs | `BASE/QUOTE` | `EUR/USD`, `USD/JPY` |
| Crypto | `BASE/QUOTE` | `BTC/USD`, `ETH/USDT` |

Each adapter translates them; for example, Yahoo Finance calls `BTC/USD` `BTC-USD` and `EUR/USD` `EURUSD=X`.

## Alpaca

US stocks and ETFs, and crypto. Install with the `alpaca` extra.

| Variable | Meaning |
| --- | --- |
| `ALPACA_API_KEY`, `ALPACA_API_SECRET` | The keys; a free paper account has both |
| `ALPACA_DATA_FEED` | `iex` (free, the default) or `sip` (paid, all US exchanges) |
| `ALPACA_CRYPTO_FEE_BPS` | Your crypto fee in basis points, 25 by default |

- Stock prices are adjusted for splits and dividends; see [the cache](data.md#the-cache).
- Post-only orders are not supported.
- Crypto has stop-limit orders but no plain stop orders. Stop losses use stop orders for stocks and stop-limit orders for crypto.
- A stop loss for less than one share is cancelled by Alpaca at the end of the trading day, and the session warns about it when it stops.

## Interactive Brokers

Stocks (routed through SMART in USD), currencies, and crypto (through PAXOS). Install with the `ib` extra, and run Trader Workstation or IB Gateway with API access turned on.

| Variable | Default | Meaning |
| --- | --- | --- |
| `IB_HOST` | `127.0.0.1` | Where TWS or the gateway runs |
| `IB_PORT` | `7497` paper, `7496` live | TWS uses 7497 and 7496; IB Gateway uses 4002 for paper and 4001 for live |
| `IB_CLIENT_ID` | `17` | The API client id |

- The session checks that the port belongs to the kind of account it expects, and refuses a live port without `--real-money`.
- `IB_CLIENT_ID` has to differ between programs connected at the same time, and should stay the same between runs, since IB ties orders to the client id.
- Stop losses are stop orders for stocks and currencies. Crypto at IB accepts only market and limit orders, so stop losses for crypto are watched by the session.
- Prices are rounded to the contract's minimum tick.

## OANDA

Currencies and metals through OANDA's v20 API. Install with the `oanda` extra.

| Variable | Meaning |
| --- | --- |
| `OANDA_API_TOKEN` | The API token; a free practice account has one |
| `OANDA_ACCOUNT_ID` | The account id |

- Quantities are in units of the first currency and are rounded to whole units.
- Only pairs quoted in the account's own currency are supported, so a USD account can trade `EUR/USD` but not `EUR/GBP`.
- Market, limit, and stop orders are supported; post-only orders are not. Stop losses are stop orders.

## CCXT exchanges

Any exchange that [CCXT](https://github.com/ccxt/ccxt) supports for spot trading, about a hundred in total, by its CCXT name: `kraken`, `coinbase`, `binance`, `okx`, `bybit`, and so on. Prices and historical bars need no account. Bitstamp and Gemini are left out, since Gemini has no market orders and Bitstamp cannot look up an order after a lost reply, which reconciliation depends on.

Keys are read from variables named after the exchange:

| Variable | Used by |
| --- | --- |
| `{EXCHANGE}_API_KEY`, `{EXCHANGE}_API_SECRET` | Most exchanges, for example `KRAKEN_API_KEY` |
| `{EXCHANGE}_API_PASSWORD` | Exchanges with a passphrase, such as OKX and KuCoin |
| `{EXCHANGE}_API_UID` | Exchanges that need a user id |
| `{EXCHANGE}_WALLET_ADDRESS`, `{EXCHANGE}_PRIVATE_KEY` | Wallet-based exchanges such as Hyperliquid |

A private key can be written on one line with `\n` for its line breaks. The error message names any variable that the exchange needs and that is missing.

- Without `--real-money`, the exchange's test network is used. An exchange without one is refused, with a suggestion to use `gammatrade paper` instead.
- Only spot markets are traded, and all symbols of a session must share one quote currency, since that currency is the session's cash.
- Market and limit orders are supported, and post-only limit orders where the exchange has them. The strategy's own stop orders are watched by the session.
- Stop losses are kept at the exchange on Binance, Binance US, and Coinbase (as stop-limit orders) and on Kraken (as stop orders), for long positions. On other exchanges the session watches them.
- `--stream-books` streams Level-2 order books through CCXT Pro.

## FIX 4.4

A generic FIX 4.4 order-entry adapter. It sends orders and receives execution reports but provides no prices, so it is combined with a price source: `--source coinbase --venue fix44`. Message encoding, sequence numbers, and resend handling are implemented in C++ (`cpp/src/fix44.cpp`).

| Variable | Default | Meaning |
| --- | --- | --- |
| `FIX_HOST`, `FIX_PORT` | `127.0.0.1`, `9878` | The acceptor |
| `FIX_SENDER_ID`, `FIX_TARGET_ID` | `GAMMATRADE`, `ACCEPTOR` | SenderCompID and TargetCompID |
| `FIX_HEARTBEAT_SEC` | `30` | Heartbeat interval |
| `FIX_USE_TLS` | off | Connect with TLS |
| `FIX_USERNAME`, `FIX_PASSWORD`, `FIX_ACCOUNT` | | Logon credentials and account, if the gateway needs them |
| `FIX_RESET_SEQ` | off | Reset sequence numbers at logon |
| `FIX_SEQ_STORE` | | File that keeps sequence numbers between runs |
| `FIX_SHORT_SELL_SIDE` | off | Send short sales with side 5 (sell short) |
| `FIX_INITIAL_CASH` | | The cash to start the session's accounting with |
| `FIX_SANDBOX` | off | Confirms that a non-local host is a test gateway |

The adapter supports new orders (35=D), cancels (35=F), replaces (35=G), and status requests (35=H), and reads execution reports (35=8). A FIX gateway has no standard test endpoint, so a host other than the local machine is refused without `--real-money` unless `FIX_SANDBOX=1` says it is a test gateway. FIX also has no standard way to report balances, so the session cannot reconcile positions with the account; only `--reconcile-policy halt` works, and the session warns that positions have to be checked at the gateway. The adapter has been tested against a local acceptor only.

## Yahoo Finance

Historical bars for stocks, indices, currencies, and crypto, without an account. Install with the `yahoo` extra. It cannot trade or stream prices, so it serves backtests, optimization, and verification.

| Timeframe | Available history |
| --- | --- |
| `1m` | 7 days |
| `5m`, `15m`, `30m` | 59 days |
| `1h`, `4h` | 729 days |
| `1d` | Unlimited |

`4h` bars are built from hourly ones. Prices are adjusted for splits and dividends.

## Stop losses

Where a live session keeps each position's stop loss, as described in [Paper and live trading](live.md#stop-losses-at-the-venue):

| Venue | Stop loss at the venue |
| --- | --- |
| `alpaca` | Stop order for stocks, stop-limit for crypto. Under one share, only until the end of the day |
| `ib` | Stop order, except for crypto |
| `oanda` | Stop order |
| `binance`, `binanceus`, `coinbase` | Stop-limit order, for long positions |
| `kraken` | Stop order, for long positions |
| Other CCXT exchanges | None; the session watches the stop |
| `fix44` | None; the session watches the stop |

## Several venues at once

Venues can be combined with `+`:

```bash
gammatrade paper --source kraken+coinbase --symbols BTC/USD                          # prices from Kraken, Coinbase while Kraken is down
gammatrade live --venue "alpaca[AAPL,SPY]+kraken[BTC/USD]" --symbols AAPL,SPY,BTC/USD --cash 2000
gammatrade live --venue kraken+coinbase --router best_price --symbols BTC/USD --cash 500
```

Prices for each symbol come from the first venue that has it, and from the next one while the first has been silent for 30 seconds. Symbols in square brackets assign a symbol to particular venues; a venue without brackets takes all of them.

A *router* chooses which venue gets each new position. The position then stays at that venue until it is closed, so that its stop loss and its closing order go to the place that holds it. A venue that failed to answer is skipped for 60 seconds.

### Routing across brokers

| Router | Parameters | Chooses |
| --- | --- | --- |
| `first` (default) | | The first venue in the list that can be reached |
| `best_price` | `fees_bps`, `max_age_seconds=10` | The best top-of-book price after fees, or the first venue if quotes are missing or older than `max_age_seconds` |
| `depth_aware` | `fees_bps`, `max_age_seconds=10` | The lowest fee-adjusted average price for the whole order, by walking each venue's Level-2 book; it prefers a venue that can fill the order completely |

`fees_bps` is written as `"kraken=26, coinbase=60"`. Since parameters on the command line are separated by commas, fees for more than one venue go in `gammatrade.toml`:

```toml
venue = "kraken+coinbase"
router = { use = "best_price", fees_bps = "kraken=26, coinbase=60" }
```

`depth_aware` keeps books up to date for routing even when the strategy does not ask for `--stream-books`. It also has a `split(order, offers)` method that divides an order across venues by the cheapest marginal book level; sessions do not use it, but it is available from Python.

A router is a part like any other, so a custom one is a subclass of `gammatrade.venues.Router` with a `choose(order, offers)` method that returns a venue name; see [Extending GammaTrade](extending.md#routers).

## From Python

```python
from gammatrade.venues import create_venue

kraken = create_venue("kraken")  # test network for trading
alpaca = create_venue("alpaca", sandbox=False)  # the real account
both = create_venue("kraken+coinbase", router="best_price")
bars = kraken.fetch_bars("BTC/USD", "1h", start_ms, end_ms)
```

A venue from a file is named `venue.py` or `venue.py:Class`; if its class takes a `sandbox` argument, it receives it. [Extending GammaTrade](extending.md#venues) shows how to write one.
