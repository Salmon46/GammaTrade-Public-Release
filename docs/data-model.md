# Data model

Every component exchanges the same small set of types, defined in `gammatrade.core.models`. They are frozen dataclasses, so a strategy cannot change a bar or a report after the fact, and their numeric enums match the C++ definitions in `cpp/include/gammatrade/types.hpp` one to one.

All times are Unix timestamps in milliseconds, stored as integers. Prices and amounts are floats in the account's currency unless stated otherwise.

## Market data

### `Bar`

Prices over one period.

| Field | Type | Meaning |
| --- | --- | --- |
| `symbol` | `str` | Such as `BTC/USD` or `AAPL` |
| `timestamp_ms` | `int` | When the bar **closed**, not when it opened |
| `open`, `high`, `low`, `close` | `float` | Prices |
| `volume` | `float` | Traded volume, 0 if unknown |

`bar.time` is the closing time as a UTC `datetime`, and `bar.typical` is `(high + low + close) / 3`.

Stamping a bar with its closing time is deliberate. A bar that closes at 10:00 cannot be known before 10:00, so a strategy that receives it at 10:00 has not looked ahead, and an order placed in response can fill no earlier than the next bar.

Timeframes are `1m`, `5m`, `15m`, `30m`, `1h`, `4h`, and `1d`. Daily bars end at 00:00 UTC.

### `Tick`

A trade, or a change in the best prices, as live sessions receive them.

| Field | Type | Meaning |
| --- | --- | --- |
| `symbol` | `str` | |
| `price` | `float` | Last traded price |
| `timestamp_ms` | `int` | |
| `bid`, `ask` | `float` | Best prices, 0 if unknown |
| `volume` | `float` | |

### `OrderBook` and `BookLevel`

A Level-2 snapshot. `bids` are sorted from the highest price down and `asks` from the lowest price up; each level is a `BookLevel(price, quantity)`.

| Member | Meaning |
| --- | --- |
| `best_bid`, `best_ask` | Top of the book, 0 if that side is empty |
| `mid_price` | Midpoint of the best prices |
| `spread`, `spread_bps` | Best ask minus best bid, absolute and in basis points of the midpoint |
| `imbalance(depth=5)` | `(bid volume - ask volume) / total` over the top `depth` levels, from -1 to +1 |
| `walk(side, quantity)` | Walks the opposite side for `quantity` and returns `(filled_quantity, vwap)` |
| `sequence` | The venue's sequence number, for gap detection |

Books passed to the C++ engine and to compiled strategies carry at most 20 levels per side.

### `DataEvent`

An observation from a source other than prices, such as weather, a macro series, or a sentiment score.

| Field | Type | Meaning |
| --- | --- | --- |
| `source` | `str` | Name of the source |
| `timestamp_ms` | `int` | When the observation became known |
| `values` | `dict[str, Any]` | Numbers, booleans, or text |

## Orders

### `Order`

| Field | Default | Meaning |
| --- | --- | --- |
| `client_order_id` | | Unique id, set by the strategy helpers |
| `symbol`, `side`, `quantity` | | `quantity` is always positive; `side` says the direction |
| `type` | `MARKET` | `MARKET`, `LIMIT`, `STOP`, or `STOP_LIMIT` |
| `time_in_force` | `GTC` | `GTC`, `DAY`, `IOC`, or `FOK` |
| `limit_price`, `stop_price` | `0.0` | Required by the order types that use them |
| `reduce_only` | `False` | May only shrink a position |
| `post_only` | `False` | A limit order that is refused if it would fill at once |
| `exits` | none | Stop loss, take profit, and trailing stop for the position it opens |
| `created_ms` | `0` | When the strategy sent it |

Orders that the engine returns, such as those from `Strategy.open_orders()`, also carry `status`, `filled_quantity`, `average_price`, `commission`, `triggered` (for stop orders), and `is_exit`. `order.remaining` is the quantity still open.

