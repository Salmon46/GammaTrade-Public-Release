# Extending GammaTrade

Every component between the data and the broker can be replaced: strategies, risk rules, execution models, external data sources, venues, routers, session observers, and verification checks. Each kind is a Python base class, the C++ SDK provides the first three as well, and all of them are found the same way. This page shows one example of each and then how to package them so that others can install and use them by name.

## How parts are found

Wherever GammaTrade accepts a part, on the command line, in `gammatrade.toml`, or in Python, it accepts the same forms:

| Form | Example |
| --- | --- |
| Built-in or registered name | `cooldown` |
| With parameters | `cooldown:minutes=30` or `cooldown:minutes=30,other=2` |
| A Python file | `rules.py`, or `rules.py:NoFridays` if the file has several |
| An importable module | `mypackage.rules:NoFridays` |
| A compiled library | `rules.so:daily_entries` (risk rules, execution models, and strategies) |
| A TOML table | `{ use = "cooldown", minutes = 30 }` |

Public class attributes of type `bool`, `int`, `float`, or `str` are the part's parameters. Values given as text are converted to the type of the default, and an unknown name is an error that lists the valid ones. Every run, and every engine in an optimization or a verification, gets a fresh instance, so a part can keep state without leaking it between runs.

## Risk rules

A risk rule refuses orders that the fixed limits of `RiskConfig` cannot describe:

```python
from gammatrade import AccountView, Order, RiskRule


class NoFridays(RiskRule):
    """No new positions on Fridays (UTC)."""

    name = "no_fridays"

    def check(self, order: Order, price: float, account: AccountView) -> str | None:
        weekday = (order.created_ms // 86_400_000 + 3) % 7  # 0 is Monday
        return "no new positions on Fridays" if weekday == 4 else None
```

```bash
gammatrade backtest --rule rules.py:NoFridays
```

`check` returns the reason for a refusal, or `None`. It receives the order, the price it would trade at, and an `AccountView` with the current `position` in the symbol, the total `exposure`, the `equity`, and the number of `open_positions`. It is only asked about orders that open or increase a position; orders that reduce one always pass, so that no rule can trap a strategy in a position.

A rule that counts something, such as entries per day, should update its count in `on_approved(order, price, account)`, which runs only once every limit and every other rule has approved the order. Counting in `check` would also count orders that a later rule refuses.

The same rule works in backtests, AlphaVerify, paper and live sessions, and, compiled with the C++ SDK, in the Docker router's `ACCOUNT_RULES`.

## Execution models

An execution model decides what trading costs and how much of an order fills, in backtests and paper sessions. Methods that it leaves out keep the `CostConfig` behaviour:

```python
from gammatrade import Execution, ExecutionModel


class TieredFees(ExecutionModel):
    """Lower fees for larger trades."""

    name = "tiered"
    small_bps = 25.0
    large_bps = 10.0
    threshold = 10_000.0

    def commission(self, trade: Execution) -> float:
        value = trade.quantity * trade.price
        return value * (self.large_bps if value >= self.threshold else self.small_bps) / 10_000
```

```bash
gammatrade backtest --execution fees.py:TieredFees:threshold=5000
```

| Method | Returns |
| --- | --- |
| `commission(trade)` | The fee, in the account currency |
| `fill_price(trade)` | The price of a market or stop order, after spread and slippage |
| `fill_quantity(trade)` | How much of `trade.quantity` fills now; the rest waits for the next price |

The `Execution` passed in has the `symbol`, `side`, `quantity`, `price`, `timestamp_ms`, `is_maker` (whether the order was waiting in the book), and the `bar` it fills in, or `None` at live prices. The built-in `volume_impact` model in `gammatrade/core/parts.py` is a complete example of all three methods.

## External data sources

