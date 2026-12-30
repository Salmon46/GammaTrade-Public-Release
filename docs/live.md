# Paper and live trading

A session runs a strategy on live prices. In a **paper** session the engine fills orders itself at live prices, as in a backtest. In a **live** session the orders go to a broker or exchange, first to its paper account or test network and, only when asked explicitly, to the real account. The strategy class is the same in all three cases.

Trading with real money is different in kind from a backtest. Connections drop, processes crash, orders fill partly, venues refuse orders a simulator would accept, and nothing can be undone. Much of what a session does exists to handle those cases, and this page describes each of them.

## Paper trading

```bash
gammatrade paper momentum.py --symbols BTC/USD,ETH/USD --timeframe 15m
gammatrade paper --source kraken --symbols BTC/USD --cash 5000
```

Prices come from `--source`, Coinbase by default. The session

1. loads the last 500 bars, so the indicators are ready before the first new bar;
2. streams trades and builds bars of the chosen timeframe from them, closing each bar on time even in a quiet market;
3. calls `on_tick` for every trade and `on_bar` for every closed bar;
4. fills orders at the next trade after they are placed, with the same costs and checks as a backtest.

The fills, equity, positions, and the strategy's own saved state are stored in `~/.gammatrade/sessions.db` after every change. Ctrl+C stops the session, and running the same command again continues it where it stopped. A paper session cannot watch its stop losses while it is not running, and says so when it stops with open positions.

## Live trading

```bash
gammatrade live momentum.py --venue alpaca --symbols AAPL,MSFT --cash 1000              # Alpaca paper account
gammatrade live momentum.py --venue kraken --symbols BTC/USD --cash 500                  # Kraken, prices from Kraken
gammatrade live momentum.py --source coinbase --venue kraken --symbols BTC/USD --cash 500 # prices from elsewhere
gammatrade live momentum.py --venue alpaca --symbols AAPL --cash 1000 --real-money       # the real account
```

`--venue` names where orders go, and `--source` where prices come from; without `--source`, both are the venue. `--cash` is required: it is the part of the account the strategy may use, and a new session refuses to start if the account has less cash than that. Credentials come from environment variables or a `.env` file in the current folder, as listed for each venue in [Venues and routing](venues.md).

Without `--real-money`, a live session trades on the venue's paper account or test network, with real prices. `--real-money` switches to the real account. Before it starts, the session:

1. looks up the strategy's [AlphaVerify record](verify.md#records-and-the-real-money-gate) and prints its verdict, refusing to start if `require_verified = true` and the record is missing, failed, or does not cover the live settings;
2. prints the strategy, the symbols, the venue, and the amount, and asks you to type `yes`.

`--yes` skips the question, for use in scripts and services. Without a terminal to ask in, a run without `--yes` refuses to start.

### Default limits

A session adds two limits that a backtest does not have, unless the configuration sets them otherwise:

| Limit | Default | Why |
| --- | --- | --- |
| `max_orders_per_second` | 10 times the number of symbols, for the whole session | Stops a strategy with a bug from flooding the venue |
| `max_daily_loss` | `0.05` in live sessions | Stops trading for the rest of the UTC day after a 5% loss |

Both can be changed with `--max-daily-loss` or in the `[risk]` section of `gammatrade.toml`. All other risk limits apply exactly as in a backtest, since the same engine checks every order before it is sent.

## Stop losses at the venue

A stop loss that exists only in the session's memory protects nothing once the process stops. A live session therefore places every position's stop loss at the venue as a real, reduce-only stop order (a *guard*), wherever the venue supports one:

- It replaces the guard when the position's size or stop price changes. A trailing stop moves the guard once it has moved 0.1% and at most every 15 seconds.
- On venues that only accept stop-limit orders for stops, the limit is placed 5% beyond the stop, so the order can still fill in a fast market.
- Where the venue has no suitable order type, the session watches the stop itself and sends a market order when the price reaches it.
- When the session ends, it checks that every open position has its guard, and warns if one is missing or if the venue will cancel it at the end of the trading day, as Alpaca does for fractional stock positions.

