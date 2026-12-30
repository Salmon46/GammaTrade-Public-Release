# Orders and fills

A backtest is only as trustworthy as its fill model. If a simulator fills a stop loss at the stop price when the market gapped through it, or lets a buy order use money that is already committed to another, every result it produces is slightly too good, and those errors compound. This page therefore describes exactly what the engine does with an order, from the moment a strategy sends it to the moment it is filled, refused, or cancelled. The rules are implemented in `cpp/src/engine.cpp` and `cpp/src/risk_manager.cpp`.

## Life of an order

```mermaid
flowchart TD
    A["Strategy.buy / sell / close"] --> B{"Valid order?"}
    B -- no --> R["REJECTED"]
    B -- yes --> C{"Risk checks"}
    C -- refused --> R
    C -- approved --> D{"Mode"}
    D -- "backtest or paper" --> E["Waits in the engine's book"]
    D -- live --> F["Sent to the venue"]
    E --> G["FILLED / PARTIAL_FILL / CANCELLED / EXPIRED"]
    F --> G
```

Every step produces a `Report`, which reaches `Strategy.on_order`. A refusal is a report with status `REJECTED` and a `reject_reason`; it is not an exception, so a strategy can inspect it and carry on.

## Validation

Before any limit is checked, the engine refuses orders that make no sense:

- a client order id that is already in use;
- a `LIMIT` or `STOP_LIMIT` order without a positive limit price, or a `STOP` or `STOP_LIMIT` order without a positive stop price;
- `post_only` on anything but a `LIMIT` order;
- a stop loss on the wrong side of the price (below it for a buy, above it for a sell), or a take profit on the wrong side.