See [Writing an adapter](data.md#writing-an-adapter). An `ExternalAdapter` implements `fetch()` for live polling, or `stream()` for a push feed, and `fetch_events(start_ms, end_ms)` for backtests. `events_since(start_ms)` sets how far before the first bar a backtest starts reading events, a year by default.

## Venues

A venue is a subclass of `gammatrade.venues.Venue`. A data-only venue needs `fetch_bars`, and `stream` if it has live prices:

```python
from gammatrade.venues import Venue


class MyData(Venue):
    name = "mydata"

    def fetch_bars(self, symbol, timeframe, start_ms, end_ms):
        """Complete bars closing after start_ms and up to end_ms, oldest first."""
        ...

    async def stream(self, symbols):
        """Live ticks until the connection breaks."""
        ...
```

A venue that trades also sets `trades = True` and implements the order life cycle:

| Method | Does |
| --- | --- |
| `connect()`, `close()` | Log in and out; raise `VenueError` if the settings are wrong |
| `account(symbols)` | Returns an `Account` with `equity`, `cash`, `currency`, and `positions` |
| `submit(order)` | Sends an order and returns a `VenueOrder`. A refusal is a `REJECTED` `VenueOrder`, not an exception |
| `cancel(order, venue_order_id)` | Cancels an order |
| `find_order(order, venue_order_id)` | Returns the order's current state, or `None` if the venue has never seen it |
| `order_changes(symbols)` | Yields an order id each time something happens to an order |
| `supports(order)` | Whether the venue has this order type; unsupported stops are watched by the session |
| `stop_order_type(symbol, side)` | `STOP`, `STOP_LIMIT`, or `None`, for stop losses kept at the venue |
| `keeps_stop(symbol, quantity)`, `expires_day_orders(symbol)` | Venue-specific behaviour, described in their docstrings |
| `stream_order_books(symbols, depth)` | Optional, for `--stream-books` |

`find_order` returning `None` for an unknown order is what lets the session recover from a crash between sending an order and hearing back, so it has to be reliable. The adapters in `gammatrade/venues/` are complete examples; `alpaca.py` is the shortest one that trades.

```bash
gammatrade live --venue myvenue.py:MyVenue --symbols BTC/USD --cash 100
```

If the class's constructor has a `sandbox` argument, it receives `True` unless `--real-money` is given.

## Routers

A router chooses the venue for each new position in a combined venue:

```python
from gammatrade.venues import Offer, Router


class Cheapest(Router):
    name = "cheapest"

    def choose(self, order, offers: list[Offer]) -> str:
        priced = [o for o in offers if o.price(order.side) > 0]
        best = min(priced, key=lambda o: o.price(order.side) * order.side.sign, default=offers[0])
        return best.venue
```

The router is asked only when a new position opens. Everything that belongs to the position afterwards, such as additions, stop losses, and the exit, goes to the same venue, and the next choice comes once nothing is held and no order is open in the symbol. The offers are in the order the venues were listed, never empty, and leave out venues that cannot be reached. Each `Offer` has the `venue` name, `bid`, `ask`, `last`, the `age_seconds` of its price, and the venue's Level-2 `book` if it has one.

## Observers

See [Observers and notifications](live.md#observers-and-notifications).

## Verification checks

See [Writing a check](verify.md#writing-a-check).

## Packaging parts

An installed package can register parts under entry points, after which they are available by name everywhere, including in `gammatrade strategies`, `gammatrade parts`, and `gammatrade venues`:

```toml
# pyproject.toml of your package
[project.entry-points."gammatrade.strategies"]
breakout = "mypackage.strategies:Breakout"

[project.entry-points."gammatrade.risk_rules"]
no_fridays = "mypackage.rules:NoFridays"

[project.entry-points."gammatrade.venues"]
myvenue = "mypackage.venue:create"   # called with sandbox=True or False
```

| Group | Base class |
| --- | --- |
| `gammatrade.strategies` | `Strategy` |
| `gammatrade.risk_rules` | `RiskRule` |
| `gammatrade.execution_models` | `ExecutionModel` |
| `gammatrade.external_adapters` | `ExternalAdapter` |
| `gammatrade.routers` | `Router` |
| `gammatrade.observers` | `Observer` |
| `gammatrade.checks` | `Check` |
| `gammatrade.venues` | A function that takes `sandbox` and returns a `Venue` |

```bash
pip install mypackage
gammatrade backtest breakout --rule no_fridays
```

`gammatrade parts` lists every strategy, external adapter, risk rule, execution model, router, and verification check that is available, built-in or installed, with its parameters; `gammatrade parts rules.dll` lists the parts in a compiled library.
