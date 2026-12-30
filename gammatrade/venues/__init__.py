"""Exchanges, brokers and data providers."""

from __future__ import annotations

import inspect
from collections.abc import Callable
from importlib.metadata import entry_points
from typing import Any

from gammatrade import config
from gammatrade.plugins import Part, find
from gammatrade.venues.base import Account, Venue, VenueError, VenueOrder
from gammatrade.venues.combined import CombinedVenue, parse
from gammatrade.venues.fix import FixVenue
from gammatrade.venues.routing import Offer, Router, find_router

__all__ = [
    "Account",
    "CombinedVenue",
    "FixVenue",
    "Offer",
    "Router",
    "Venue",
    "VenueError",
    "VenueOrder",
    "create_venue",
    "venue_names",
]


def _alpaca(sandbox: bool) -> Venue:
    from gammatrade.venues.alpaca import AlpacaVenue

    return AlpacaVenue(paper=sandbox)


def _ib(sandbox: bool) -> Venue:
    from gammatrade.venues.ib import InteractiveBrokersVenue

    return InteractiveBrokersVenue(paper=sandbox)


def _oanda(sandbox: bool) -> Venue:
    from gammatrade.venues.oanda import OandaVenue

    return OandaVenue(practice=sandbox)


def _yahoo(sandbox: bool) -> Venue:
    from gammatrade.venues.yahoo import YahooVenue

    return YahooVenue()


def _fix44(sandbox: bool) -> Venue:
    import os

    host = os.getenv("FIX_HOST", "127.0.0.1")
    is_local = host in ("127.0.0.1", "localhost", "::1")
    sandbox_marked = os.getenv("FIX_SANDBOX", "").lower() in ("1", "true", "yes")
    if sandbox and not is_local and not sandbox_marked:
        raise VenueError(
            f"FIX 4.4 has no automatic sandbox endpoint for {host!r}. Pass --real-money for a live "
            "gateway, or set FIX_SANDBOX=1 to confirm this host is a test/UAT gateway."
        )
    raw_cash = os.getenv("FIX_INITIAL_CASH")
    initial_cash = float(raw_cash) if raw_cash else None
    return FixVenue(
        host=host,
        port=int(os.getenv("FIX_PORT", "9878")),
        sender_comp_id=os.getenv("FIX_SENDER_ID", "GAMMATRADE"),
        target_comp_id=os.getenv("FIX_TARGET_ID", "ACCEPTOR"),
        heart_bt_int=int(os.getenv("FIX_HEARTBEAT_SEC", "30")),
        initial_cash=initial_cash,
        use_tls=os.getenv("FIX_USE_TLS", "").lower() in ("1", "true", "yes"),
        reset_seq_on_logon=os.getenv("FIX_RESET_SEQ", "").lower() in ("1", "true", "yes"),
        seq_store_path=os.getenv("FIX_SEQ_STORE") or None,
        username=os.getenv("FIX_USERNAME", ""),
        password=os.getenv("FIX_PASSWORD", ""),
        account=os.getenv("FIX_ACCOUNT", ""),
        short_sell_side=os.getenv("FIX_SHORT_SELL_SIDE", "").lower() in ("1", "true", "yes"),
    )


BUILT_IN: dict[str, Callable[[bool], Venue]] = {
    "alpaca": _alpaca,
    "fix44": _fix44,
    "ib": _ib,
    "oanda": _oanda,
    "yahoo": _yahoo,
}


def create_venue(name: str, sandbox: bool = True, router: Any = None) -> Venue:
    """A venue by name: a built-in one, one from an installed package, or any CCXT exchange.

    ``venue.py`` or ``venue.py:Class`` takes one from a file. If the class has an argument
    ``sandbox``, it gets it.

    ``kraken+coinbase`` combines several, and ``alpaca[AAPL,SPY]+kraken[BTC/USD]`` says which symbols
    belong to each. ``router`` then picks the broker of each new position: see `Router`.

    ``sandbox`` picks the venue's paper account or test network for trading. Prices are the
    real ones, unless the venue has separate prices for testing. Keys come from the environment,
    and from a ``.env`` file in the current folder.
    """
    config.load_env()
    if "+" in name or "[" in name:
        parts = parse(name)
        part = Part.read(router or "first")
        venues = {n: create_venue(n, sandbox) for n, _ in parts}
        return CombinedVenue(venues, dict(parts), find_router(part.use)(**part.params))
    if ".py" in name or ":" in name:
        kind = find("venue", Venue, name, {})
        takes_sandbox = "sandbox" in inspect.signature(kind).parameters
        return kind(sandbox=sandbox) if takes_sandbox else kind()  # type: ignore[call-arg]
    if name in BUILT_IN:
        return BUILT_IN[name](sandbox)
    for entry in entry_points(group="gammatrade.venues"):
        if entry.name == name:
            return entry.load()(sandbox)
    from gammatrade.venues.ccxt import CcxtVenue, exchange_names

    if name in exchange_names():
        return CcxtVenue(name, sandbox=sandbox)
    raise ValueError(f"No venue called {name!r}. `gammatrade venues` lists all of them")


def venue_names() -> dict[str, list[str]]:
    """Names of all venues, grouped by where they come from."""
    from gammatrade.venues.ccxt import exchange_names

    plugins = [entry.name for entry in entry_points(group="gammatrade.venues")]
    return {"built_in": sorted(BUILT_IN), "plugins": sorted(plugins), "ccxt": exchange_names()}
