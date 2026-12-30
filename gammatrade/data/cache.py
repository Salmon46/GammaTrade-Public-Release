"""Downloaded bars, kept in a SQLite file so that each one is only downloaded once."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Callable, Sequence
from contextlib import closing
from pathlib import Path

from gammatrade.core.models import Bar, timeframe_ms

VERSION = 2  # 1 had daily bars that ended at the wrong hour
SCHEMA = """
CREATE TABLE IF NOT EXISTS bars (
    source TEXT, symbol TEXT, timeframe TEXT, timestamp_ms INTEGER,
    open REAL, high REAL, low REAL, close REAL, volume REAL,
    PRIMARY KEY (source, symbol, timeframe, timestamp_ms)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS ranges (
    source TEXT, symbol TEXT, timeframe TEXT, start_ms INTEGER, end_ms INTEGER
);
"""


def data_folder() -> Path:
    """``~/.gammatrade``, or the folder in GAMMATRADE_HOME."""
    return Path(os.getenv("GAMMATRADE_HOME") or Path.home() / ".gammatrade")


class BarCache:
    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path else data_folder() / "bars.db"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db:
            if db.execute("PRAGMA user_version").fetchone()[0] < VERSION:
                db.executescript(
                    f"DROP TABLE IF EXISTS bars; DROP TABLE IF EXISTS ranges; PRAGMA user_version={VERSION}"
                )
            db.executescript(SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=30)

    def get(
        self,
        source: str,
        symbol: str,
        timeframe: str,
        start_ms: int,
        end_ms: int,
        download: Callable[[int, int], Sequence[Bar]],
        adjusts: bool = False,
    ) -> list[Bar]:
        """Bars closing after ``start_ms`` and up to ``end_ms``. Downloads what is missing.

        With ``adjusts``, a split or dividend changes the prices before it. New bars then don't
        fit the old ones, so all of them are downloaded again.
        """
        key = (source, symbol, timeframe)
        with closing(self._connect()) as db:
            gaps = self._gaps(db, key, start_ms, end_ms)
            if adjusts and gaps and self._changed(db, key, download):
                with db:
                    for table in ("bars", "ranges"):
                        db.execute(f"DELETE FROM {table} WHERE source=? AND symbol=? AND timeframe=?", key)
                gaps = [(start_ms, end_ms)]
            for gap_start, gap_end in gaps:
                bars = [b for b in download(gap_start, gap_end) if gap_start < b.timestamp_ms <= gap_end]
                rows = [(*key, b.timestamp_ms, b.open, b.high, b.low, b.close, b.volume) for b in bars]
                with db:
                    db.executemany("INSERT OR REPLACE INTO bars VALUES (?,?,?,?,?,?,?,?,?)", rows)
                    # The venue may still be adding the newest bars, so ask for those again
                    if bars and gap_end == end_ms:
                        gap_end = min(gap_end, bars[-1].timestamp_ms + timeframe_ms(timeframe) - 1)
                    if bars:
                        db.execute("INSERT INTO ranges VALUES (?,?,?,?,?)", (*key, gap_start, gap_end))
            found = db.execute(
                "SELECT timestamp_ms, open, high, low, close, volume FROM bars WHERE source=? AND symbol=? "
                "AND timeframe=? AND timestamp_ms>? AND timestamp_ms<=? ORDER BY timestamp_ms",
                (*key, start_ms, end_ms),
            )
            return [Bar(symbol, *row) for row in found]

    @staticmethod
    def _changed(
        db: sqlite3.Connection, key: tuple[str, str, str], download: Callable[[int, int], Sequence[Bar]]
    ) -> bool:
        """Whether the newest bars in the cache have other prices by now."""
        known = dict(
            db.execute(
                "SELECT timestamp_ms, close FROM bars WHERE source=? AND symbol=? AND timeframe=? "
                "ORDER BY timestamp_ms DESC LIMIT 5",
                key,
            )
        )
        if not known:
            return False
        fresh = download(min(known) - 1, max(known))
        return any(abs(b.close / known[b.timestamp_ms] - 1) > 1e-5 for b in fresh if b.timestamp_ms in known)

    @staticmethod
    def _gaps(
        db: sqlite3.Connection, key: tuple[str, str, str], start_ms: int, end_ms: int
    ) -> list[tuple[int, int]]:
        ranges = db.execute(
            "SELECT start_ms, end_ms FROM ranges WHERE source=? AND symbol=? AND timeframe=? ORDER BY start_ms",
            key,
        )
        gaps, position = [], start_ms
        for start, end in ranges:
            if start > position:
                gaps.append((position, min(start, end_ms)))
            position = max(position, end)
            if position >= end_ms:
                break
        if position < end_ms:
            gaps.append((position, end_ms))
        return [(a, b) for a, b in gaps if a < b]
