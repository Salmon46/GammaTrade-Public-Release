"""Keeps sessions in a SQLite file, so that a restart continues where the last run stopped."""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import sqlite3
import time
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from gammatrade.core.models import Exits, Order, Portfolio, Position, Report
from gammatrade.data.cache import data_folder

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    name TEXT PRIMARY KEY, started_ms INTEGER, updated_ms INTEGER, owner TEXT, heartbeat REAL, state TEXT,
    setup TEXT
);
CREATE TABLE IF NOT EXISTS fills (
    id INTEGER PRIMARY KEY, session TEXT, timestamp_ms INTEGER, symbol TEXT, side TEXT, quantity REAL,
    price REAL, commission REAL, realized_pnl REAL, order_id TEXT, reason TEXT
);
CREATE TABLE IF NOT EXISTS equity (session TEXT, timestamp_ms INTEGER, equity REAL);
CREATE TABLE IF NOT EXISTS stops (session TEXT PRIMARY KEY, close_positions INTEGER);
CREATE TABLE IF NOT EXISTS order_intents (
    client_order_id TEXT PRIMARY KEY, session TEXT, symbol TEXT, side TEXT, quantity REAL,
    order_json TEXT, status TEXT, venue_order_id TEXT, created_ms INTEGER, updated_ms INTEGER
);
CREATE INDEX IF NOT EXISTS fills_session ON fills (session, timestamp_ms);
CREATE INDEX IF NOT EXISTS equity_session ON equity (session, timestamp_ms);
CREATE INDEX IF NOT EXISTS intents_session ON order_intents (session, status);
"""

STALE_SECONDS = 30.0


@dataclass
class TrackedOrder:
    """An open order, and what is known about it at the venue."""

    order: Order
    venue_order_id: str = ""
    sent_ms: int = 0  # when it was handed to the venue, though the answer may have been lost
    fee_quantity: float = 0.0  # coins already taken out of the position

    @property
    def sent(self) -> bool:
        return self.sent_ms > 0


@dataclass
class SessionState:
    portfolio: Portfolio
    positions: list[Position] = field(default_factory=list)
    orders: list[TrackedOrder] = field(default_factory=list)
    strategy: Any = None  # what Strategy.save_state() returned
    venue: Any = None  # the same for the venue
    pending_flatten: list[str] = field(default_factory=list)


class SessionInUse(Exception):
    def __init__(self, message: str, heartbeat: float = 0.0) -> None:
        super().__init__(message)
        self.heartbeat = heartbeat  # when the other process was last seen


class SessionStore:
    def __init__(self, name: str, path: str | Path | None = None) -> None:
        self.name = name
        self.path = Path(path) if path else data_folder() / "sessions.db"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._owner = f"{os.getpid()}-{time.time_ns()}"
        self._db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        _prepare(self._db)

    def open(self) -> SessionState | None:
        """Claim the session, and return its state if it has run before."""
        now = time.time()
        self._db.execute("BEGIN IMMEDIATE")
        try:
            row = self._db.execute(
                "SELECT owner, heartbeat, state FROM sessions WHERE name=?", (self.name,)
            ).fetchone()
            if row and row[0] and now - row[1] < STALE_SECONDS:
                raise SessionInUse(
                    f"The session {self.name!r} is already running, or stopped without cleaning up less than "
                    f"{STALE_SECONDS:.0f} seconds ago",
                    row[1],
                )
            if row:
                self._db.execute(
                    "UPDATE sessions SET owner=?, heartbeat=? WHERE name=?", (self._owner, now, self.name)
                )
            else:
                started = int(now * 1000)
                self._db.execute(
                    "INSERT INTO sessions (name, started_ms, updated_ms, owner, heartbeat) VALUES (?,?,?,?,?)",
                    (self.name, started, started, self._owner, now),
                )
            self._db.execute("DELETE FROM stops WHERE session=?", (self.name,))  # meant for an earlier run
        finally:
            self._db.execute("COMMIT")
        return _decode(row[2]) if row and row[2] else None

    def save_setup(self, setup: str) -> None:
        """Keep what the session runs, for `gammatrade check`."""
        self._db.execute("UPDATE sessions SET setup=? WHERE name=?", (setup, self.name))

    def heartbeat(self) -> bool:
        """Say that this process still runs the session. False if another one has taken it over."""
        changed = self._db.execute(
            "UPDATE sessions SET heartbeat=? WHERE name=? AND owner=?", (time.time(), self.name, self._owner)
        )
        return changed.rowcount == 1

    def stop_requested(self) -> tuple[bool, bool]:
        """Whether `request_stop` was called, and whether to close the positions."""
        row = self._db.execute("SELECT close_positions FROM stops WHERE session=?", (self.name,)).fetchone()
        return row is not None, bool(row and row[0])

    def save(self, state: SessionState) -> bool:
        """False if another process has taken the session over, for example after this one slept."""
        changed = self._db.execute(
            "UPDATE sessions SET state=?, updated_ms=?, heartbeat=? WHERE name=? AND owner=?",
            (
                json.dumps(dataclasses.asdict(state)),
                int(time.time() * 1000),
                time.time(),
                self.name,
                self._owner,
            ),
        )
        return changed.rowcount == 1

    def add_fill(self, report: Report) -> None:
        reason = report.message if report.is_exit else ""
        self._db.execute(
            "INSERT INTO fills VALUES (NULL,?,?,?,?,?,?,?,?,?,?)",
            (
                self.name, report.timestamp_ms, report.symbol, report.side.name, report.last_quantity,
                report.last_price, report.commission, report.realized_pnl, report.client_order_id, reason,
            ),
        )  # fmt: skip

    def add_equity(self, timestamp_ms: int, equity: float) -> None:
        self._db.execute("INSERT INTO equity VALUES (?,?,?)", (self.name, timestamp_ms, equity))

    def record_intent(self, order: Order) -> None:
        """Record an order intent before sending it to the venue."""
        now = int(time.time() * 1000)
        self._db.execute(
            "INSERT OR REPLACE INTO order_intents VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                order.client_order_id,
                self.name,
                order.symbol,
                order.side.name,
                order.quantity,
                json.dumps(dataclasses.asdict(order)),
                "PENDING_SUBMIT",
                "",
                order.created_ms or now,
                now,
            ),
        )

    def update_intent(self, client_order_id: str, status: str, venue_order_id: str = "") -> None:
        """Advance the write-ahead order intent state after venue ack/fill/rejection."""
        now = int(time.time() * 1000)
        self._db.execute(
            "UPDATE order_intents SET status=?, venue_order_id=COALESCE(NULLIF(?, ''), venue_order_id), "
            "updated_ms=? WHERE client_order_id=? AND session=?",
            (status, venue_order_id, now, client_order_id, self.name),
        )

    def pending_intents(self) -> list[dict[str, Any]]:
        """Unresolved order intents recorded before a crash or dropped connection."""
        rows = self._db.execute(
            "SELECT client_order_id, symbol, side, quantity, order_json, status, venue_order_id, "
            "created_ms, updated_ms FROM order_intents "
            "WHERE session=? AND status IN ('PENDING_SUBMIT', 'SUBMITTED', 'PARTIAL_FILL')",
            (self.name,),
        ).fetchall()
        return [
            {
                "client_order_id": r[0],
                "symbol": r[1],
                "side": r[2],
                "quantity": r[3],
                "order": decode_order(json.loads(r[4])),
                "status": r[5],
                "venue_order_id": r[6],
                "created_ms": r[7],
                "updated_ms": r[8],
            }
            for r in rows
        ]

    def close(self) -> None:
        self._db.execute("UPDATE sessions SET owner='' WHERE name=? AND owner=?", (self.name, self._owner))
        self._db.execute("DELETE FROM stops WHERE session=?", (self.name,))
        self._db.close()


def list_sessions(path: str | Path | None = None) -> list[dict[str, Any]]:
    file = Path(path) if path else data_folder() / "sessions.db"
    if not file.is_file():
        return []
    out = []
    with closing(_connect(file)) as db:
        stopping = {row[0] for row in db.execute("SELECT session FROM stops")}
        for name, started, updated, owner, heartbeat, state in db.execute(
            "SELECT name, started_ms, updated_ms, owner, heartbeat, state FROM sessions ORDER BY updated_ms DESC"
        ).fetchall():
            decoded = _decode(state) if state else None
            fills = db.execute("SELECT COUNT(*) FROM fills WHERE session=?", (name,)).fetchone()[0]
            out.append(
                {
                    "name": name,
                    "running": bool(owner) and time.time() - heartbeat < STALE_SECONDS,
                    "stopping": name in stopping,
                    "started_ms": started,
                    "updated_ms": updated,
                    "state": decoded,
                    "fills": fills,
                }
            )
    return out


def session_fills(name: str, limit: int = 50, path: str | Path | None = None) -> list[dict[str, Any]]:
    file = Path(path) if path else data_folder() / "sessions.db"
    if not file.is_file():
        return []
    with closing(sqlite3.connect(file)) as db:
        db.row_factory = sqlite3.Row
        rows: Sequence[sqlite3.Row] = db.execute(
            "SELECT * FROM fills WHERE session=? ORDER BY id DESC LIMIT ?", (name, limit)
        ).fetchall()
        return [dict(row) for row in rows]


def session_equity(name: str, path: str | Path | None = None) -> list[tuple[int, float]]:
    """The value of a session over time, as (timestamp_ms, equity)."""
    file = Path(path) if path else data_folder() / "sessions.db"
    if not file.is_file():
        return []
    with closing(sqlite3.connect(file)) as db:
        return db.execute(
            "SELECT timestamp_ms, equity FROM equity WHERE session=? ORDER BY timestamp_ms", (name,)
        ).fetchall()


def request_stop(name: str, close_positions: bool = False, path: str | Path | None = None) -> None:
    """Ask a session that runs in any process on this computer to stop."""
    if not any(row["name"] == name and row["running"] for row in list_sessions(path)):
        raise ValueError(f"No session called {name!r} is running")
    with closing(_connect(Path(path) if path else data_folder() / "sessions.db")) as db, db:
        db.execute("INSERT OR REPLACE INTO stops VALUES (?,?)", (name, int(close_positions)))


def _connect(file: Path) -> sqlite3.Connection:
    db = sqlite3.connect(file, timeout=30)
    _prepare(db)
    return db


def _prepare(db: sqlite3.Connection) -> None:
    """Create what is missing. The file may be from an earlier version."""
    db.executescript(SCHEMA)
    if "setup" not in {row[1] for row in db.execute("PRAGMA table_info(sessions)")}:
        with contextlib.suppress(sqlite3.OperationalError):  # another process was faster
            db.execute("ALTER TABLE sessions ADD COLUMN setup TEXT")


def delete_session(name: str, path: str | Path | None = None) -> bool:
    file = Path(path) if path else data_folder() / "sessions.db"
    if not file.is_file():
        return False
    with closing(sqlite3.connect(file)) as db, db:
        row = db.execute("SELECT owner, heartbeat FROM sessions WHERE name=?", (name,)).fetchone()
        if row and row[0] and time.time() - row[1] < STALE_SECONDS:
            raise SessionInUse(f"The session {name!r} is running")
        for table, column in (
            ("fills", "session"),
            ("equity", "session"),
            ("order_intents", "session"),
            ("sessions", "name"),
        ):
            db.execute(f"DELETE FROM {table} WHERE {column}=?", (name,))
        return row is not None


def _decode(text: str) -> SessionState:
    raw = json.loads(text)
    return SessionState(
        portfolio=Portfolio(**raw["portfolio"]),
        positions=[Position(**{**p, "exits": Exits(**p["exits"])}) for p in raw["positions"]],
        orders=[TrackedOrder(**{**t, "order": decode_order(t["order"])}) for t in raw["orders"]],
        strategy=raw.get("strategy"),
        venue=raw.get("venue"),
        pending_flatten=[str(s) for s in raw.get("pending_flatten", ())],
    )


def decode_order(raw: dict[str, Any]) -> Order:
    from gammatrade.core.models import OrderStatus, OrderType, Side, TimeInForce

    return Order(
        **{
            **raw,
            "side": Side(raw["side"]),
            "type": OrderType(raw["type"]),
            "time_in_force": TimeInForce(raw["time_in_force"]),
            "status": OrderStatus(raw["status"]),
            "exits": Exits(**raw["exits"]),
        }
    )