Strategies rarely build an `Order` themselves. `Strategy.buy`, `sell`, and `close` choose the type from the arguments, as [Writing strategies](strategies.md#orders) describes.

### Enums

| Enum | Values |
| --- | --- |
| `Side` | `BUY = 1`, `SELL = 2`; `side.sign` is +1 or -1 |
| `OrderType` | `MARKET = 0`, `LIMIT = 1`, `STOP = 2`, `STOP_LIMIT = 3` |
| `TimeInForce` | `DAY = 0`, `GTC = 1` (good until cancelled), `IOC = 2` (fill what is possible at once, cancel the rest), `FOK = 3` (fill completely at once, or cancel) |
| `OrderStatus` | `PENDING`, `SUBMITTED`, `PARTIAL_FILL`, `FILLED`, `CANCELLED`, `REJECTED`, `EXPIRED`; `status.is_final` is true from `FILLED` on |

### `Report`

Every change to an order produces a `Report`, which `Strategy.on_order` receives: acceptance, each fill, cancellation, expiry, or refusal.

| Field | Meaning |
| --- | --- |
| `client_order_id`, `symbol`, `side`, `status`, `quantity` | The order |
| `filled_quantity`, `average_price` | Totals over all fills so far |
| `last_quantity`, `last_price` | This fill only |
| `commission` | Of this fill only |
| `realized_pnl` | Of this fill only, before commission |
| `timestamp_ms` | |
| `reject_reason` | A `RejectReason`, or `NONE` |
| `is_exit` | True if a stop loss, take profit, or trailing stop caused it |
| `message` | A human-readable explanation, such as `stop loss` or the reason for a refusal |

### `RejectReason`

| Value | Cause |
| --- | --- |
| `HALTED` | Trading is halted by the drawdown or daily-loss limit, or by hand |
| `INVALID_ORDER` | Missing prices, a non-positive quantity, exits on the wrong side of the price, a reused id |
| `NO_PRICE` | No price for the symbol yet |
| `MAX_ORDER_SIZE`, `MAX_ORDER_VALUE`, `MAX_POSITION_VALUE`, `MAX_POSITIONS` | The corresponding `RiskConfig` limit |
| `RATE_LIMIT` | More than `max_orders_per_second` |
| `SHORT_NOT_ALLOWED` | A sale beyond the position while `allow_short` is off |
| `INSUFFICIENT_FUNDS` | Exposure would exceed `equity * max_leverage` |
| `NOTHING_TO_REDUCE` | A reduce-only order without a position to reduce |
| `VENUE` | The broker or exchange refused it |
| `RULE` | A `RiskRule` refused it |
| `POST_ONLY` | A post-only limit order would have crossed the book |
| `MIN_NOTIONAL` | Below the instrument's minimum order value |
| `PRICE_COLLAR` | A limit price too far from the reference price |
| `STALE_DATA` | The last price is older than `max_staleness_ms` |
| `SELF_TRADE` | Reserved for self-trade prevention. The Docker order router refuses such orders with a message that starts with `self-trade prevention` |

## Account

### `Position`

| Member | Meaning |
| --- | --- |
| `symbol` | |
| `quantity` | Negative when short, 0 when flat |
| `average_price` | Average entry price |
| `realized_pnl` | Realized so far in this symbol |
| `last_price` | Latest known price |
| `exits` | Current stop loss, take profit, and trailing stop |
| `best_price` | Best price since entry, which the trailing stop follows |
| `is_open`, `value`, `unrealized_pnl` | Derived values |
| `stop_price` | The active stop level: the fixed stop or the trailing stop, whichever is closer to the price |

### `Portfolio`

A snapshot of the account: `initial_cash`, `cash`, `equity`, `peak_equity`, `realized_pnl`, `unrealized_pnl`, `commission`, `drawdown` and `max_drawdown` (fractions of the peak), counts of `orders`, `fills`, and `rejects`, and the halt state (`halted`, `halted_today`, `halt_reason`).

## Configuration types

`CostConfig`, `RiskConfig`, and `InstrumentSpec` configure the engine. Their fields are listed in [Orders and fills](orders-and-fills.md) and in [Configuration](configuration.md). All three validate themselves on creation, so an impossible setting, such as a negative fee or a drawdown limit written as `20` instead of `0.2`, fails before any data is downloaded.
