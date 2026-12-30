"""Built-in external data adapters (O-Adapters) and plugin resolution."""

from __future__ import annotations

import asyncio
import csv
import json
import time
import urllib.parse
import urllib.request
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from gammatrade.adapters.base import ExternalAdapter
from gammatrade.core.models import DataEvent
from gammatrade.plugins import Part, available, find, named


def _parse_timestamp_ms(raw: str) -> int:
    text = raw.strip()
    try:
        numeric = float(text)
    except ValueError:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return int(dt.timestamp() * 1000)
    # Values >= 1e10 (year 2286 in seconds, April 1970 in ms) are epoch milliseconds; smaller are seconds.
    return int(numeric) if abs(numeric) >= 1e10 else int(numeric * 1000)


def _coerce_value(raw: str) -> Any:
    text = raw.strip()
    if text == "":
        return None
    lower = text.lower()
    if lower in ("true", "false"):
        return lower == "true"
    try:
        return float(text)
    except ValueError:
        return text


def load_events_csv(
    path: str | Path,
    source: str = "",
    time_column: str = "",
) -> list[DataEvent]:
    """Load timestamped external data events from a CSV or JSONL file.

    CSV files must include a timestamp column (``timestamp_ms``, ``timestamp``, ``time``, or ``date``,
    unless ``time_column`` is specified). Optional ``source`` column overrides the default source name.
    All remaining columns are coerced to numeric/boolean/string values in ``DataEvent.values``.
    """
    file = Path(path)
    if not file.is_file():
        raise ValueError(f"External data file not found: {file}")
    default_source = source or file.stem
    events: list[DataEvent] = []

    if file.suffix.lower() in (".jsonl", ".ndjson"):
        for line in file.read_text(encoding="utf-8-sig").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            ts_raw = row.get(time_column) if time_column else None
            if ts_raw is None and not time_column:
                for key in ("timestamp_ms", "timestamp", "time", "date"):
                    if row.get(key) is not None:
                        ts_raw = row[key]
                        break
            if ts_raw is None:
                raise ValueError(f"{file}: JSONL record is missing a timestamp field")
            ts_ms = _parse_timestamp_ms(str(ts_raw))
            ev_source = str(row.get("source") or default_source)
            values = row.get("values")
            if not isinstance(values, dict):
                values = {
                    k: v
                    for k, v in row.items()
                    if k not in ("source", "timestamp_ms", "timestamp", "time", "date", time_column)
                }
            events.append(DataEvent(ev_source, ts_ms, dict(values)))
        return sorted(events, key=lambda e: e.timestamp_ms)

    with file.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames:
            return []
        fields = {name.strip().lower(): name for name in reader.fieldnames}
        ts_col = ""
        if time_column:
            ts_col = fields.get(time_column.lower(), "")
        else:
            for candidate in ("timestamp_ms", "timestamp", "time", "date"):
                if candidate in fields:
                    ts_col = fields[candidate]
                    break
        if not ts_col:
            raise ValueError(f"{file}: expected a timestamp column (timestamp_ms, timestamp, time, or date)")
        src_col = fields.get("source", "")
        for row in reader:
            raw_ts = row.get(ts_col, "")
            if not raw_ts or not raw_ts.strip():
                continue
            ts_ms = _parse_timestamp_ms(raw_ts)
            ev_source = (row.get(src_col) or "").strip() if src_col else default_source
            ev_source = ev_source or default_source
            row_values: dict[str, Any] = {}
            for col, raw_val in row.items():
                if col in (ts_col, src_col) or raw_val is None:
                    continue
                val = _coerce_value(raw_val)
                if val is not None:
                    row_values[col.strip()] = val
            events.append(DataEvent(ev_source, ts_ms, row_values))
    return sorted(events, key=lambda e: e.timestamp_ms)


class CSVExternalAdapter(ExternalAdapter):
    """Past events from a CSV or JSONL file."""

    name = "csv_events"
    path = ""
    source = ""
    time_column = ""

    def fetch_events(self, start_ms: int, end_ms: int) -> Sequence[DataEvent]:
        if not self.path:
            raise ValueError("csv_events requires a `path` parameter (e.g. csv_events:path=macro.csv)")
        events = load_events_csv(self.path, source=self.source, time_column=self.time_column)
        return [e for e in events if start_ms <= e.timestamp_ms <= end_ms]

    def events_since(self, start_ms: int) -> int:
        return 0  # the whole file

    async def fetch(self) -> DataEvent | None:
        return None


class OpenMeteoAdapter(ExternalAdapter):
    """Current weather from Open-Meteo, which needs no key."""

    name = "open_meteo"
    latitude = 40.7128
    longitude = -74.0060
    interval = 900.0

    def __init__(
        self, latitude: float = 40.7128, longitude: float = -74.0060, interval: float = 900.0
    ) -> None:
        super().__init__(latitude=latitude, longitude=longitude, interval=interval)
        fields = "temperature_2m,relative_humidity_2m,precipitation,wind_speed_10m,weather_code"
        query = urllib.parse.urlencode(
            {"latitude": self.latitude, "longitude": self.longitude, "current": fields}
        )
        self._url = f"https://api.open-meteo.com/v1/forecast?{query}"

    async def fetch(self) -> DataEvent | None:
        current = await asyncio.to_thread(self._download)
        return DataEvent(
            self.name,
            int(time.time() * 1000),
            {
                "temperature_celsius": current["temperature_2m"],
                "humidity_percent": current["relative_humidity_2m"],
                "precipitation_mm": current["precipitation"],
                "wind_speed_kmh": current["wind_speed_10m"],
                "weather_code": current["weather_code"],
            },
        )

    def _download(self) -> dict[str, float]:
        with urllib.request.urlopen(self._url, timeout=15) as answer:
            return json.load(answer)["current"]


EXTERNAL_ADAPTERS: dict[str, type[ExternalAdapter]] = named([CSVExternalAdapter, OpenMeteoAdapter])


def available_external_adapters() -> dict[str, type[ExternalAdapter]]:
    """Return built-in and entry-point registered external data adapters."""
    return available("external adapter", EXTERNAL_ADAPTERS)


def find_external_adapter(spec: str) -> type[ExternalAdapter]:
    """Resolve an external adapter class from a registry name, file path, or module spec."""
    return find("external adapter", ExternalAdapter, spec, EXTERNAL_ADAPTERS)


def create_external_adapter(spec: Any) -> ExternalAdapter:
    """Instantiate an external adapter from a ``Part``, spec string, mapping, or instance."""
    if isinstance(spec, ExternalAdapter):
        return spec
    if isinstance(spec, type) and issubclass(spec, ExternalAdapter):
        return spec()
    part = Part.read(spec)
    return find_external_adapter(part.use)(**part.params)
