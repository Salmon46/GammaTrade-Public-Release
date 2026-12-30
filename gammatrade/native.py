"""Strategies written in C++, and the compiler for them."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import uuid
from ctypes import byref
from pathlib import Path
from typing import Any, ClassVar

from gammatrade.core import _native
from gammatrade.core.models import Bar, DataEvent, Exits, Order, OrderBook, OrderType, Report, Tick
from gammatrade.core.parts import Native, bars_to_c, book_to_c, event_to_c, library_plugins, order_from_c
from gammatrade.strategy import Broker, Strategy


class NativeStrategy(Native, Strategy):
    """A strategy from a C++ library.

    A backtest runs it entirely in C++. In a session it gets its prices and sends its orders like
    any other strategy.
    """

    _is_base: ClassVar[bool] = True
    _struct = _native.Strategy

    def __init__(self, **params: Any) -> None:
        super().__init__(**params)
        self._c: Any = None
        self._error: str | BaseException = ""

    def __del__(self) -> None:
        self._destroy()

    def start(self, broker: Broker) -> None:
        self._destroy()
        self._c = self.create()
        self._host = self._make_host()
        super().start(broker)

    def on_start(self) -> None:
        self._call("on_start")

    def warm_up(self, bar: Bar) -> bool:
        super().warm_up(bar)
        self._c.warm_up(self._c.self, bars_to_c([bar]))
        return True

    def on_bar(self, bar: Bar) -> None:
        self._call("on_bar", bars_to_c([bar]))

    def on_tick(self, tick: Tick) -> None:
        self._call("on_tick", tick.symbol.encode(), tick.price, tick.bid, tick.ask, tick.timestamp_ms)

    def on_order(self, report: Report) -> None:
        if self._c is not None:
            self._call("on_order", byref(report_to_c(report)))

    def on_data(self, event: DataEvent) -> None:
        if self._c is not None and self._c.on_data:
            c_event, _keep = event_to_c(event)
            self._call("on_data", byref(c_event))

    def on_book(self, book: OrderBook) -> None:
        if self._c is not None and self._c.on_book:
            c_book = book_to_c(book)
            self._call("on_book", byref(c_book))

    def _call(self, name: str, *args: Any) -> None:
        getattr(self._c, name)(self._c.self, byref(self._host), *args)
        if self._error:
            error, self._error = self._error, ""
            raise error if isinstance(error, BaseException) else ValueError(error)

    def _destroy(self) -> None:
        c, self._c = getattr(self, "_c", None), None
        if c is not None:
            c.destroy(c.self)

    def _make_host(self) -> _native.Host:
        """The functions of `Strategy` that C++ can call. An error waits until C++ has returned."""

        def guard(function: Any, failed: Any = None) -> Any:
            def call(_: Any, *args: Any) -> Any:
                try:
                    return function(*args)
                except BaseException as error:
                    self._error = self._error or error
                    return failed

            return call

        def submit(order: Any, out: Any) -> None:
            o = order_from_c(order.contents)
            new = Order(
                client_order_id=o.client_order_id or uuid.uuid4().hex,
                symbol=o.symbol, side=o.side, quantity=o.quantity, type=o.type,
                time_in_force=o.time_in_force, limit_price=o.limit_price, stop_price=o.stop_price,
                reduce_only=o.reduce_only, post_only=o.post_only, exits=o.exits,
                created_ms=self.broker.now_ms,
            )  # fmt: skip
            out[0] = report_to_c(self.broker.submit(new))

        def cancel(order_id: bytes) -> int:
            self.broker.cancel(order_id.decode())
            return 1

        def amend(order_id: bytes, new_qty: float, new_limit: float, new_stop: float, out: Any) -> int:
            rep = self.broker.amend(
                order_id.decode(), quantity=new_qty, limit_price=new_limit, stop_price=new_stop
            )
            if rep is not None and out:
                out[0] = report_to_c(rep)
                return 1
            return 0

        def set_exits(symbol: bytes, stop: float, target: float, trailing: float) -> int:
            return int(self.broker.engine.set_exits(symbol.decode(), Exits(stop, target, trailing)))

        def position(symbol: bytes, out: Any) -> None:
            out[0] = self.broker.engine.position_struct(symbol.decode())

        def account(out: Any) -> None:
            out[0] = self.broker.engine.snapshot_struct()

        def fail(message: bytes) -> None:
            self._error = self._error or message.decode(errors="replace")

        def is_closing(symbol: bytes) -> int:
            sym = symbol.decode()
            return int(any(o.reduce_only and o.type is OrderType.MARKET for o in self.open_orders(sym)))

        types: dict[str, Any] = {field[0]: field[1] for field in _native.Host._fields_}
        return _native.Host(
            None,
            types["submit"](guard(submit)),
            types["cancel"](guard(cancel, 0)),
            types["amend"](guard(amend, 0)),
            types["set_exits"](guard(set_exits, 0)),
            types["position"](guard(position)),
            types["account"](guard(account)),
            types["last_price"](guard(lambda s: self.broker.engine.last_price(s.decode()), 0.0)),
            types["is_closing"](guard(is_closing, 0)),
            types["fail"](guard(fail)),
        )


def report_to_c(r: Report) -> _native.Report:
    return _native.Report(
        0, r.client_order_id.encode(), r.symbol.encode(), r.side, r.status, r.reject_reason, r.is_exit,
        r.quantity, r.filled_quantity, r.average_price, r.last_quantity, r.last_price, r.commission,
        r.realized_pnl, r.timestamp_ms, r.message.encode()[:159],
    )  # fmt: skip


# Compiling

ENDING = {"win32": ".dll", "darwin": ".dylib"}.get(sys.platform, ".so")

_CMAKE = """cmake_minimum_required(VERSION 3.16)
project(plugin CXX)
set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)
if(NOT CMAKE_BUILD_TYPE)
  set(CMAKE_BUILD_TYPE Release)
