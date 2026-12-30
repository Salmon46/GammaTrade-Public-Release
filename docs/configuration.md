# Configuration

The `gammatrade` command reads its settings from `gammatrade.toml` in the current folder, or from the file given with `-c`. Every setting is optional. Options on the command line take precedence over the file, and the file over the defaults below. `gammatrade new` writes a starting file:

```toml
# Settings for the gammatrade command in this folder. Options on the command line win.
strategy = "trend.py"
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

The file is checked completely when it is read, before any prices are downloaded. An unknown name or a value of the wrong type is an error that names the setting and lists the valid ones, so a misspelt limit cannot be silently ignored. Integers are accepted where a number is expected.

## Top level

| Setting | Default | Meaning |
| --- | --- | --- |
| `strategy` | `"sma_crossover"` | A built-in name, a file, a module, or a compiled library; see [Loading a strategy](strategies.md#loading-a-strategy) |
| `symbols` | `["BTC/USD"]` | What to trade; duplicates are removed |
| `source` | `"coinbase"` | Where prices come from |
| `venue` | the source | Where `gammatrade live` places orders. If `source` is not set, `venue` is used for prices too |
| `router` | `"first"` | Picks the venue of each new position in a combined venue |
| `timeframe` | `"1h"` | `1m`, `5m`, `15m`, `30m`, `1h`, `4h`, or `1d` |
| `start`, `end` | 180 days ago, now | The period of a backtest, as `"2026-01-31"` or a TOML date |
| `webhook` | | A Discord, Slack, or Telegram webhook for session notifications |
| `require_verified` | `false` | Refuses `--real-money` until a matching AlphaVerify record passed; see [the real-money gate](verify.md#records-and-the-real-money-gate) |
| `checks` | all | The AlphaVerify checks to run, as parts |
| `observers` | | Session observers, as parts |
| `external` | | External data adapters, as parts |

When the command line names a different strategy from the file, the file's `[params]` and `[grid]` are not used, since they belong to the other strategy.

## `[params]`

Parameter values for the strategy, such as `fast = 12`. Names must be parameters of the strategy.

## `[grid]`

The values `gammatrade optimize` tries, and that `gammatrade verify` takes into account as the search that was done. Each entry is a list, `fast = [6, 12, 24]`, or text in the same form as `--grid`: `"5,10,20"`, or a range `"5:50:5"` written as first, last, and step.

## `[costs]`

The fields of `CostConfig`. See [Costs](orders-and-fills.md#costs).

| Setting | Default | Meaning |
| --- | --- | --- |
| `cash` | `100000` | Starting cash; in a session, the strategy's part of the account |
| `commission_bps` | `5` | Commission in hundredths of a percent of the traded value |
| `slippage_bps` | `2` | Slippage on market and stop orders |
| `max_volume_share` | `0` (off) | The largest part of a bar's volume one order can take |
| `borrow_rate` | `0` | Yearly rate for short positions and borrowed money, `0.05` being 5% |
| `latency_ms` | `0` | Time until a new order reaches the market |
| `factor` | `1` | Multiplies commission and slippage |
| `model` | | An execution model, as a part |

## `[risk]`

The fields of `RiskConfig`. See [Risk checks](orders-and-fills.md#risk-checks). A limit of 0 is off.

| Setting | Default | Meaning |
| --- | --- | --- |
| `max_order_size` | `0` | In units of the asset |
| `max_order_value` | `0` | In the account currency |
| `max_position_value` | `0` | In the account currency |
| `max_drawdown` | `0` | `0.2` stops trading for good once 20% below the peak |
| `max_daily_loss` | `0` | `0.05` stops trading until 00:00 UTC once down 5% on the day |
| `max_leverage` | `1` | Exposure over equity |
| `max_positions` | `0` | Open positions at once |
| `max_orders_per_second` | `0` | Orders per second |
| `allow_short` | `false` | Whether short positions are allowed |
| `max_price_deviation_pct` | `0` | Refuses limit and stop-limit orders whose limit price is further than this from the last price, `0.05` being 5% |
| `max_staleness_ms` | `0` | Refuses opening orders when the last price is older than this |
| `rules` | | Risk rules, as a list of parts |

`gammatrade live` and `gammatrade paper` add two defaults unless the file sets them: a `max_orders_per_second` of 10 times the number of symbols, to stop a runaway strategy, and, on a broker, a `max_daily_loss` of 0.05.

## `[instruments]`

Trading rules for each symbol, the fields of `InstrumentSpec`. See [Instrument rules](orders-and-fills.md#instrument-rules).

```toml
[instruments."BTC/USD"]
tick_size = 0.01
lot_size = 0.00001
min_notional = 10
maker_fee_bps = 10
taker_fee_bps = 25
```

| Setting | Default | Meaning |
| --- | --- | --- |
| `tick_size` | `0` | Price increment |
| `lot_size` | `0` | Quantity increment |
| `min_notional` | `0` | Smallest order value |
| `maker_fee_bps`, `taker_fee_bps` | `commission_bps` | Fees for orders that wait in the book and orders that take from it |

## Parts in the file

Settings that take a part, such as `model`, `rules`, `router`, `checks`, `observers`, and `external`, accept the same text as the command line, or a table with the part's name under `use`. A table is the only way to give a value that itself contains commas:

```toml
external = ["csv_events:path=macro.csv,source=macro"]
checks = ["permutation:runs=500", "costs"]

[costs]
model = { use = "maker_taker", maker_bps = 10, taker_bps = 25 }

[risk]
max_drawdown = 0.2
rules = ["cooldown:minutes=30", { use = "rules.py:NoFridays" }]
```

Paths in the file are relative to the folder the command runs in.