If the symbol has an [`InstrumentSpec`](#instrument-rules), the quantity is rounded down to the lot size and the prices to the tick size first. A quantity that rounds to zero is refused.

Two more rules apply to sales. A `reduce_only` order without a position to reduce is refused, and one that is larger than the position is cut to the position's size. When short selling is off, a sale larger than a long position is likewise cut to the position, so a long-only strategy cannot go short by accident, and a sale without any position is refused by the risk checks below.

## Risk checks

Risk checks apply only to the part of an order that **opens or increases** a position. An order that only reduces or closes a position always passes, even when trading is halted, because a limit that could trap a strategy in a losing position would make the loss worse instead of limiting it.

The checks run in this order, and the first one that fails decides the reason:

| Check | Setting | Reject reason |
| --- | --- | --- |
| There is a price for the symbol | | `NO_PRICE` |
| The last price is recent enough | `max_staleness_ms` | `STALE_DATA` |
| A limit price is close enough to the last price | `max_price_deviation_pct` | `PRICE_COLLAR` |
| Trading is not halted | `max_drawdown`, `max_daily_loss` | `HALTED` |
| Short selling is allowed, for a sale that would open a short position | `allow_short` | `SHORT_NOT_ALLOWED` |
| Quantity | `max_order_size` | `MAX_ORDER_SIZE` |
| Quantity times price | `max_order_value` | `MAX_ORDER_VALUE` |
| Value of the resulting position | `max_position_value` | `MAX_POSITION_VALUE` |
| Number of open positions, for a new symbol | `max_positions` | `MAX_POSITIONS` |
| Total exposure stays within `equity * max_leverage` | `max_leverage` | `INSUFFICIENT_FUNDS` |
| Orders in the last second | `max_orders_per_second` | `RATE_LIMIT` |
| Each `RiskRule`, in order | `rules` | `RULE` |

Exposure counts open positions and the opening part of orders that are still waiting, so two limit orders cannot each spend the same cash. A rule's `on_approved` method is called only after every check, including the other rules, has approved the order.

### `RiskConfig`

A limit set to 0 is off. Only `max_leverage = 1.0` is on by default, which means a strategy cannot spend more than its equity.

| Field | Default | Meaning |
| --- | --- | --- |
| `max_order_size` | `0` | Largest quantity of one order, in units of the asset |
| `max_order_value` | `0` | Largest value of one order, in the account currency |
| `max_position_value` | `0` | Largest value of one position |
| `max_drawdown` | `0` | `0.2` halts trading for good once equity is 20% below its peak |
| `max_daily_loss` | `0` | `0.05` halts trading until 00:00 UTC once equity is 5% below the day's start |
| `max_leverage` | `1.0` | `2` allows positions worth twice the equity |
| `max_positions` | `0` | Most symbols held at once |
| `max_orders_per_second` | `0` | Rate limit |
| `allow_short` | `false` | Whether sales may go beyond the position |
| `max_price_deviation_pct` | `0` | `0.05` refuses limit prices more than 5% from the last price |
| `max_staleness_ms` | `0` | Refuses opening orders when the last price is older than this |
| `rules` | `[]` | Extra `RiskRule` parts, by name, file, or library |

`max_drawdown` and `max_daily_loss` are fractions, and a value of 1 or more is refused, so a limit written as `20` instead of `0.2` fails at once.

### Built-in risk rules

| Name | Parameters | Refuses |
| --- | --- | --- |
| `trading_hours` | `start=0`, `end=24`, `weekends=true` | New positions outside the hours (UTC). `start=22, end=6` spans midnight |
| `position_share` | `most=0.25` | A position larger than this fraction of the equity |
| `cooldown` | `minutes=60` | A new entry in a symbol within this many minutes of the last one |

```bash
gammatrade backtest --rule cooldown:minutes=30 --rule position_share:most=0.2
```

[Extending GammaTrade](extending.md#risk-rules) shows how to write a rule in Python or C++.

## Fills in a backtest

The backtester feeds the engine one timestamp at a time. All bars that close at the same time are processed together, and each step runs in this order:

1. The engine fills waiting orders against the new bars.
2. External `DataEvent`s up to the bar's time are passed to `on_data`.
3. Indicators are updated with the new bars, for every symbol, before the strategy sees any of them.
4. `on_bar` is called for each symbol whose indicators are ready.

An order placed in `on_bar` therefore waits for the **next** bar. The price inside the current bar is not knowable at the moment the bar closes, so filling at it would be a form of lookahead.

### At the open of the next bar

| Order | Fills at |
| --- | --- |
| Market | The open, plus slippage |
| Limit | The open, if the open is already better than the limit |
| Stop | The open plus slippage, if the open is already past the stop |

### Inside the bar

A bar does not say whether its high or its low came first. The engine resolves the ambiguity against the strategy, so a result is never better than what the market could have delivered:

1. **Exits first, stop before target.** If both the stop loss and the take profit lie inside the bar's range, the stop loss is assumed to have been hit. If the bar opened beyond the stop, the exit fills at the open, not at the stop price.
2. **Then the other orders.** A limit buy fills at its limit price if the low reaches it, and a limit sell if the high reaches it. A stop order fills at its stop price plus slippage once the range reaches it. A stop-limit order triggers when the stop is reached and fills at the stop price only if the stop lies within its limit; otherwise it waits as a limit order.
3. **New positions face only their stop.** If an entry filled inside the bar, its stop loss is checked against the same bar, but its take profit is not, because the target may have been reached before the entry.

The take profit fills at the target, or at the open if the bar opened beyond it.

### Time in force

| Value | In a backtest |
| --- | --- |
| `GTC` | Waits until filled or cancelled |
| `DAY` | Expires at the first bar that starts on a later UTC day than the order was placed, though never before it has had one bar to fill |
| `IOC` | Fills what it can at the first price it meets and cancels the rest |
| `FOK` | Fills completely at the first price it meets, or is cancelled |

### Trailing stops

`trailing_stop=0.02` keeps a stop 2% behind the best price since entry, the highest price for a long position and the lowest for a short one. When a position has both a fixed stop loss and a trailing stop, the one closer to the price applies.

## Costs

### `CostConfig`

| Field | Default | Meaning |
| --- | --- | --- |
| `cash` | `100000` | Starting cash |
| `commission_bps` | `5` | Commission in basis points of the traded value; `25` is 0.25% |
| `slippage_bps` | `2` | Price penalty for market and stop orders, in basis points |
| `max_volume_share` | `0` | Largest fraction of a bar's volume an order can take; the rest waits for the next bar |
| `borrow_rate` | `0` | Yearly interest on short positions and on cash borrowed for leverage; `0.05` is 5% |
| `latency_ms` | `0` | Time until an order reaches the market; it can fill only in a bar that opens after that |
| `factor` | `1` | Multiplies commission and slippage, to test how much cost a strategy can absorb |
| `model` | none | An `ExecutionModel` that replaces fees, fill prices, or fill quantities |

Limit orders fill at their limit price without slippage. Market and stop orders pay the slippage, as do stop-loss exits. Borrow interest accrues with time and is booked as commission.

### Instrument rules

An `InstrumentSpec` describes one symbol:

| Field | Default | Meaning |
| --- | --- | --- |
| `tick_size` | `0` | Prices are rounded to multiples of this |
| `lot_size` | `0` | Quantities are rounded down to multiples of this |
| `min_notional` | `0` | Smallest value of an order that opens a position |
| `maker_fee_bps` | `-1` | Fee for orders that waited in the book; below 0 uses `commission_bps` |
| `taker_fee_bps` | `-1` | Fee for orders that filled at once; below 0 uses `commission_bps` |

```toml
[instruments."BTC/USD"]
tick_size = 0.01
lot_size = 0.0001
min_notional = 10
maker_fee_bps = 16
taker_fee_bps = 26
```

### Built-in execution models

| Name | Parameters | Effect |
| --- | --- | --- |
| `maker_taker` | `maker_bps=10`, `taker_bps=20` | Different fees for resting and taking orders |
| `per_share` | `fee=0.005`, `minimum=1`, `cap_bps=100` | A fee per share with a minimum per order and a cap, as US stock brokers charge |
| `volume_impact` | `impact_bps=50`, `spread_bps=2`, `max_volume_share=0.1` | Half the spread plus an impact that grows with the square root of the order's share of the bar's volume, and fills capped at a share of the volume |

```bash
gammatrade backtest --execution volume_impact:impact_bps=80
```

## Order books

When the engine has a Level-2 book for a symbol that is less than 10 seconds older than the last price, orders that fill at once use it. A market order walks the book and pays the volume-weighted price of the levels it takes, and an order gets no more than the book shows at prices it accepts. A resting limit order also keeps its place in the queue: the quantity that was already waiting at its price has to trade first. Backtests on bars have no books, so these rules apply in sessions that stream them.

## Margin calls

With leverage above 1 or short selling allowed, a backtest or paper session closes everything once equity falls below a margin requirement of `exposure * min(0.25, 0.5 / max_leverage)`, as a broker would. It cancels all waiting orders, closes every position at the current price, and halts trading with the reason `margin call`. A live session leaves margin to the broker.

## Halts

`max_drawdown` halts trading for the rest of the run. `max_daily_loss` halts it until the next day starts at 00:00 UTC. In both cases orders that reduce positions still go through. `result.halt_reason` and the summary of `gammatrade backtest` say which limit was hit.