endif()
add_library(plugin SHARED "{source}")
target_include_directories(plugin PRIVATE "{include}")
set_target_properties(plugin PROPERTIES CXX_VISIBILITY_PRESET hidden)
install(TARGETS plugin RUNTIME DESTINATION . LIBRARY DESTINATION .)
"""


def include_folder() -> Path:
    """Where sdk.hpp is."""
    here = Path(__file__).resolve().parent
    # Prefer packaged wheel headers, then the source checkout, then site-packages
    for folder in (
        here / "include",
        here.parent / "cpp" / "include",
        Path(sysconfig.get_path("platlib")) / "gammatrade" / "include",
    ):
        if (folder / "gammatrade" / "sdk.hpp").is_file():
            return folder
    raise ImportError("The C++ headers are missing. Reinstall GammaTrade")


def _find_cmake() -> str | None:
    found = shutil.which("cmake") or shutil.which("cmake", path=str(Path(sys.executable).parent))
    if found or sys.platform != "win32":
        return found
    vswhere = Path(r"C:\Program Files (x86)\Microsoft Visual Studio\Installer\vswhere.exe")
    if vswhere.is_file():
        probe = subprocess.run(
            [str(vswhere), "-latest", "-products", "*", "-property", "installationPath"],
            capture_output=True,
            text=True,
        )
        install = probe.stdout.strip()
        if install:
            candidate = Path(install) / "Common7/IDE/CommonExtensions/Microsoft/CMake/CMake/bin/cmake.exe"
            if candidate.is_file():
                return str(candidate)
    return None


def build(source: str | Path, output: str | Path | None = None) -> Path:
    """Compile a C++ plugin file into a shared library. Requires CMake and a C++17 compiler."""
    source = Path(source).resolve()
    if not source.is_file():
        raise ValueError(f"Source file not found: {source}")
    output = Path(output).resolve() if output else source.with_suffix(ENDING)
    cmake = _find_cmake()
    if cmake is None:
        raise ValueError("CMake not found. Install it with `pip install cmake` alongside a C++17 compiler.")
    with tempfile.TemporaryDirectory(prefix="gammatrade-build-") as folder:
        text = _CMAKE.format(source=source.as_posix(), include=include_folder().as_posix())
        (Path(folder) / "CMakeLists.txt").write_text(text, encoding="utf-8")
        for step in (
            [cmake, "-S", folder, "-B", f"{folder}/build"],
            [cmake, "--build", f"{folder}/build", "--config", "Release"],
            [cmake, "--install", f"{folder}/build", "--config", "Release", "--prefix", f"{folder}/out"],
        ):
            done = subprocess.run(step, capture_output=True, text=True, errors="replace")
            if done.returncode:
                lines = (done.stdout + done.stderr).splitlines()
                errors = [line.strip() for line in lines if "error" in line.lower()]
                raise ValueError(f"{source.name} doesn't compile:\n" + "\n".join((errors or lines)[:15]))
        built = next(p for p in (Path(folder) / "out").iterdir() if p.suffix == ENDING)
        output.parent.mkdir(parents=True, exist_ok=True)
        staged = output.with_name(f".{output.name}.{os.getpid()}.tmp")
        try:
            shutil.copyfile(built, staged)
            os.replace(staged, output)
        except PermissionError:
            staged.unlink(missing_ok=True)
            raise ValueError(f"{output} is in use. Stop the sessions that run it first") from None
        except BaseException:
            staged.unlink(missing_ok=True)
            raise
    library_plugins(output)  # fails now if it isn't a plugin
    return output


def describe(path: str | Path) -> list[tuple[str, str, dict[str, float]]]:
    """Kind, name and parameters of each plugin in a library."""
    kinds = {
        _native.GT_STRATEGY: "strategy",
        _native.GT_RISK_RULE: "risk rule",
        _native.GT_EXECUTION_MODEL: "execution model",
    }
    return [
        (
            kinds.get(p.kind, "unknown"),
            p.name.decode(),
            {p.defaults[i].name.decode(): p.defaults[i].value for i in range(p.default_count)},
        )
        for p in library_plugins(Path(path))
    ]
