"""Decides which broker gets an order, including L2 depth-aware routing and order splitting."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import ClassVar

from gammatrade.core.models import Order, OrderBook, Side
from gammatrade.plugins import Configurable, find, named


@dataclass(frozen=True, slots=True)
class Offer:
    """A broker that could take an order, its quotes, and optional L2 order book depth."""

    venue: str
    bid: float = 0.0
    ask: float = 0.0
    last: float = 0.0
    age_seconds: float = 0.0  # since the last price
    book: OrderBook | None = None
    book_age_seconds: float = 0.0  # since the last L2 book update

    def price(self, side: Side, max_book_age: float | None = None) -> float:
        if self.book is not None and (max_book_age is None or self.book_age_seconds <= max_book_age):
            top = self.book.best_ask if side is Side.BUY else self.book.best_bid
            if top > 0:
                return top
        return (self.ask if side is Side.BUY else self.bid) or self.last


def _parse_fees(fees_bps: str) -> dict[str, float]:
    fees: dict[str, float] = {}
    for item in filter(str.strip, fees_bps.split(",")):
        venue, separator, fee = item.partition("=")
        try:
            fees[venue.strip()] = float(fee)
        except ValueError:
            separator = ""
        if not separator:
            raise ValueError(f"Write fees_bps as kraken=26, coinbase=60, not {fees_bps!r}")
    return fees


class Router(Configurable):
    """Chooses a broker for each new position.

    Everything that belongs to the position later goes to the same one: additions, stop losses and
    the exit. The next choice comes once nothing is held and no order is open in the symbol.
    """

    _is_base: ClassVar[bool] = True

    def choose(self, order: Order, offers: Sequence[Offer]) -> str:
        """The ``venue`` of one of the offers. They are in the order of the settings, never empty,
        and leave out brokers that can't be reached."""
        raise NotImplementedError


class First(Router):
    """The first broker in the list that can be reached."""

    name = "first"

    def choose(self, order: Order, offers: Sequence[Offer]) -> str:
        return offers[0].venue


class BestPrice(Router):
    """The best top-of-book price after fees, or the first broker if quotes are missing or stale."""

    name = "best_price"
    fees_bps = ""  # such as "kraken=26, coinbase=60"
    max_age_seconds = 10.0

    def __init__(self, **params: object) -> None:
        super().__init__(**params)
        self._fees = _parse_fees(self.fees_bps)

    def choose(self, order: Order, offers: Sequence[Offer]) -> str:
        known = [o for o in offers if o.price(order.side) > 0 and o.age_seconds <= self.max_age_seconds]
        if not known:
            return offers[0].venue
        way = order.side.sign

        def cost(offer: Offer) -> float:
            fee = self._fees.get(offer.venue, 0.0) / 10_000
            return way * offer.price(order.side) * (1 + way * fee)

        return min(known, key=cost).venue


class DepthAwareRouter(Router):
    """L2 depth-aware smart order router comparing fee-adjusted VWAP across venue books.

    Also provides ``split(order, offers)`` to allocate a parent order across multiple venues by
    cheapest marginal L2 price level after venue fees.
    """

    name = "depth_aware"
    fees_bps = ""  # such as "kraken=16, coinbase=40"
    max_age_seconds = 10.0

    def __init__(self, **params: object) -> None:
        super().__init__(**params)
        self._fees = _parse_fees(self.fees_bps)

    def _fresh_book(self, offer: Offer) -> OrderBook | None:
        if offer.book is None or offer.book_age_seconds > self.max_age_seconds:
            return None
        return offer.book

    def choose(self, order: Order, offers: Sequence[Offer]) -> str:
        known = [
            o
            for o in offers
            if (self._fresh_book(o) is not None and o.price(order.side, self.max_age_seconds) > 0)
            or (o.price(order.side, -1.0) > 0 and o.age_seconds <= self.max_age_seconds)
        ]
        if not known:
            return offers[0].venue
        way = order.side.sign

        def score(offer: Offer) -> tuple[int, float]:
            fee = self._fees.get(offer.venue, 0.0) / 10_000.0
            book = self._fresh_book(offer)
            if book is not None:
                filled, vwap = book.walk(order.side, order.quantity)
                if filled > 1e-12 and vwap > 0.0:
                    shortfall = 0 if filled + 1e-9 >= order.quantity else 1
                    return shortfall, way * vwap * (1.0 + way * fee)
            return 0, way * offer.price(order.side, self.max_age_seconds) * (1.0 + way * fee)

        return min(known, key=score).venue

    def split(self, order: Order, offers: Sequence[Offer]) -> list[tuple[str, float]]:
        """Split ``order.quantity`` across venues by best marginal fee-adjusted L2 level."""
        way = order.side.sign
        levels: list[tuple[float, str, float]] = []
        for offer in offers:
            fee = self._fees.get(offer.venue, 0.0) / 10_000.0
            book = self._fresh_book(offer)
            if book is not None:
                book_levels = book.asks if order.side is Side.BUY else book.bids
                for lvl in book_levels:
                    if lvl.price > 0 and lvl.quantity > 0:
                        eff_cost = way * lvl.price * (1.0 + way * fee)
                        levels.append((eff_cost, offer.venue, lvl.quantity))
            elif offer.age_seconds <= self.max_age_seconds and offer.price(order.side, -1.0) > 0:
                eff_cost = way * offer.price(order.side, -1.0) * (1.0 + way * fee)
                levels.append((eff_cost, offer.venue, order.quantity))

        if not levels:
            return [(offers[0].venue, order.quantity)] if offers else []

        levels.sort(key=lambda item: item[0])
        remaining = order.quantity
        alloc: dict[str, float] = {}
        for _, venue, qty in levels:
            if remaining <= 1e-12:
                break
            take = min(remaining, qty)
            alloc[venue] = alloc.get(venue, 0.0) + take
            remaining -= take
        if remaining > 1e-12:
            primary = self.choose(order, offers)
            alloc[primary] = alloc.get(primary, 0.0) + remaining
        return [(v, q) for v, q in alloc.items() if q > 1e-12]


ROUTERS: dict[str, type[Router]] = named([First, BestPrice, DepthAwareRouter])


def find_router(spec: str) -> type[Router]:
    return find("router", Router, spec, ROUTERS)