[Venues and routing](venues.md#stop-losses) lists which order type each venue uses.

The same applies to the strategy's own stop and stop-limit orders: a venue that does not accept one gets nothing until the price reaches the stop, and then a market or limit order. An order type the venue has no equivalent for at all, such as a post-only order on Alpaca, is refused with a report that says so.

`DAY` orders are cancelled at 00:00 UTC by the session itself on venues that do not expire them, so that live sessions treat them as backtests do.

## Restarts and reconciliation

A session can be stopped and continued, and it can also crash. Either way, the next run has to work out what happened in between. Three mechanisms make this safe.

**One process per session.** A running session writes a heartbeat every 5 seconds. A second process with the same session name waits as long as the heartbeat does not change, and takes over once it is 30 seconds old. If the heartbeat moves while it waits, the first session is still running, and the second one refuses to start. A crashed session can therefore be continued, but a running one cannot be run twice. If another process does take over, the first one notices and stops.

**An order-intent log.** Every order is written to the `order_intents` table *before* it is sent. If the process dies between sending an order and hearing back, the next run finds the intent and asks the venue what became of it, rather than either forgetting the order or sending it a second time.

**Reconciliation.** On restart the session compares its positions with the account's. If they differ and the difference is not explained by orders still in flight, `--reconcile-policy` decides what happens:

| Policy | Does |
| --- | --- |
| `halt` (default) | Refuses to start, with a message saying that someone else traded the symbol |
| `adopt` | Takes the venue's quantity as the truth and continues with it |
| `flatten` | Takes the venue's quantity, then closes it with a reduce-only market order |

`halt` is the default because a difference usually means something outside the session touched the account, and continuing automatically could make that worse. The FIX 4.4 venue does not report balances, so only `halt` works with it, and the session warns that positions have to be checked at the venue directly.

## Stopping a session

```bash
gammatrade stop Momentum-alpaca-1h-AAPL-MSFT                     # stops it, keeping positions and guards
gammatrade stop Momentum-alpaca-1h-AAPL-MSFT --close-positions   # closes everything first
gammatrade paper momentum.py --duration 3600                      # stops by itself after an hour
gammatrade paper momentum.py --close-on-exit                      # closes everything when stopped
```

`gammatrade stop` works from another terminal: it leaves a request in the session database, which the running session picks up. A first Ctrl+C stops the session cleanly; a second one stops it at once.

## Managing sessions

Session names default to `<strategy>-<mode>-<timeframe>-<symbols>`, where the mode is `paper`, the venue's name, or the venue's name with `-real`. `--name` sets another one; running a command with the same name continues that session.

```bash
gammatrade sessions                       # every session: status, equity, P&L, fills, holdings
gammatrade sessions <name>                # the fills of one session
gammatrade sessions <name> --delete       # deletes the saved state, without touching the account
```

### Checking a session

```bash
gammatrade check <name>
gammatrade check <name> --trades side_by_side.csv
```

`check` backtests the session's strategy, with its settings, over the period the session ran, and compares the two: orders filled, return, the share of trades both made, and how much worse the session's prices were on average. The session saves everything the backtest needs, including absolute paths to its strategy and parts, so `check` works from any folder. A large difference is worth investigating before trusting either.

## Observers and notifications

Observers receive everything a session does, without being able to trade. Every session has a `LogObserver`, which writes the log shown in the terminal. Two more ways exist to add one:

```bash
gammatrade live ... --webhook https://discord.com/api/webhooks/...   # or GAMMATRADE_WEBHOOK
gammatrade live ... --observer observers.py:Dashboard
```

`--webhook` sends fills, refusals, problems, and start and stop messages to a Discord, Slack, or Telegram webhook. For Telegram the address is `https://api.telegram.org/bot<token>/sendMessage?chat_id=<id>`. The address must use `https`, and since it contains a secret it never appears in the log.

An observer is a subclass of `gammatrade.live.Observer` with any of the methods `on_start`, `on_tick`, `on_bars`, `on_report`, `on_problem`, and `on_stop`, each of which receives the session first:

```python
from gammatrade.live import Observer


class Dashboard(Observer):
    def on_report(self, session, report):
        if report.last_quantity:
            print(f"{report.symbol} {report.side.name} {report.last_quantity} @ {report.last_price}")

    def on_problem(self, session, message):
        print("PROBLEM:", message)
```

Installed packages can register observers under the `gammatrade.observers` entry point.

## From Python

```python
import asyncio

from gammatrade import CostConfig, RiskConfig, load_strategy
from gammatrade.live import LiveSession, SessionStore
from gammatrade.venues import create_venue

strategy = load_strategy("momentum.py")
prices = create_venue("coinbase")
session = LiveSession(
    strategy,
    ["BTC/USD", "ETH/USD"],
    prices,
    venue=None,  # paper trading; create_venue("kraken") for a venue
    timeframe="15m",
    costs=CostConfig(cash=10_000),
    risk=RiskConfig(max_daily_loss=0.05),
    store=SessionStore("my-session"),  # without a store, nothing is saved
)
asyncio.run(session.run())
```

`create_venue(name, sandbox=True)` returns the paper account or test network; `sandbox=False` is the real account. `session.stop()` ends `run()`, and `run(close_positions=True)` closes everything first.

## Before trading real money

- Run the strategy in a paper session long enough to see it trade, and compare it with `gammatrade check`.
- Run it on the venue's paper account or test network, which tests the venue's own rules, such as minimum order sizes, fees, and supported order types.
- Set `require_verified = true` and verify on the costs you will actually pay.
- Start with a small `--cash`.
- Use API keys that can trade but cannot withdraw. GammaTrade never needs withdrawal permission.
- Keep `.env` out of version control.
