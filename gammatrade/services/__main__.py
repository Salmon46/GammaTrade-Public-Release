"""Starts one service: ``python -m gammatrade.services market-data``.

Settings come from environment variables, which .env.example explains.
"""

from __future__ import annotations

import argparse
import asyncio
import functools
import importlib.util
import json
import logging
import os
import signal
import sys
from collections.abc import Coroutine, Sequence
from typing import TYPE_CHECKING, Any

from gammatrade.adapters.external import create_external_adapter
from gammatrade.core.models import Bar, CostConfig, RiskConfig, Tick
from gammatrade.live import LiveSession, LogObserver, Notifier, Observer, SessionStore
from gammatrade.live.observers import create_observer
from gammatrade.plugins import Part
from gammatrade.strategy import load_strategy
from gammatrade.venues import CombinedVenue, create_venue
from gammatrade.venues.base import Venue, VenueError

if TYPE_CHECKING:
    from gammatrade.services import remote

logger = logging.getLogger("gammatrade.services")

_SERVICES_DEPS: dict[str, str] = {
    "redis": "redis",
    "google.protobuf": "protobuf",
    "prometheus_client": "prometheus-client",
    "asyncpg": "asyncpg",
}


def _has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except ModuleNotFoundError:
        return False


def _require_services_extra(service: str) -> None:
    needed = ["redis", "google.protobuf"]
    if service not in ("halt", "resume"):
        needed.append("prometheus_client")
    if service == "logger":
        needed.append("asyncpg")
    missing = [_SERVICES_DEPS[mod] for mod in needed if not _has_module(mod)]
    if missing:
        joined = ", ".join(missing)
        print(
            f'Error: gammatrade.services requires optional packages ({joined}). Install with: pip install "gammatrade[services]"',
            file=sys.stderr,
        )
        sys.exit(1)


@functools.lru_cache(maxsize=1)
def _gauges() -> dict[str, Any]:
    from prometheus_client import Gauge

    return {
        "equity": Gauge(
            "gammatrade_strategy_equity", "Value of the strategy's part of the account", ["strategy"]
        ),
        "pnl": Gauge("gammatrade_strategy_pnl", "Profit since the start, after fees", ["strategy"]),
        "position": Gauge("gammatrade_strategy_position", "Quantity held", ["strategy", "symbol"]),
        "indicator": Gauge(
            "gammatrade_indicator", "Latest indicator values", ["strategy", "symbol", "indicator"]
        ),
        "halted": Gauge(
            "gammatrade_strategy_halted", "1 when a risk limit stopped the strategy", ["strategy"]
        ),
    }


class PrometheusObserver(Observer):
    def __init__(self, name: str) -> None:
        self.name = name

    def on_tick(self, session: LiveSession, tick: Tick) -> None:
        gauges = _gauges()
        portfolio = session.engine.portfolio()
        gauges["equity"].labels(self.name).set(portfolio.equity)
        gauges["pnl"].labels(self.name).set(portfolio.equity - portfolio.initial_cash)
        gauges["position"].labels(self.name, tick.symbol).set(session.engine.position(tick.symbol).quantity)
        gauges["halted"].labels(self.name).set(bool(session.engine.halt_reason))

    def on_bars(self, session: LiveSession, bars: Sequence[Bar]) -> None:
        indicator_gauge = _gauges()["indicator"]
        for bar in bars:
            for indicator, value in session.strategy.indicator_values(bar.symbol).items():
                indicator_gauge.labels(self.name, bar.symbol, indicator).set(value)


class PriceNote(Observer):
    """Lets the router value market orders at the price the strategy saw."""

    def __init__(self, venue: remote.RemoteVenue) -> None:
        self.venue = venue

    def on_tick(self, session: LiveSession, tick: Tick) -> None:
        self.venue.note_price(tick)


def _setting(name: str, default: str) -> str:
    return os.getenv(name) or default  # compose passes unset variables as empty ones


def _parts(name: str) -> list[Part]:
    """Parts with a semicolon between them, because their parameters have commas."""
    return [Part.read(text.strip()) for text in _setting(name, "").split(";") if text.strip()]


def _symbols() -> list[str]:
    return [s.strip() for s in _setting("SYMBOLS", "BTC/USD,ETH/USD").split(",") if s.strip()]


def _real_money() -> bool:
    return _setting("REAL_MONEY", "false").lower() == "true"


def _account_name() -> str:
    """The venue, with an ending for real accounts, so that nothing carries over from a test account."""
    name = _setting("VENUE", "paper")
    return f"{name}-real" if _real_money() and name != "paper" else name


async def _market_data() -> None:
    from gammatrade.services import market_data

    source = _setting("PRICE_SOURCE", "coinbase")
    await market_data.run(create_venue(source), _symbols(), source)


async def _external_data() -> None:
    from gammatrade.services import external_data

    spec = _setting("EXTERNAL_ADAPTER", "open_meteo")
    adapter = create_external_adapter(spec)
    channel = _setting("EXTERNAL_CHANNEL", adapter.name)
    await external_data.run(adapter, channel)


