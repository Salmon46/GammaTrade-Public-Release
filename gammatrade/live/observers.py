"""Things that watch a session: the log, and messages to a phone."""

from __future__ import annotations

import contextlib
import json
import logging
import queue
import threading
import urllib.request
from collections.abc import Sequence
from typing import TYPE_CHECKING, ClassVar

from gammatrade.core.models import Bar, OrderStatus, Report, Tick
from gammatrade.plugins import Configurable, Part, find

if TYPE_CHECKING:
    from gammatrade.live.session import LiveSession

logger = logging.getLogger("gammatrade.live")


class Observer(Configurable):
    """Base class. Every method is optional, and must return quickly."""

    _is_base: ClassVar[bool] = True

    def on_start(self, session: LiveSession) -> None: ...
    def on_tick(self, session: LiveSession, tick: Tick) -> None: ...
    def on_bars(self, session: LiveSession, bars: Sequence[Bar]) -> None: ...
    def on_report(self, session: LiveSession, report: Report) -> None: ...
    def on_problem(self, session: LiveSession, message: str) -> None: ...
    def on_stop(self, session: LiveSession) -> None: ...


def describe(report: Report) -> str:
    """One line about an order."""
    what = f"{report.side.name} {report.symbol}"
    why = f" ({report.message})" if report.message else ""
    if report.last_quantity > 0:
        pnl = f", {report.realized_pnl - report.commission:+,.2f} after fees" if report.realized_pnl else ""
        return f"{what}: {report.last_quantity:.8g} at {report.last_price:,.6g}{pnl}{why}"
    if report.status is OrderStatus.SUBMITTED:
        return f"{what}: sent {report.quantity:.8g}{why}"
    return f"{what}: {report.status.name.lower()}{why}"


class LogObserver(Observer):
    def on_start(self, session: LiveSession) -> None:
        logger.info("%s", session.describe())

    def on_bars(self, session: LiveSession, bars: Sequence[Bar]) -> None:
        for bar in bars:
            values = session.strategy.indicator_values(bar.symbol)
            shown = "".join(f"  {name} {value:.6g}" for name, value in values.items())
            logger.info("%s %.6g%s  equity %.2f", bar.symbol, bar.close, shown, session.engine.equity())

    def on_report(self, session: LiveSession, report: Report) -> None:
        level = logging.WARNING if report.status is OrderStatus.REJECTED else logging.INFO
        logger.log(level, "%s", describe(report))

    def on_problem(self, session: LiveSession, message: str) -> None:
        logger.warning("%s", message)

    def on_stop(self, session: LiveSession) -> None:
        held = [f"{p.quantity:.8g} {p.symbol}" for p in session.engine.positions() if p.is_open]
        logger.info(
            "Stopped with equity %.2f, holding %s", session.engine.equity(), ", ".join(held) or "nothing"
        )
        # A live session says itself which stop losses don't wait at the venue
        simulated = session.venue is None
        if simulated and any(p.is_open and p.stop_price for p in session.engine.positions()):
            logger.warning("A paper session doesn't watch stop losses while it is off")


class Notifier(Observer):
    """Sends fills and problems to a Discord, Slack or Telegram webhook.

    For Telegram the address is ``https://api.telegram.org/bot<token>/sendMessage?chat_id=<id>``.
    """

    def __init__(self, url: str) -> None:
        if not url.startswith("https://"):
            raise ValueError("The webhook has to start with https://")
        self._url = url
        self._field = "content" if "discord" in url else "text"
        self._queue: queue.Queue[str | None] = queue.Queue(maxsize=100)
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def on_start(self, session: LiveSession) -> None:
        self.send(f"Started: {session.describe()}")

    def on_report(self, session: LiveSession, report: Report) -> None:
        if report.last_quantity > 0 or report.status is OrderStatus.REJECTED:
            self.send(describe(report))

    def on_problem(self, session: LiveSession, message: str) -> None:
        self.send(message)

    def on_stop(self, session: LiveSession) -> None:
        self.send(f"Stopped with equity {session.engine.equity():,.2f}")
        self._queue.put(None)
        self._thread.join(timeout=10)

    def send(self, message: str) -> None:
        # When it is full, the webhook is down. The log has everything.
        with contextlib.suppress(queue.Full):
            self._queue.put_nowait(message)

    def _run(self) -> None:
        while (message := self._queue.get()) is not None:
            body = json.dumps({self._field: message}).encode()
            headers = {"Content-Type": "application/json", "User-Agent": "gammatrade"}
            try:
                urllib.request.urlopen(urllib.request.Request(self._url, body, headers), timeout=10).close()
            except OSError as error:
                # The address contains a secret, so it stays out of the log
                logger.warning("Could not send a notification: %s", type(error).__name__)


def create_observer(part: Part) -> Observer:
    """One from a file or an installed package."""
    return find("observer", Observer, part.use, {})(**part.params)
