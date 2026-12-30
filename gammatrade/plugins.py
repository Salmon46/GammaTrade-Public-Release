"""Finds the parts a run is made of: strategies, risk rules, execution models and so on.

Every kind of part is chosen the same way, in Python, in ``gammatrade.toml`` and on the command line:

- by name, if it comes with GammaTrade or an installed package
- ``file.py`` or ``file.py:Class``, and ``package.module:Class``
- ``library.dll:name`` for one written in C++, or ``.so`` and ``.dylib``
"""

from __future__ import annotations

import dataclasses
import importlib
import importlib.util
import inspect
import logging
import re
import sys
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any, ClassVar, Self, TypeVar

logger = logging.getLogger("gammatrade")

LIBRARY_ENDINGS = (".dll", ".so", ".dylib")


class Configurable:
    """A class whose public attributes are parameters: ``Breakout(period=50)``."""

    _not_parameters: ClassVar[tuple[str, ...]] = ("name",)

    def __init__(self, **params: Any) -> None:
        known = self.parameters()
        for name, value in params.items():
            if name not in known:
                options = ", ".join(known) or "none"
                raise ValueError(f"{type(self).__name__} has no parameter {name!r} (it has: {options})")
            setattr(self, name, _like(known[name], value, name))

    @classmethod
    def parameters(cls) -> dict[str, Any]:
        """Names and default values of the parameters."""
        found: dict[str, Any] = {}
        for base in reversed(cls.__mro__):
            if issubclass(base, Configurable) and not vars(base).get("_is_base", base is Configurable):
                for name, value in vars(base).items():
                    if not name.startswith("_") and isinstance(value, bool | int | float | str):
                        found[name] = value
        return {name: value for name, value in found.items() if name not in cls._not_parameters}

    def values(self) -> dict[str, Any]:
        """The parameters of this one, as they are now."""
        return {name: getattr(self, name) for name in self.parameters()}


@dataclass(frozen=True)
class Part:
    """A part that isn't created yet, so that every run gets a fresh one."""

    use: str
    params: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def read(cls, value: Any) -> Self:
        """From ``"name"``, ``"name:limit=3"`` with a comma between parameters, or a table with ``use``."""
        if isinstance(value, cls):
            return value
        if isinstance(value, str):
            return cls._from_text(value)
        if isinstance(value, Mapping) and isinstance(value.get("use"), str):
            rest = {k: v for k, v in value.items() if k != "use"}
            if set(rest) == {"params"} and isinstance(rest["params"], Mapping):
                rest = dict(rest["params"])
            return cls(value["use"], rest)
        raise ValueError(f'Name a part with use = "...", not {value!r}')

    @classmethod
    def _from_text(cls, text: str) -> Self:
        # Match the separator preceding `key=value` pairs without breaking Windows drive letters (e.g. path=C:/...)
        match = re.search(r":(?=[A-Za-z_]\w*=)", text)
        if not match:
            return cls(text)
        use, rest = text[: match.start()], text[match.end() :]
        params = {}
        for item in rest.split(","):
            name, equals, value = item.partition("=")
            if not equals:
                raise ValueError(f"Write parameters as name=value, not {item!r}")
            params[name.strip()] = value.strip()
        return cls(use, params)

    def absolute(self) -> Part:
        """The same part, but independent of the current folder."""
        return dataclasses.replace(self, use=absolute(self.use))


Kind = TypeVar("Kind")


def find(
    kind: str,
    base: type[Kind],
    spec: str,
    built_in: Mapping[str, type[Kind]],
    from_library: Callable[[Path, str], type[Kind]] | None = None,
) -> type[Kind]:
    """The class that ``spec`` stands for. ``kind`` is what to call it in messages, such as "risk rule"."""
    known = available(kind, built_in)
    if spec in known:
        return known[spec]
    source, name = split(spec)
    if source.endswith(LIBRARY_ENDINGS):
        if from_library is None:
            raise ValueError(f"A {kind} can't come from a compiled library")
        if not Path(source).is_file():
            raise ValueError(f"There is no file {source}")
        return from_library(Path(source), name)
    if source.endswith(".py"):
        module = import_file(Path(source))
    elif name:
        module = importlib.import_module(source)
    else:
        options = ", ".join(sorted(known))
        raise ValueError(f"No {kind} called {spec!r}. Use one of {options or 'your own'}, or a .py file")

    classes = {cls.__name__: cls for cls in classes_in(module, base)}
    if name:
        if name not in classes:
            raise ValueError(f"{source} has no {kind} {name!r} (it has: {', '.join(classes) or 'none'})")
        return classes[name]
    if len(classes) != 1:
        raise ValueError(
            f"{source} has {len(classes)} classes for a {kind}. Pick one with {source}:ClassName"
        )
    return next(iter(classes.values()))


def available(kind: str, built_in: Mapping[str, type[Kind]]) -> dict[str, type[Kind]]:
    """What comes with GammaTrade, and what installed packages offer."""
    found = dict(built_in)
    for entry in entry_points(group=group(kind)):
        try:
            found[entry.name] = entry.load()
        except Exception as error:  # a broken package shouldn't take the others with it
            logger.warning("The %s %s can't be loaded: %s", kind, entry.name, error)
    return found


def group(kind: str) -> str:
    """The entry point group for packages: gammatrade.risk_rules for a risk rule."""
    plural = f"{kind[:-1]}ies" if kind.endswith("y") else f"{kind}s"
    return f"gammatrade.{plural.replace(' ', '_')}"


def named(classes: Iterable[type[Kind]]) -> dict[str, type[Kind]]:
    """By their ``name`` attribute, leaving out classes without one of their own."""
    return {vars(cls)["name"]: cls for cls in classes if "name" in vars(cls)}


def split(spec: str) -> tuple[str, str]:
    """("rules.py", "Name") for rules.py:Name. The colon after a Windows drive letter isn't a separator."""
    source, separator, name = spec.rpartition(":")
    return (source, name) if separator and len(source) > 1 else (spec, "")


def absolute(spec: str) -> str:
    """The same spec with the full path, if it is a file."""
    source, name = split(spec)
    if not source.endswith((".py", *LIBRARY_ENDINGS)):
        return spec
    return f"{Path(source).resolve()}{':' + name if name else ''}"


def import_file(path: Path) -> Any:
    if not path.is_file():
        raise ValueError(f"There is no file {path}")
    name = f"gammatrade_user_{path.stem}"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # so that worker processes and dataclasses can find it
    # Lets the file import others next to it
    folder = str(path.resolve().parent)
    if folder not in sys.path:
        sys.path.insert(0, folder)
    spec.loader.exec_module(module)
    return module


def classes_in(module: Any, base: type[Kind]) -> list[type[Kind]]:
    """Subclasses of ``base`` that the module defines itself."""
    return [
        cls
        for _, cls in inspect.getmembers(module, inspect.isclass)
        if issubclass(cls, base) and cls.__module__ == module.__name__
    ]


def _like(default: Any, value: Any, name: str) -> Any:
    """Convert a parameter to the type of its default, so "20" from the command line works."""
    if isinstance(default, bool):
        if str(value).lower() in ("true", "1", "yes"):
            return True
        if str(value).lower() in ("false", "0", "no"):
            return False
        raise ValueError(f"{name} must be true or false, not {value!r}")
    if isinstance(default, str):
        return str(value)
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a number, not {value!r}") from None
    if isinstance(default, float):
        return number
    if number != int(number):
        raise ValueError(f"{name} must be a whole number, not {value!r}")
    return int(number)