async def _execution() -> None:
    from gammatrade.services import remote
    from gammatrade.services.execution import ExecutionService
    from gammatrade.venues.paper import PaperVenue

    name = _setting("VENUE", "paper")
    if name == "paper":
        costs = CostConfig(
            cash=float(_setting("PAPER_CASH", "100000")),
            commission_bps=float(_setting("PAPER_COMMISSION_BPS", "10")),
            model=next(iter(_parts("PAPER_MODEL")), None),
        )
        prices = remote.RemotePrices(_setting("PRICE_SOURCE", "coinbase"))
        venue: Venue = PaperVenue(prices, _symbols(), costs, SessionStore("paper-account"))
    else:
        venue = create_venue(name, sandbox=not _real_money())
        if isinstance(venue, CombinedVenue) and not venue.has_one_broker_each(_symbols()):
            raise ValueError(
                "One execution service can't choose between brokers. Say which symbols each one gets, such as "
                "alpaca[AAPL]+oanda[EUR/USD], or start one service for each broker"
            )
    await ExecutionService(venue, _symbols(), _account_name()).run()


async def _strategy(stopping: asyncio.Event) -> None:
    from gammatrade.services import remote

    params: dict[str, Any] = json.loads(_setting("STRATEGY_PARAMS", "{}"))
    spec = _setting("STRATEGY", "sma_crossover")
    strategy = load_strategy(spec, **params)
    label = getattr(strategy, "name", type(strategy).__name__)
    venue_name = _account_name()
    name = _setting("SESSION", f"{label}-{venue_name}")
    venue = remote.RemoteVenue(venue_name, name)
    observers: list[Observer] = [PriceNote(venue), LogObserver(), PrometheusObserver(name)]
    observers += [create_observer(part) for part in _parts("STRATEGY_OBSERVERS")]
    if webhook := os.getenv("GAMMATRADE_WEBHOOK"):
        observers.append(Notifier(webhook))
    external_names = [s.strip() for s in _setting("EXTERNAL_SOURCES", "").split(",") if s.strip()]
    external_adapters = [remote.RemoteExternalAdapter(src) for src in external_names]
    session = LiveSession(
        strategy,
        _symbols(),
        remote.RemotePrices(_setting("PRICE_SOURCE", "coinbase")),
        venue,
        timeframe=_setting("TIMEFRAME", "1m"),
        costs=CostConfig(cash=float(_setting("STRATEGY_CASH", "10000"))),
        risk=RiskConfig(
            max_daily_loss=float(_setting("STRATEGY_MAX_DAILY_LOSS", "0.05")),
            max_drawdown=float(_setting("STRATEGY_MAX_DRAWDOWN", "0")),
            max_leverage=float(_setting("STRATEGY_MAX_LEVERAGE", "1")),
            allow_short=_setting("STRATEGY_ALLOW_SHORT", "false").lower() == "true",
            max_orders_per_second=10 * len(_symbols()),
            rules=tuple(_parts("STRATEGY_RULES")),
        ),
        store=SessionStore(name),
        observers=observers,
        external=external_adapters,
    )

    async def stop_with_the_service() -> None:
        await stopping.wait()
        session.stop()

    stopper = asyncio.create_task(stop_with_the_service())
    try:
        await session.run()
    finally:
        stopper.cancel()


async def _logger() -> None:
    from gammatrade.services import logger as database_logger

    await database_logger.run()


async def _halt(reason: str) -> None:
    from gammatrade.services import bus

    client = bus.connect()
    await client.set(bus.HALT, reason)
    await client.aclose()
    print("New positions are refused until `resume`. Closing ones still work.")


async def _resume() -> None:
    from gammatrade.services import bus

    client = bus.connect()
    await client.delete(bus.HALT)
    await client.set(bus.RESUME, "1", ex=3600)
    await client.aclose()
    print("The router accepts new positions again.")


async def _until_signal(work: Coroutine[Any, Any, None], stopping: asyncio.Event, stops_itself: bool) -> None:
    loop = asyncio.get_running_loop()

    def on_signal(*_: object) -> None:
        loop.call_soon_threadsafe(stopping.set)

    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)
    task = asyncio.create_task(work)
    waiter = asyncio.create_task(stopping.wait())
    await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
    waiter.cancel()
    if stops_itself:
        await asyncio.wait({task}, timeout=8)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        logger.info("Stopped")


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m gammatrade.services", description=__doc__)
    commands = parser.add_subparsers(dest="service", required=True)
    for name in ("market-data", "external-data", "strategy", "execution", "logger", "resume"):
        commands.add_parser(name)
    commands.add_parser("halt").add_argument("reason", nargs="?", default="stopped by hand")
    args = parser.parse_args(argv)
    _require_services_extra(args.service)
    if args.service == "halt":
        asyncio.run(_halt(args.reason))
        return
    if args.service == "resume":
        asyncio.run(_resume())
        return

    from prometheus_client import start_http_server

    logging.basicConfig(
        level=_setting("LOG_LEVEL", "INFO").upper(), format="%(asctime)s %(levelname)-7s %(message)s"
    )
    start_http_server(int(_setting("METRICS_PORT", "8000")))

    async def start() -> None:
        stopping = asyncio.Event()
        work = {
            "market-data": _market_data,
            "external-data": _external_data,
            "execution": _execution,
            "logger": _logger,
            "strategy": lambda: _strategy(stopping),
        }[args.service]()
        await _until_signal(work, stopping, stops_itself=args.service == "strategy")

    try:
        asyncio.run(start())
    except (VenueError, ValueError) as error:
        logger.critical("%s", error)
        sys.exit(1)
    except ModuleNotFoundError as error:
        if (error.name or "").split(".")[0] not in {"redis", "google", "prometheus_client", "asyncpg"}:
            raise
        print(
            f'Error: missing optional dependency ({error.name}). Install with: pip install "gammatrade[services]"',
            file=sys.stderr,
        )
        sys.exit(1)


if __name__ == "__main__":
    main()
