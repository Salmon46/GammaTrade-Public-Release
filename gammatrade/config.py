"""Settings from ``gammatrade.toml`` and keys from ``.env``."""

from __future__ import annotations

import dataclasses
import datetime
import math
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from gammatrade.core.models import CostConfig, InstrumentSpec, RiskConfig, timeframe_ms
from gammatrade.plugins import Part

FILE_NAME = "gammatrade.toml"


@dataclass
class RunConfig:
    """Everything a run needs. Command line options override the file."""

    strategy: str = "sma_crossover"
    symbols: list[str] = field(default_factory=lambda: ["BTC/USD"])
    source: str = "coinbase"  # where prices come from
    venue: str = ""  # where to trade, by default the source
    router: Any = None  # picks the broker of each new position, if there are several
    timeframe: str = "1h"
    start: str = ""  # of a backtest, such as 2026-01-31
    end: str = ""
    params: dict[str, Any] = field(default_factory=dict)
    costs: dict[str, Any] = field(default_factory=dict)
    risk: dict[str, Any] = field(default_factory=dict)
    grid: dict[str, list[Any]] = field(default_factory=dict)  # values for optimize to try
    checks: list[Any] = field(default_factory=list)  # tests for verify, by default all
    require_verified: bool = False  # refuse real money until `gammatrade verify` passes
    webhook: str = ""
    observers: list[Any] = field(default_factory=list)  # session observers
    external: list[Any] = field(default_factory=list)  # external data adapters
    instruments: dict[str, dict[str, Any]] = field(default_factory=dict)  # per-symbol InstrumentSpec rules

    def cost_config(self, **defaults: Any) -> CostConfig:
        return _build(CostConfig, "costs", defaults | self.costs)

    def risk_config(self, **defaults: Any) -> RiskConfig:
        return _build(RiskConfig, "risk", defaults | self.risk)

    def instrument_specs(self) -> dict[str, InstrumentSpec]:
        specs: dict[str, InstrumentSpec] = {}
        for symbol, raw in self.instruments.items():
            if not isinstance(raw, dict):
                raise ValueError(f"instruments.{symbol} must be a section, not {raw!r}")
            data = {"symbol": symbol, **raw}
            specs[symbol] = _build(InstrumentSpec, f"instruments.{symbol}", data)
        return specs


def read_config(path: str | Path | None = None) -> RunConfig:
    """Read a file, or ``gammatrade.toml`` in the current folder if there is one."""
    file = Path(path or FILE_NAME)
    if not file.is_file():
        if path:
            raise ValueError(f"There is no file {file}")
        return RunConfig()
    try:
        raw = tomllib.loads(file.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as error:
        raise ValueError(f"{file}: {error}") from error
    for name in ("start", "end"):
        if isinstance(raw.get(name), datetime.date):  # TOML has dates of its own
            raw[name] = raw[name].isoformat()
    if "venue" in raw:
        raw.setdefault("source", raw["venue"])
    config = _build(RunConfig, str(file), raw)
    config.symbols = list(dict.fromkeys(config.symbols))
    timeframe_ms(config.timeframe)
    # Fail now, not after the prices are downloaded
    config.cost_config()
    config.risk_config()
    config.instrument_specs()
    return config


def load_env(path: str | Path = ".env") -> None:
    """Add the KEY=value lines of a file to the environment. Variables that are set win."""
    file = Path(path)
    if not file.is_file():
        return
    for line in file.read_text(encoding="utf-8-sig").splitlines():
        name, separator, value = line.strip().removeprefix("export ").partition("=")
        if separator and not name.startswith("#"):
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            else:
                value = value.split(" #")[0].rstrip()
            os.environ.setdefault(name.strip(), value)


def _build(kind: Any, where: str, values: dict[str, Any]) -> Any:
    names = [f.name for f in dataclasses.fields(kind)]
    unknown = [name for name in values if name not in names]
    if unknown:
        raise ValueError(f"{where}: unknown setting {', '.join(unknown)}. There are: {', '.join(names)}")
    values = dict(values)
    defaults = kind()
    for name, value in list(values.items()):
        expected = type(getattr(defaults, name))
        if expected is float and isinstance(value, int) and not isinstance(value, bool):
            continue
        if expected is type(None):  # a part, by name or as a section
            values[name] = _read_part(where, name, value)
            continue
        if expected is tuple and isinstance(value, list):
            values[name] = tuple(_read_part(where, name, item) for item in value)
            continue
        if type(value) is not expected:
            raise ValueError(f"{where}: {name} must be {_KINDS[expected]}, not {value!r}")
    return kind(**values)


def _read_part(where: str, name: str, value: Any) -> Any:
    try:
        return Part.read(value)
    except ValueError as error:
        raise ValueError(f"{where}: {name}: {error}") from None


_KINDS = {
    float: "a number",
    int: "a whole number",
    bool: "true or false",
    str: "text",
    list: "a list",
    dict: "a section",
}


def read_values(text: Any) -> list[Any]:
    """The values in 5,10,20 or 5:20:5."""
    if not isinstance(text, str):
        return list(text) if isinstance(text, list) else [text]
    found: list[Any] = []
    for part in text.split(","):
        numbers = [_value(n) for n in part.split(":")]
        if len(numbers) != 3 or not all(is_number(n) for n in numbers):
            found.append(_value(part))
            continue
        first, last, step = numbers
        if step <= 0 or last < first:
            raise ValueError(f"Write a range as first:last:step, such as 5:50:5, not {part!r}")
        count = math.floor((last - first) / step + 1e-9) + 1
        found += [round(first + i * step, 10) for i in range(count)]
    return found


def _value(text: str) -> Any:
    for kind in (int, float):
        try:
            return kind(text)
        except ValueError:
            continue
    return text.strip()


def is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)
