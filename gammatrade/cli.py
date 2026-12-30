"""The ``gammatrade`` command."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import dataclasses
import itertools
import json
import logging
import math
import os
import re
import signal
import sys
import time
import webbrowser
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from rich import box
from rich.console import Console
from rich.logging import RichHandler
from rich.padding import Padding
from rich.table import Table

import gammatrade
from gammatrade.backtest import BacktestResult, backtest, optimize, walk_forward
from gammatrade.backtest.optimize import OBJECTIVES
from gammatrade.config import FILE_NAME, RunConfig, is_number, load_env, read_config, read_values
from gammatrade.core.models import TIMEFRAMES, Bar, RiskConfig, timeframe_ms, to_datetime
from gammatrade.data import load_bars, parse_date, read_csv, synthetic_bars, write_csv
from gammatrade.plugins import Part, absolute, available
from gammatrade.strategy import available_strategies, find_strategy, load_strategy

console = Console()

TEMPLATE = '''"""{title}: describe your idea here."""

from gammatrade import Bar, Strategy
from gammatrade.indicators import EMA, RSI, crossed_above


class {title}(Strategy):
    # Parameters. Change them with --param fast=10, or let `gammatrade optimize` search.
    fast = 12
    slow = 48
    max_rsi = 70.0
    allocation = 0.9  # part of the equity to invest
    stop_loss = 0.05  # close 5% below the entry

    def on_start(self) -> None:
        self.fast_average = self.indicator(EMA, self.fast)
        self.slow_average = self.indicator(EMA, self.slow)
        self.rsi = self.indicator(RSI, 14)

    def on_bar(self, bar: Bar) -> None:
        fast, slow = self.fast_average[bar.symbol], self.slow_average[bar.symbol]
        position = self.position(bar.symbol)

        if not position.is_open and crossed_above(fast, slow) and self.rsi[bar.symbol].value < self.max_rsi:
            quantity = self.size(bar.symbol, self.allocation / {symbols})
            self.buy(bar.symbol, quantity, stop_loss=bar.close * (1 - self.stop_loss))
        elif position.is_open and fast.value < slow.value:
            self.close(bar.symbol)
'''

CPP_TEMPLATE = """// {title}: describe your idea here.

#include <gammatrade/sdk.hpp>

#include <map>

using namespace gammatrade::sdk;

class {title} : public Strategy {
public:
  // Change them with --param fast=10, or let `gammatrade optimize` search
  static Params defaults() {
    return {{"fast", 12}, {"slow", 48}, {"max_rsi", 70.0}, {"allocation", 0.9}, {"stop_loss", 0.05}};
  }

  explicit {title}(const Params &params)
      : fast_(params.whole("fast")),
        slow_(params.whole("slow")),
        max_rsi_(params.get("max_rsi")),
        allocation_(params.get("allocation")),
        stop_loss_(params.get("stop_loss")) {}

  // Every bar comes here first, also the old ones at the start
  void update(const GtBar &bar) override {
    auto &state = state_.try_emplace(bar.symbol, State{EMA(fast_), EMA(slow_), RSI(14)}).first->second;
    state.fast.update(bar.close);
    state.slow.update(bar.close);
    state.rsi.update(bar.close);
  }

  void on_bar(const GtBar &bar) override {
    const State &state = state_.at(bar.symbol);
    if (!state.fast.ready() || !state.slow.ready() || !state.rsi.ready()) {
      return;
    }
    const bool is_open = position(bar.symbol).quantity != 0.0;
    if (!is_open && crossed_above(state.fast, state.slow) && *state.rsi.value() < max_rsi_) {
      buy(bar.symbol, size(bar.symbol, allocation_ / {symbols}), {bar.close * (1 - stop_loss_)});
    } else if (is_open && *state.fast.value() < *state.slow.value()) {
      close(bar.symbol);
    }
  }

private:
  struct State {
    EMA fast;
    EMA slow;
    RSI rsi;
  };
  int fast_;
  int slow_;
  double max_rsi_;
  double allocation_;
  double stop_loss_;
  std::map<std::string, State> state_;
};

GAMMATRADE_PLUGINS(strategy<{title}>("{name}"))
"""

CONFIG_TEMPLATE = """# Settings for the gammatrade command in this folder. Options on the command line win.
strategy = "{file}"
symbols = {symbols}
source = "{source}"
timeframe = "1h"

[params]
# fast = 12

[grid]  # what `gammatrade optimize` tries
fast = [6, 12, 24]
slow = [36, 48, 96]

[costs]
cash = 10000
commission_bps = 25  # 0.25% of each trade
slippage_bps = 5

[risk]
max_drawdown = 0.25
"""


def main(argv: Sequence[str] | None = None) -> None:
    # Windows still uses old code pages when the output goes to a file
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    load_env()
    args = _parser().parse_args(argv)
    try:
        args.run(args)
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as error:
        from gammatrade.live.state import SessionInUse
        from gammatrade.venues import VenueError

        expected = isinstance(error, ValueError | OSError | VenueError | SessionInUse | ImportError)
        if not expected or os.getenv("GAMMATRADE_DEBUG"):
            raise
        console.print(f"[red]Error:[/red] {_escape(str(error))}", highlight=False, soft_wrap=True)
        sys.exit(1)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="gammatrade", description=gammatrade.__doc__)
    parser.add_argument("--version", action="version", version=f"gammatrade {gammatrade.__version__}")
    commands = parser.add_subparsers(required=True, metavar="command")

    def command(name: str, run: Any, help: str) -> argparse.ArgumentParser:
        sub = commands.add_parser(name, help=help, description=help)
        sub.set_defaults(run=run)
        return sub

    sub = command("new", _new, "Create a new Python or C++ strategy and gammatrade.toml")
    sub.add_argument("name", help="strategy file name (e.g. momentum)")
    sub.add_argument("--symbols", type=_symbols, default=["BTC/USD", "ETH/USD"])
    sub.add_argument("--source", default="coinbase")
    sub.add_argument("--cpp", action="store_true", help="create a C++ strategy instead of Python")

    sub = command("build", _build, "Compile a C++ strategy, risk rule, or execution model")
    sub.add_argument("file", help="C++ source file (e.g. my_strategy.cpp)")
    sub.add_argument("-o", "--output", metavar="FILE")

    sub = command("backtest", _backtest, "Run a strategy on historical prices")
    _add_run_options(sub)
    _add_history_options(sub)
    sub.add_argument("--report", metavar="FILE", help="write an HTML report to this file")
    sub.add_argument("--open", action="store_true", help="open the HTML report in the browser")
    sub.add_argument("--trades", metavar="FILE", help="write closed trades to CSV")
    sub.add_argument("--json", action="store_true", help="print summary metrics as JSON")

    sub = command("parity", _parity, "Check that a C++ plugin makes the same trades as a Python strategy")
    sub.add_argument("reference", help="reference strategy (e.g. trend_py.py)")
    sub.add_argument("candidate", help="candidate strategy (e.g. trend.so:trend)")
    sub.add_argument("-p", "--param", action="append", metavar="NAME=VALUE", default=[])
    _add_run_options(sub, strategy=False)
    _add_history_options(sub)
    sub.add_argument("--repeats", type=int, default=3, help="timed runs per strategy (default: 3)")
    sub.add_argument("--tol", type=float, default=1e-6, help="max relative equity difference (default: 1e-6)")
    sub.add_argument("--json", action="store_true", help="print timing and parity results as JSON")

    sub = command("bench", _bench, "Measure strategy speed, engine throughput, or IPC latency")
    _add_run_options(sub)
    _add_history_options(sub)
    sub.add_argument("--runs", type=int, default=10, help="number of timed runs (default: 10)")
    sub.add_argument(
        "--orders",
        type=int,
        default=0,
        help="time the C++ engine on N market orders",
    )
    sub.add_argument(
        "--ipc",
        action="store_true",
        help="time direct calls against the lock-free SPSC ring buffer",
    )
    sub.add_argument("--messages", type=int, default=50_000, help="messages for --ipc (default: 50000)")
    sub.add_argument("--json", action="store_true", help="print benchmark numbers as JSON")

    sub = command("compare", _compare, "Run several strategies on the same prices")
    sub.add_argument("strategies", nargs="*", help="default: all built-in strategies")
    _add_run_options(sub, strategy=False)
    _add_history_options(sub)
    sub.add_argument(
        "--verify",
        action="store_true",
        help="add permutation p-values and Benjamini-Hochberg q-values",
    )
    sub.add_argument("--perm-runs", type=int, default=50, help="permutations per strategy for --verify")

    sub = command(
        "portfolio",
        _portfolio,
        "Combine strategies with portfolio weights and correlation stress tests",
    )
    sub.add_argument("strategies", nargs="*", help="strategies to combine (default: all built-in)")
    _add_run_options(sub, strategy=False)
    _add_history_options(sub)
    sub.add_argument(
        "--allocator",
        choices=["equal_weight", "inverse_vol", "min_variance", "max_sharpe"],
        default="min_variance",
        help="weighting method (default: min_variance)",
    )
    sub.add_argument(
        "--stress-corr",
        type=float,
        default=0.85,
        help="correlation floor used for tail stress (default: 0.85)",
    )
    sub.add_argument("--report", metavar="FILE", help="write an HTML portfolio report")
    sub.add_argument("--json", action="store_true", help="print portfolio metrics as JSON")

    sub = command("optimize", _optimize, "Search parameter values with out-of-sample checks")
    _add_run_options(sub)
    _add_history_options(sub)
    sub.add_argument(
        "--grid",
        action="append",
        metavar="NAME=A,B,C",
        default=[],
        help="values to try (e.g. 5:50:5 expands to 5, 10, ..., 50)",
    )
    sub.add_argument("--objective", choices=OBJECTIVES, default="sharpe")
    sub.add_argument(
        "--train", type=float, default=0.7, help="fraction used to pick parameters (default: 0.7)"
    )
    sub.add_argument("--max-trials", type=int, help="random sample size when the grid is large")
    sub.add_argument("--walk-forward", type=int, metavar="N", help="repeat over N rolling windows")

    sub = command("verify", _verify, "Run AlphaVerify checks on a strategy or trade log")
    _add_run_options(sub)
    _add_history_options(sub)
    sub.add_argument(
        "--grid", action="append", metavar="NAME=A,B,C", default=[], help="grid that was searched"
    )
    sub.add_argument("--tried", type=int, default=0, help="how many variants you tried by hand")
    sub.add_argument(
        "--objective",
        default="sharpe",
        choices=["sharpe", "sortino", "calmar", "profit_factor", "total_return", "expectancy"],
        help="metric scored across checks (default: sharpe)",
    )
    sub.add_argument(
        "--suite",
        action="append",
        choices=["validity", "landscape", "risk", "stress"],
        help="run only these check suites; repeatable",
    )
    sub.add_argument("--check", action="append", metavar="PART", help="run only these checks; repeatable")
    sub.add_argument(
        "--trades-csv",
        metavar="FILE",
        help="verify a CSV of closed trades directly (skips bar-replay checks)",
    )
    sub.add_argument("--report", metavar="FILE", help="write an HTML verification report")
    sub.add_argument("--open", action="store_true", help="open the HTML report in the browser")
    sub.add_argument("--json", action="store_true", help="print the full report as JSON")

    sub = command("download", _download, "Save historical bars to a CSV file")
    _add_run_options(sub, strategy=False)
    _add_history_options(sub)
    sub.add_argument("-o", "--output", required=True, metavar="FILE")

    sub = command("paper", _paper, "Paper trade a strategy on live prices")
    _add_run_options(sub)
    _add_session_options(sub)

    sub = command("live", _live, "Run a strategy on a broker (sandbox account by default)")
    _add_run_options(sub)
    _add_session_options(sub)
    sub.add_argument("--venue", help="broker to send orders to (defaults to --source)")
    sub.add_argument(
        "--router",
        metavar="PART",
        help="order router for multi-venue sessions (e.g. best_price, depth_aware)",
    )
    sub.add_argument(
        "--stream-books", action="store_true", help="stream live L2 order books to Strategy.on_book"
    )
    sub.add_argument(
        "--reconcile-policy",
        choices=["halt", "adopt", "flatten"],
        default="halt",
        help="what to do on startup if broker positions differ (default: halt)",
    )
    sub.add_argument("--real-money", action="store_true", help="trade on the live account")
    sub.add_argument("--yes", action="store_true", help="skip the confirmation prompt")

    sub = command("sessions", _sessions, "List or inspect saved paper and live sessions")
    sub.add_argument("name", nargs="?", help="show fills for this session")
    sub.add_argument("--delete", action="store_true", help="delete saved state without closing positions")

    sub = command("check", _check, "Compare a live or paper session against a backtest of the same window")
    sub.add_argument("name")
    sub.add_argument("--trades", metavar="FILE", help="write live and backtest trades side by side to CSV")

    sub = command("stop", _stop, "Stop a running paper or live session")
    sub.add_argument("name")
    sub.add_argument("--close-positions", action="store_true", help="close open positions before stopping")

    sub = command("parts", _parts, "List available strategies, rules, models, adapters, routers, and checks")
    sub.add_argument("library", nargs="?", help="list plugins exported by a compiled C++ library")
    command("strategies", _strategies, "List built-in and installed strategies")
    sub = command("venues", _venues, "List available venues and data sources")
    sub.add_argument("--all", action="store_true", help="include all CCXT exchanges")
    command("info", _info, "Show versions, C++ core status, and a quick engine timing")
    return parser


def _add_run_options(parser: argparse.ArgumentParser, strategy: bool = True) -> None:
    if strategy:
        parser.add_argument("strategy", nargs="?", help="a name, my_strategy.py or package.module:Class")
        parser.add_argument("-p", "--param", action="append", metavar="NAME=VALUE", default=[])
    parser.add_argument("-c", "--config", metavar="FILE", help=f"settings file (default: {FILE_NAME})")
    parser.add_argument(
        "-s", "--symbols", type=_symbols, metavar="A,B", help="such as BTC/USD,ETH/USD or AAPL"
    )
    parser.add_argument("--source", help="where prices come from (coinbase). See `gammatrade venues`")
    parser.add_argument("-t", "--timeframe", choices=list(TIMEFRAMES))
    parser.add_argument("--cash", type=float, help="starting cash")
    parser.add_argument("--commission-bps", type=float, help="25 means 0.25%% of each trade")
    parser.add_argument("--slippage-bps", type=float)
    parser.add_argument("--max-drawdown", type=float, help="0.2 stops trading 20%% below the peak")
    parser.add_argument("--max-leverage", type=float, help="2 allows positions worth twice the equity")
    parser.add_argument("--allow-short", action="store_true", default=None, help="allow short positions")
    parser.add_argument(
        "--rule",
        action="append",
        metavar="PART",
        help="risk rule (e.g. rules.py:MyRule or cooldown:minutes=30)",
    )
    parser.add_argument("--execution", metavar="PART", help="execution model for fees, slippage, and fills")
    parser.add_argument(
        "--external",
        action="append",
        metavar="PART",
        help="external data adapter (e.g. csv_events:path=macro.csv or open_meteo)",
    )


def _add_history_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--start", metavar="DATE", help="such as 2026-01-31 (default: 180 days ago)")
    parser.add_argument("--end", metavar="DATE")
    parser.add_argument("--csv", metavar="FILE", help="read prices from a file instead")
    parser.add_argument("--no-cache", action="store_true", help="download everything again")


def _add_session_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--name", help="name of the session. Running it again continues it")
    parser.add_argument("--max-daily-loss", type=float, help="0.05 stops trading for the day at -5%%")
    parser.add_argument("--close-on-exit", action="store_true", help="close all positions when stopped")
    parser.add_argument("--observer", action="append", metavar="PART", help="gets all prices and trades")
    parser.add_argument("--webhook", help="Discord, Slack or Telegram address for notifications")
    parser.add_argument("--duration", type=float, metavar="SECONDS", help="stop after this time")
    parser.add_argument("-v", "--verbose", action="store_true")


def _symbols(text: str) -> list[str]:
    found = list(dict.fromkeys(s.strip() for s in text.split(",") if s.strip()))
    if not found:
        raise argparse.ArgumentTypeError("expected symbols such as BTC/USD,ETH/USD")
    return found


def _config(args: argparse.Namespace) -> RunConfig:
    config = read_config(args.config)
    chosen = getattr(args, "strategy", None)
    if chosen and chosen != config.strategy:
        config.strategy = chosen
        config.params, config.grid = {}, {}  # they belong to the other strategy
    if getattr(args, "venue", None) and not args.source:
        config.source = args.venue
    for name in ("symbols", "source", "venue", "timeframe", "start", "end", "webhook", "router"):
        if getattr(args, name, None):
            setattr(config, name, getattr(args, name))
    for pair in getattr(args, "param", []):
        name, separator, value = pair.partition("=")
        if not separator:
            raise ValueError(f"Write parameters as name=value, not {pair!r}")
        config.params[name] = value
    for name in ("cash", "commission_bps", "slippage_bps"):
        if getattr(args, name) is not None:
            config.costs[name] = getattr(args, name)
    for name in ("max_drawdown", "max_daily_loss", "max_leverage", "allow_short"):
        if getattr(args, name, None) is not None:
            config.risk[name] = getattr(args, name)
    if getattr(args, "rule", None):
        config.risk["rules"] = args.rule
    if getattr(args, "execution", None):
        config.costs["model"] = args.execution
    if getattr(args, "observer", None):
        config.observers = args.observer
    if getattr(args, "external", None):
        config.external = args.external
    return config


def _load_events(config: RunConfig, strategy: Any, bars: Sequence[Bar]) -> list[Any]:
    from gammatrade.adapters.external import create_external_adapter

    if not bars:
        return []
    start_ms, end_ms = bars[0].timestamp_ms, bars[-1].timestamp_ms
    adapters = [create_external_adapter(spec) for spec in config.external]
    if strategy is not None:
        adapters.extend(strategy.data_sources())
    events: list[Any] = []
    for adapter in adapters:
        events.extend(adapter.fetch_events(adapter.events_since(start_ms), end_ms))
    return sorted(events, key=lambda e: e.timestamp_ms)


def _load(args: argparse.Namespace, config: RunConfig) -> list[Bar]:
    if args.csv:
        only = args.symbols or []
        # The name is only for files without a symbol column
        bars = read_csv(args.csv, only[0] if len(only) == 1 else Path(args.csv).stem)
        return _between([b for b in bars if not only or b.symbol in only], config)
    if config.source == "synthetic":
        return _between(synthetic_bars(config.symbols, timeframe=config.timeframe), config)
    with console.status(f"Loading {', '.join(config.symbols)} from {config.source}"):
        return load_bars(
            config.symbols,
            config.source,
            config.timeframe,
            config.start or None,
            config.end or None,
            cache=not args.no_cache,
        )


def _between(bars: list[Bar], config: RunConfig) -> list[Bar]:
    first = parse_date(config.start).timestamp() * 1000 if config.start else 0
    last = parse_date(config.end).timestamp() * 1000 if config.end else math.inf
    found = [b for b in bars if first < b.timestamp_ms <= last]
    if not found:
        raise ValueError("There are no prices in that period")
    return found


def _new(args: argparse.Namespace) -> None:
    file = Path(args.name).with_suffix(".cpp" if args.cpp else ".py")
    if not re.fullmatch(r"[A-Za-z_]\w*", file.stem):
        raise ValueError("Use letters, digits and underscores for the name")
    if file.exists():
        raise ValueError(f"{file} already exists")
    title = "".join(part[:1].upper() + part[1:] for part in file.stem.split("_"))
    file.parent.mkdir(parents=True, exist_ok=True)
    template = CPP_TEMPLATE if args.cpp else TEMPLATE
    values = {"{title}": title, "{symbols}": str(len(args.symbols)), "{name}": file.stem}
    for key, value in values.items():
        template = template.replace(key, value)
    file.write_text(
        template.replace("{{", "{").replace("}}", "}") if not args.cpp else template, encoding="utf-8"
    )
    console.print(f"Created {file}")
    from gammatrade.native import ENDING

    strategy_ref = file.with_suffix(ENDING).name if args.cpp else file.name
    settings = file.parent / FILE_NAME
    existed = settings.exists()
    if not existed:
        text = CONFIG_TEMPLATE.format(file=strategy_ref, symbols=json.dumps(args.symbols), source=args.source)
        settings.write_text(text, encoding="utf-8")
        console.print(f"Created {settings}")

    if args.cpp:
        backtest_cmd = (
            f"gammatrade backtest {strategy_ref} --open" if existed else "gammatrade backtest --open"
        )
        run = f"gammatrade build {file.name}\n  {backtest_cmd}"
        if file.parent != Path("."):
            run = f"cd {file.parent}\n  {run}"
    elif existed:
        run = f"gammatrade backtest {file}"
    else:
        run = "gammatrade backtest --open"
        if file.parent != Path("."):
            run = f"cd {file.parent}\n  {run}"
    console.print(f"\nTry it:\n  [bold]{run}[/bold]")


def _backtest(args: argparse.Namespace) -> None:
    config = _config(args)
    strategy = load_strategy(config.strategy, **config.params)
    bars = _load(args, config)
    events = _load_events(config, strategy, bars)
    result = backtest(
        strategy,
        bars,
        costs=config.cost_config(),
        risk=config.risk_config(),
        events=events,
        instruments=config.instrument_specs(),
    )
    if args.json:
        print(json.dumps(result.metrics.to_dict(), indent=2))
    else:
        _print_result(result, bars)
        if not events and (sources := strategy.data_sources()):
            names = ", ".join(source.name for source in sources)
            console.print(
                f"[yellow]Note: strategy declares live O-Adapter(s) ({names}) without historical replay events. "
                "Supply --external csv_events:path=... or implement fetch_events().[/yellow]"
            )
    if args.trades:
        result.save_trades(args.trades)
        if not args.json:
            console.print(f"Trades: {args.trades}")
    if args.report or args.open:
        path = result.save_report(args.report or f"{result.strategy}.html")
        if not args.json:
            console.print(f"Report: {path}")
        if args.open:
            webbrowser.open(path.resolve().as_uri())


def _parity(args: argparse.Namespace) -> None:
    from gammatrade.parity import check_parity

    config = _config(args)
    bars = _load(args, config)
    ref_instance = load_strategy(args.reference, **config.params)
    events = _load_events(config, ref_instance, bars)
    with console.status("Running Python vs. C++ parity verification"):
        result = check_parity(
            args.reference,
            args.candidate,
            bars,
            params=config.params,
            costs=config.cost_config(),
            risk=config.risk_config(),
            events=events,
            instruments=config.instrument_specs(),
            repeats=args.repeats,
            equity_tol=args.tol,
        )
    if args.json:
        print(json.dumps(result.to_dict(), indent=2))
    else:
        badge = "[bold green]PASS[/bold green]" if result.matched else "[bold red]FAIL[/bold red]"
        console.print(
            f"{badge} Parity: [bold]{_escape(result.reference_name)}[/bold] vs. "
            f"[bold]{_escape(result.candidate_name)}[/bold] ({result.bars_count:,} bars"
            + (f", {result.events_count:,} events" if result.events_count else "")
            + ")"
        )
        table = Table(box=None, padding=(0, 3, 0, 0))
        table.add_column("Metric")
        table.add_column("Reference", justify="right")
        table.add_column("Candidate", justify="right")
        table.add_column("Delta / Speedup", justify="right")
        table.add_row(
            "Closed trades",
            str(len(result.reference.trades)),
            str(len(result.candidate.trades)),
            "exact match" if not result.trade_diffs else f"{len(result.trade_diffs)} diff(s)",
        )
        table.add_row(
            "Final equity",
            f"{result.reference.metrics.final_equity:,.2f}",
            f"{result.candidate.metrics.final_equity:,.2f}",
            f"max rel {result.max_equity_rel_diff * 10_000:.4f} bps",
        )
        table.add_row(
            "Median runtime",
            f"{result.reference_ms:.2f} ms",
            f"{result.candidate_ms:.2f} ms",
            f"[bold]{result.speedup:.2f}x[/bold]",
        )
        table.add_row(
            "Latency per bar",
            f"{result.reference_us_per_bar:.2f} us",
            f"{result.candidate_us_per_bar:.2f} us",
            f"200-run verify: {result.reference_ms * 0.2:.2f}s -> {result.candidate_ms * 0.2:.2f}s",
        )
        console.print(table)
        for diff in result.trade_diffs[:10]:
            console.print(
                f"  [red]Trade #{diff.index} {diff.field}:[/red] ref={diff.reference!r} vs. cand={diff.candidate!r}"
            )
    if not result.matched:
        sys.exit(1)


def _bench(args: argparse.Namespace) -> None:
    if args.orders > 0:
        from gammatrade.core.engine import benchmark

        count = int(args.orders)
        ns_per_order = benchmark(count)
        order_stats = {
            "orders": count,
            "ns_per_order": round(ns_per_order, 1),
            "orders_per_sec": round(1e9 / ns_per_order) if ns_per_order > 0 else 0,
        }
        if args.json:
            print(json.dumps(order_stats, indent=2))
            return
        table = Table(title=f"C++17 Core Order Throughput ({count:,} orders)", box=None)
        table.add_column("Metric")
        table.add_column("Value", justify="right")
        table.add_row("Latency per order", f"{order_stats['ns_per_order']:,.1f} ns")
        table.add_row("Throughput", f"{order_stats['orders_per_sec']:,} orders/sec")
        console.print(table)
        return

    if args.ipc:
        from gammatrade.core.engine import benchmark_ipc

        if args.messages <= 0:
            raise ValueError("--messages must be positive")
        stats = benchmark_ipc(args.messages)
        if args.json:
            print(json.dumps(stats, indent=2))
            return
        table = Table(title=f"C++17 Transport Latency ({args.messages:,} messages, nanoseconds)")
        table.add_column("Transport")
        for col in ("p50 (ns)", "p95 (ns)", "p99 (ns)", "p99.9 (ns)", "mean (ns)"):
            table.add_column(col, justify="right")
        for label, key in (
            ("In-process direct", "in_process"),
            ("Lock-free SPSC (2 threads)", "lock_free_spsc"),
        ):
            s = stats[key]
            table.add_row(
                label,
                f"{s['p50_ns']:,.1f}",
                f"{s['p95_ns']:,.1f}",
                f"{s['p99_ns']:,.1f}",
                f"{s['p999_ns']:,.1f}",
                f"{s['mean_ns']:,.1f}",
            )
        console.print(table)
        return

    from gammatrade.parity import bench_strategy

    config = _config(args)
    bars = _load(args, config)
    strategy = load_strategy(config.strategy, **config.params)
    events = _load_events(config, strategy, bars)
    with console.status(f"Benchmarking {_escape(config.strategy)} ({args.runs} runs)"):
        result = bench_strategy(
            config.strategy,
            bars,
            params=config.params,
            costs=config.cost_config(),
            risk=config.risk_config(),
            events=events,
            instruments=config.instrument_specs(),
            runs=args.runs,
        )
    if args.json:
        print(json.dumps(result.to_dict(), indent=2))
        return
    runtime = "native C++" if result.is_native else "Python + C++ engine"
    console.print(f"[bold]{_escape(result.strategy)}[/bold] ({runtime}) on {result.bars_count:,} bars")
    table = Table(show_header=False, box=None, padding=(0, 3, 0, 0))
    table.add_row(
        "Median run", f"{result.median_ms:.2f} ms (min {result.min_ms:.2f} ms, p95 {result.p95_ms:.2f} ms)"
    )
    table.add_row("Throughput", f"{result.bars_per_second:,.0f} bars/s ({result.us_per_bar:.2f} us/bar)")
    table.add_row("Projected 200-run AlphaVerify", f"{result.projected_verify_200_s:.2f} s (single-core)")
    console.print(table)


def _portfolio(args: argparse.Namespace) -> None:
    from gammatrade.verify.portfolio import PortfolioLab

    config = _config(args)
    names = args.strategies or sorted(available_strategies())
    bars = _load(args, config)
    events = _load_events(config, None, bars)
    with console.status(f"Optimizing {args.allocator} portfolio across {len(names)} strategies"):
        lab = PortfolioLab(
            names,
            bars,
            costs=config.cost_config(),
            risk=config.risk_config(),
            events=events,
            instruments=config.instrument_specs(),
        )
        report = lab.evaluate(allocator=args.allocator, stress_corr=args.stress_corr)
    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
        return
    console.print(
        f"[bold]Portfolio Allocation ({report.allocator})[/bold] across {', '.join(report.strategies)}"
    )
    w_table = Table(title="Optimal Weights", box=None)
    w_table.add_column("Strategy")
    w_table.add_column("Weight", justify="right")
    for name, weight in report.weights.items():
        w_table.add_row(name, f"{100 * weight:.2f}%")
    console.print(w_table)

    m_table = Table(show_header=False, box=None, padding=(0, 3, 0, 0))
    m_table.add_row("Annualized return", f"{100 * report.annual_return:+.2f}%")
    m_table.add_row("Annualized volatility", f"{100 * report.annual_volatility:.2f}%")
    m_table.add_row("Portfolio Sharpe", f"{report.sharpe:.2f}")
    m_table.add_row("Max drawdown", f"{100 * report.max_drawdown:.2f}%")
    m_table.add_row("Avg pairwise correlation", f"{report.avg_pairwise_correlation:+.3f}")
    m_table.add_row("Diversification ratio", f"{report.diversification_ratio:.2f}x")
    m_table.add_row(
        f"Stressed vol / Sharpe (rho>={report.stress_corr:.2f})",
        f"{100 * report.stressed_volatility:.2f}% / {report.stressed_sharpe:.2f}",
    )
    m_table.add_row(
        "MC Risk of Ruin / 95% VaR / CVaR",
        f"{100 * report.risk_of_ruin:.1f}% / {100 * report.var_95:.1f}% / {100 * report.cvar_95:.1f}%",
    )
    console.print(m_table)
    if args.report:
        out_path = report.save(args.report)
        console.print(f"Report: {out_path}")


def _print_result(result: BacktestResult, bars: Sequence[Bar]) -> None:
    m = result.metrics
    first, last = (to_datetime(t).strftime("%Y-%m-%d") for t in (bars[0].timestamp_ms, bars[-1].timestamp_ms))
    console.print(f"[bold]{result.strategy}[/bold] on {', '.join(result.symbols)}, {first} to {last}")
    table = Table(show_header=False, box=None, padding=(0, 3, 0, 0))
    left = [
        ("Return", _percent(m.return_pct, color=True)),
        ("Buy and hold", _percent(m.buy_and_hold_pct)),
        ("Annual return", _percent(m.annual_return_pct)),
        ("Max drawdown", _percent(m.max_drawdown_pct, sign=False)),
        ("Sharpe ratio", _number(m.sharpe)),
        ("Sortino ratio", _number(m.sortino)),
        ("Final value", _number(m.final_equity)),
    ]
    right = [
        ("Trades", str(m.trades)),
        ("Win rate", _percent(m.win_rate_pct, sign=False)),
        ("Profit factor", _number(m.profit_factor)),
        ("Average trade", _percent(m.average_trade_pct)),
        ("Average time in a trade", _duration(m.average_trade_hours)),
        ("Time in the market", _percent(m.exposure_pct, sign=False)),
        ("Commission", _number(m.commission)),
    ]
    for (a, b), (c, d) in zip(left, right, strict=True):
        table.add_row(a, b, c, d)
    console.print(table)
    if result.halt_reason:
        console.print(f"[yellow]Trading stopped at a risk limit: {result.halt_reason}[/yellow]")
    elif result.rejections:
        # The first one of each kind. The amounts differ, so all of them would fill the screen.
        reasons = {r.reject_reason: r.message for r in reversed(result.rejections)}
        console.print(f"[yellow]{len(result.rejections)} orders were refused, such as:[/yellow]")
        for reason in reasons.values():
            console.print(f"[yellow]  {_escape(reason)}[/yellow]")
    if not m.trades:
        console.print("[yellow]No trades. Try a longer period or other parameters.[/yellow]")
    for p in result.positions:
        console.print(f"Still open at the end: {p.quantity:.6g} {p.symbol}, {p.unrealized_pnl:+,.2f}")


def _compare(args: argparse.Namespace) -> None:
    config = _config(args)
    names = args.strategies or sorted(available_strategies())
    strategies = [load_strategy(name, **(config.params if name == config.strategy else {})) for name in names]
    bars = _load(args, config)
    events = _load_events(config, None, bars)
    do_verify = args.verify
    table = Table(
        title=f"{', '.join(sorted({b.symbol for b in bars}))}, {_timeframe(bars)} bars",
        box=box.SIMPLE_HEAD,
        show_edge=False,
        pad_edge=False,
        padding=(0, 0) if do_verify else (0, 1),
    )
    table.add_column("Strategy", no_wrap=True)
    for column in ("Return", "Max DD", "Sharpe", "Trades", "Win%", "PF"):
        table.add_column(column, justify="right", no_wrap=True)
    if do_verify:
        table.add_column("p", justify="right", no_wrap=True)
        table.add_column("FDR q", justify="right", no_wrap=True)

    instruments = config.instrument_specs()
    results = [
        backtest(
            s,
            bars,
            costs=config.cost_config(),
            risk=config.risk_config(),
            events=events,
            keep_indicators=False,
            instruments=instruments,
        )
        for s in strategies
    ]
    p_map: dict[str, tuple[float, float]] = {}
    if do_verify:
        from gammatrade.verify import Lab, benjamini_hochberg
        from gammatrade.verify.checks import Permutation

        raw_p: list[float] = []
        for name in names:
            p_params = config.params if name == config.strategy else {}
            lab = Lab(
                name,
                bars,
                p_params,
                costs=config.cost_config(),
                risk=config.risk_config(),
                events=events,
                instruments=instruments,
                workers=1,
            )
            f = Permutation(runs=args.perm_runs).run(lab)
            raw_p.append(float(f.numbers.get("p_value", 1.0)))
        adj = benjamini_hochberg(raw_p)
        for name, p_val, (q_val, _) in zip(names, raw_p, adj, strict=True):
            p_map[name] = (p_val, q_val)

    paired = sorted(
        zip(names, results, strict=True), key=lambda item: item[1].metrics.return_pct, reverse=True
    )
    for spec_name, result in paired:
        m = result.metrics
        row = [
            result.strategy,
            _percent(m.return_pct, color=True),
            _percent(m.max_drawdown_pct, sign=False),
            _number(m.sharpe),
            str(m.trades),
            _percent(m.win_rate_pct, sign=False),
            _number(m.profit_factor),
        ]
        if do_verify:
            p_val, q_val = p_map[spec_name]
            row.extend([f"{p_val:.3f}", f"{q_val:.3f}"])
        table.add_row(*row)
    table.add_section()
    table.add_row("buy and hold", _percent(results[0].metrics.buy_and_hold_pct, color=True))
    console.print(table)


def _timeframe(bars: Sequence[Bar]) -> str:
    times = sorted({b.timestamp_ms for b in bars})
    step = min((b - a for a, b in itertools.pairwise(times)), default=0)
    return next((name for name in TIMEFRAMES if timeframe_ms(name) == step), f"{step / 60_000:g}m")


def _grid(args: argparse.Namespace, config: RunConfig) -> dict[str, list[Any]]:
    fixed = {pair.partition("=")[0] for pair in args.param}
    grid = {name: read_values(values) for name, values in config.grid.items() if name not in fixed}
    if args.grid:
        grid = {}
        for item in args.grid:
            name, separator, values = item.partition("=")
            if not separator:
                raise ValueError(f"Write the values to try as name=1,2,3, not {item!r}")
            grid[name] = read_values(values)
    return grid


def _optimize(args: argparse.Namespace) -> None:
    config = _config(args)
    grid = _grid(args, config)
    if not grid:
        options = ", ".join(find_strategy(config.strategy).parameters())
        raise ValueError(f"Say what to try, such as --grid fast=5,10,20. The strategy has: {options}")
    # Fixed parameters take part as a grid of one value
    grid = {name: [value] for name, value in config.params.items() if name not in grid} | grid
    bars = _load(args, config)
    sample_params = {name: values[0] for name, values in grid.items()}
    try:
        strategy_obj: Any = load_strategy(config.strategy, **sample_params)
    except ValueError:
        strategy_obj = None
    events = _load_events(config, strategy_obj, bars)
    settings: dict[str, Any] = {
        "objective": args.objective,
        "max_trials": args.max_trials,
        "costs": config.cost_config(),
        "risk": config.risk_config(),
        "events": events,
        "instruments": config.instrument_specs(),
    }
    varied = [name for name, values in grid.items() if len(values) > 1] or list(grid)
    table = Table()
    for name in varied:
        table.add_column(name, justify="right")

    if args.walk_forward:
        with console.status("Searching"):
            walk = walk_forward(
                config.strategy, bars, grid, windows=args.walk_forward, train=args.train, **settings
            )
        trials = walk.windows
        table.add_column("Tested from")
        table.add_column("to")
        table.title = "Best parameters of each period, and their result on the next one"
    else:
        with console.status("Searching"):
            trials = optimize(config.strategy, bars, grid, train=args.train, **settings)
        table.title = f"Ranked by {args.objective} on the first {args.train:.0%} of the data"
    columns = ["Return", args.objective, "Return on new data"]
    # A test period of less than 30 days has no Sharpe ratio, for example
    scored = any(t.test and getattr(t.test, args.objective) is not None for t in trials)
    if scored and args.objective != "return_pct":
        columns.append(f"{args.objective} on new data")
    for column in columns:
        table.add_column(column, justify="right")
    for trial in trials:
        table.add_row(
            *(
                f"{trial.params[name]:g}" if is_number(trial.params[name]) else str(trial.params[name])
                for name in varied
            ),
            *(
                to_datetime(t).strftime("%Y-%m-%d")
                for t in ((trial.test_start_ms, trial.test_end_ms) if args.walk_forward else ())
            ),
            _percent(trial.train.return_pct),
            _number(getattr(trial.train, args.objective)),
            _percent(trial.test.return_pct, color=True) if trial.test else "n/a",
            *(
                [_number(getattr(trial.test, args.objective)) if trial.test else "n/a"]
                if len(columns) > 3
                else []
            ),
        )
    console.print(table)
    if args.walk_forward:
        m = walk.metrics
        console.print(
            f"All test periods together: {_percent(m.return_pct, color=True)}, "
            f"buy and hold {_percent(m.buy_and_hold_pct)}, max drawdown "
            f"{_percent(m.max_drawdown_pct, sign=False)}, Sharpe ratio {_number(m.sharpe)}, {m.trades} trades"
        )
    else:
        console.print("Only the results on new data say something about the future.", style="dim")


def _verify(args: argparse.Namespace) -> None:
    from gammatrade.verify import Lab, Status, Step, TradeLogTarget, remember, to_dict, verify

    config = _config(args)
    if args.trades_csv:
        target = TradeLogTarget.from_csv(args.trades_csv, initial_cash=config.cost_config().cash)
        lab = Lab.from_target(target, tried=args.tried, objective=args.objective)
        label = target.name
    else:
        bars = _load(args, config)
        strategy_obj = load_strategy(config.strategy, **config.params)
        events = _load_events(config, strategy_obj, bars)
        lab = Lab(
            config.strategy,
            bars,
            config.params,
            _grid(args, config),
            config.cost_config(),
            config.risk_config(),
            events=events,
            instruments=config.instrument_specs(),
            tried=args.tried,
            objective=args.objective,
        )
        label = config.strategy
    chosen = args.check or config.checks
    suites = args.suite or ()
    colors = {Status.PASS: "green", Status.WARN: "yellow", Status.FAIL: "red", Status.SKIP: "dim"}
    quiet = args.json
    if not quiet:
        if len(lab.times) >= 2:
            first, last = (to_datetime(int(lab.times[i])).strftime("%Y-%m-%d") for i in (0, -1))
            span = f", {first} to {last}"
        else:
            span = ""
        console.print(
            f"[bold]{_escape(label)}[/bold] on {', '.join(lab.symbols)}{span} "
            f"[dim](objective: {lab.objective_name})[/dim]"
        )

    with contextlib.nullcontext() if quiet else console.status("Running AlphaVerify") as status:

        def on_step(name: str, step: Step | None) -> None:
            if quiet:
                return
            if step is None:
                status.update(f"Running {name.replace('_', ' ')}")  # type: ignore[union-attr]
                return
            found = step.finding
            tag = f"[{colors[found.status]}]{found.status.upper():4}[/]"
            console.print(f"\n{tag} [dim][{step.suite}][/dim] [bold]{_escape(step.question)}[/bold]")
            console.print(Padding(_escape(found.summary), (0, 0, 0, 5)))

        report = verify(lab, chosen, on_step, suites=suites)
    data_source = "csv" if args.csv else config.source
    if not chosen and not suites and lab.target is None:
        if data_source == "synthetic":
            if not quiet:
                console.print("Synthetic data run; not saved for live `require_verified` gate.", style="dim")
        else:
            remember(report, config.timeframe, source=data_source)
    if quiet:
        print(json.dumps(to_dict(report), indent=2, default=float))
    else:
        console.print(f"\n[bold {colors[report.status]}]{report.verdict}[/]")
    if args.report or args.open:
        path = report.save(args.report or f"{lab.strategy_name}-verified.html")
        if not quiet:
            console.print(f"Report: {path}")
        if args.open:
            webbrowser.open(path.resolve().as_uri())
    if report.status is Status.FAIL:
        sys.exit(1)


def _check_verified(config: RunConfig) -> None:
    """Refuse real money if the strategy has to be verified first, and isn't."""
    from gammatrade.verify import find_record
    from gammatrade.verify.record import cost_summary, risk_summary

    record = find_record(config.strategy, config.params, config.timeframe)
    if record is None:
        text = "Strategy fingerprint not found in AlphaVerify records (`gammatrade verify` has not been run)"
    elif record.get("source") == "synthetic":
        text, record = (
            "AlphaVerify record used synthetic data; re-run `gammatrade verify` on real market data",
            None,
        )
    else:
        day = to_datetime(record["created_ms"]).strftime("%Y-%m-%d")
        text = f"AlphaVerify ({day}): {record['verdict']}"
        if record["status"] != "fail" and (
            skipped_req := [
                s["name"] for s in record.get("steps", ()) if s.get("required") and s.get("status") == "skip"
            ]
        ):
            text, record = (
                f"AlphaVerify record skipped required check(s) ({', '.join(skipped_req)}); "
                "re-run `gammatrade verify` with all required inputs",
                None,
            )
        elif new := sorted(set(config.symbols) - set(record["symbols"])):
            text, record = f"AlphaVerify record missing symbol(s): {', '.join(new)}", None
        elif isinstance(rec_costs := record.get("costs"), dict):
            live_costs = cost_summary(config.cost_config())
            higher = [
                k
                for k in ("commission_bps", "slippage_bps", "borrow_rate", "latency_ms")
                if live_costs[k] > rec_costs.get(k, 0.0) + 1e-12
            ]
            rec_share = float(rec_costs.get("max_volume_share", 0.0))
            live_share = float(live_costs["max_volume_share"])
            tighter_vol = live_share > 0 and (rec_share == 0 or live_share < rec_share - 1e-12)
            model_changed = live_costs["model"] != rec_costs.get("model")
            if higher or tighter_vol or model_changed:
                text, record = (
                    "AlphaVerify record used lower cost settings than this live run; "
                    "re-run `gammatrade verify` with current costs",
                    None,
                )
        if record is not None and isinstance(rec_risk := record.get("risk"), dict):
            live_risk = risk_summary(config.risk_config())
            higher_lev = live_risk["max_leverage"] > float(rec_risk.get("max_leverage", 1.0)) + 1e-12
            enabled_short = live_risk["allow_short"] and not bool(rec_risk.get("allow_short", False))
            if higher_lev or enabled_short:
                text, record = (
                    "AlphaVerify record used stricter leverage or shorting limits than this live run; "
                    "re-run `gammatrade verify` with current risk settings",
                    None,
                )
    if config.require_verified and (record is None or record["status"] == "fail"):
        raise ValueError(f"{text.rstrip('.')}. Blocked by `require_verified = true`")
    console.print(_escape(text))


def _download(args: argparse.Namespace) -> None:
    config = _config(args)
    bars = _load(args, config)
    count = write_csv(bars, args.output)
    console.print(f"Wrote {count:,} bars to {args.output}")


def _paper(args: argparse.Namespace) -> None:
    config = _config(args)
    _run_session(args, config, venue_name=None)


def _live(args: argparse.Namespace) -> None:
    config = _config(args)
    venue_name = config.venue or config.source
    if "cash" not in config.costs:
        raise ValueError("Say how much of the account the strategy may use, such as --cash 1000")
    if args.real_money:
        _check_verified(config)
    if args.real_money and not args.yes:
        console.print(
            f"[bold red]This trades with real money[/bold red] on {venue_name}: {config.strategy} on "
            f"{', '.join(config.symbols)} with up to {config.costs['cash']:,.2f}."
        )
        try:
            answer = input("Type yes to continue: ").strip().lower() if sys.stdin.isatty() else ""
        except (EOFError, KeyboardInterrupt):
            answer = ""
        if answer != "yes":
            raise ValueError("Not confirmed. Use --yes to skip the question")
    _run_session(args, config, venue_name)


def _run_session(args: argparse.Namespace, config: RunConfig, venue_name: str | None) -> None:
    from gammatrade.live import LiveSession, LogObserver, Notifier, Observer, SessionStore
    from gammatrade.live.check import Setup
    from gammatrade.live.observers import create_observer
    from gammatrade.venues import create_venue

    strategy = load_strategy(config.strategy, **config.params)
    # One object for both, if they are the same place
    sandbox = not getattr(args, "real_money", False)
    venue = create_venue(venue_name, sandbox, config.router) if venue_name else None
    if venue is not None and not venue.trades:
        raise ValueError(f"{venue_name} only has prices. Use --venue to say where to trade")
    prices = venue if venue is not None and config.source == venue_name else create_venue(config.source)

    risk: dict[str, Any] = {"max_orders_per_second": 10 * len(config.symbols)}  # stops a runaway strategy
    if venue is not None:
        risk["max_daily_loss"] = 0.05
    mode = "paper" if venue is None else venue_name if sandbox else f"{venue_name}-real"
    label = getattr(strategy, "name", type(strategy).__name__)
    name = args.name or f"{label}-{mode}-{config.timeframe}-{'-'.join(config.symbols)}"
    observers: list[Observer] = [LogObserver(), *(create_observer(Part.read(o)) for o in config.observers)]
    if config.webhook or os.getenv("GAMMATRADE_WEBHOOK"):
        observers.append(Notifier(config.webhook or os.environ["GAMMATRADE_WEBHOOK"]))

    logging.basicConfig(
        level=logging.INFO,
        format="%(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=[RichHandler(console=console, show_path=False, markup=False, highlighter=None)],
    )
    for noisy in ("ib_async", "alpaca", "websockets", "ccxt", "yfinance"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    if args.verbose:
        logging.getLogger("gammatrade").setLevel(logging.DEBUG)

    costs, limits = config.cost_config(), config.risk_config(**risk)
    instruments = config.instrument_specs()
    setup = Setup(
        absolute(config.strategy),
        strategy.values(),
        config.symbols,
        config.source,
        config.timeframe,
        dataclasses.replace(costs, model=costs.model and costs.model.absolute()),
        dataclasses.replace(limits, rules=tuple(rule.absolute() for rule in limits.rules)),
        instruments=list(instruments.values()),
        external=[_from_anywhere(spec) for spec in config.external],
    )
    from gammatrade.adapters.external import create_external_adapter

    external = [create_external_adapter(spec) for spec in config.external]
    session = LiveSession(
        strategy,
        config.symbols,
        prices,
        venue,
        timeframe=config.timeframe,
        costs=costs,
        risk=limits,
        store=SessionStore(name),
        observers=observers,
        external=external,
        setup=setup.to_json(),
        stream_books=bool(getattr(args, "stream_books", False)),
        reconcile_policy=str(getattr(args, "reconcile_policy", "halt")),
        instruments=config.instrument_specs(),
    )
    console.print(
        f"Session [bold]{_escape(name)}[/bold]. Press Ctrl+C to stop. The same command continues it."
    )
    asyncio.run(_until_stopped(session, args.close_on_exit, args.duration))


def _from_anywhere(spec: Any) -> dict[str, Any]:
    """A part that `gammatrade check` can use in another folder."""
    part = Part.read(spec).absolute()
    files = {
        k: str(Path(v).resolve()) for k, v in part.params.items() if isinstance(v, str) and Path(v).is_file()
    }
    return {"use": part.use, "params": {**part.params, **files}}


async def _until_stopped(session: Any, close_positions: bool, duration: float | None) -> None:
    loop = asyncio.get_running_loop()

    def on_signal(number: int, frame: Any) -> None:
        loop.call_soon_threadsafe(session.stop)
        signal.signal(signal.SIGINT, signal.default_int_handler)  # a second Ctrl+C doesn't wait

    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)
    if duration:
        loop.call_later(duration, session.stop)
    await session.run(close_positions)


def _sessions(args: argparse.Namespace) -> None:
    from gammatrade.live.state import delete_session, list_sessions, session_fills

    if args.delete:
        if not args.name:
            raise ValueError("Say which session to delete")
        if not delete_session(args.name):
            raise ValueError(f"There is no session {args.name!r}")
        console.print(f"Deleted {args.name}")
        return
    if args.name:
        if not any(row["name"] == args.name for row in list_sessions()):
            raise ValueError(f"There is no session {args.name!r}")
        table = Table("Time (UTC)", "Symbol", "Side", box=None)
        for column in ("Quantity", "Price", "P&L", "Commission"):
            table.add_column(column, justify="right")
        table.add_column("")
        for fill in session_fills(args.name):
            when = to_datetime(fill["timestamp_ms"]).strftime("%Y-%m-%d %H:%M:%S")
            table.add_row(
                when,
                fill["symbol"],
                fill["side"].lower(),
                f"{fill['quantity']:.8g}",
                f"{fill['price']:,.6g}",
                f"{fill['realized_pnl']:+,.2f}" if fill["realized_pnl"] else "",
                f"{fill['commission']:,.2f}",
                fill["reason"],
            )
        console.print(table)
        return
    rows = list_sessions()
    if not rows:
        console.print("No sessions yet. Start one with [bold]gammatrade paper[/bold]")
        return
    table = Table("Session", "Status", box=None)
    for column in ("Equity", "P&L", "Fills"):
        table.add_column(column, justify="right")
    table.add_column("Holding")
    for row in rows:
        state = row["state"]
        equity = state.portfolio.equity if state else 0.0
        held = [f"{p.quantity:.6g} {p.symbol}" for p in state.positions if p.is_open] if state else []
        ago = (time.time() * 1000 - row["updated_ms"]) / 3_600_000
        status = "[green]running[/green]" if row["running"] else f"stopped {ago:.0f} h ago"
        pnl = f"{equity - state.portfolio.initial_cash:+,.2f}" if state else ""
        table.add_row(row["name"], status, f"{equity:,.2f}", pnl, str(row["fills"]), ", ".join(held))
    console.print(table)


def _check(args: argparse.Namespace) -> None:
    from gammatrade.live.check import check_session

    with console.status(f"Testing the time that {_escape(args.name)} ran"):
        found = check_session(args.name)
    first, last = (to_datetime(t).strftime("%Y-%m-%d %H:%M") for t in (found.start_ms, found.end_ms))
    console.print(f"[bold]{_escape(args.name)}[/bold], {first} to {last} UTC")
    initial = found.result.portfolio.initial_cash
    table = Table("", box=None)
    for column in ("Session", "Backtest"):
        table.add_column(column, justify="right")
    both = len(found.matched)
    table.add_row("Orders filled", str(both + len(found.only_session)), str(both + len(found.only_backtest)))
    table.add_row(
        "Return",
        *(
            _percent(100 * (e / initial - 1), color=True)
            for e in (found.session_equity, found.backtest_equity)
        ),
    )
    console.print(table)
    if found.agreement is not None:
        console.print(f"Made by both: {both}, which is {found.agreement:.0%} of all orders")
    if (worse := found.price_difference_bps) is not None:
        kind = "worse" if worse >= 0 else "better"
        console.print(f"Prices of the session: {abs(worse):.1f} hundredths of a percent {kind} on average")
    if found.missed_bars:
        console.print(
            f"[yellow]The session missed {len(found.missed_bars)} bars, for example while it was off[/yellow]"
        )
    for title, fills in (("session", found.only_session), ("backtest", found.only_backtest)):
        for fill in fills[:5]:
            when = to_datetime(fill.bar_ms).strftime("%Y-%m-%d %H:%M")
            console.print(
                f"Only in the {title}: {when} {fill.side.name.lower()} {fill.quantity:.6g} {fill.symbol} "
                f"at {fill.price:,.6g} {fill.reason}"
            )
        if len(fills) > 5:
            console.print(f"  and {len(fills) - 5} more only in the {title}")
    if args.trades:
        found.save_trades(args.trades)
        console.print(f"Trades: {args.trades}")


def _stop(args: argparse.Namespace) -> None:
    from gammatrade.live.state import list_sessions, request_stop

    request_stop(args.name, args.close_positions)
    with console.status(f"Stopping {_escape(args.name)}"):
        for _ in range(180):
            if not any(row["name"] == args.name and row["running"] for row in list_sessions()):
                console.print(f"Stopped {_escape(args.name)}")
                return
            time.sleep(0.5)
    raise ValueError(f"{args.name} is still closing its positions or doesn't answer")


def _strategies(args: argparse.Namespace) -> None:
    table = Table(box=None)
    table.add_column("Name", no_wrap=True)
    table.add_column("Description")
    table.add_column("Parameters", overflow="fold")
    for name, kind in sorted(available_strategies().items()):
        params = ", ".join(f"{k}={v}" for k, v in kind.parameters().items())
        table.add_row(name, (kind.__doc__ or "").strip().splitlines()[0], params)
    console.print(table)


def _build(args: argparse.Namespace) -> None:
    from gammatrade import native

    with console.status(f"Compiling {_escape(args.file)}"):
        path = native.build(args.file, args.output)
    with contextlib.suppress(ValueError):
        path = path.relative_to(Path.cwd())
    console.print(f"Created {path}")
    _print_library(str(path))


def _print_library(path: str) -> None:
    from gammatrade import native

    table = Table(box=None)
    table.add_column("Kind", no_wrap=True)
    table.add_column("Use it as", no_wrap=True)
    table.add_column("Parameters", overflow="fold")
    for kind, name, params in native.describe(path):
        table.add_row(kind, f"{path}:{name}", ", ".join(f"{k}={v:g}" for k, v in params.items()))
    console.print(table)


def _parts(args: argparse.Namespace) -> None:
    from gammatrade.adapters.external import available_external_adapters
    from gammatrade.core.parts import EXECUTION_MODELS, RISK_RULES
    from gammatrade.venues.routing import ROUTERS
    from gammatrade.verify.checks import CHECKS

    if args.library:
        _print_library(args.library)
        return
    table = Table(box=None)
    table.add_column("Kind", no_wrap=True)
    table.add_column("Name", no_wrap=True)
    table.add_column("Description")
    table.add_column("Parameters", overflow="fold")
    kinds: dict[str, Any] = {
        "strategy": available_strategies(),
        "external adapter": available_external_adapters(),
        "risk rule": available("risk rule", RISK_RULES),
        "execution model": available("execution model", EXECUTION_MODELS),
        "router": available("router", ROUTERS),
        "verify check": available("check", CHECKS),
    }
    for kind, found in kinds.items():
        for name, cls in sorted(found.items()):
            params = ", ".join(f"{k}={v}" for k, v in cls.parameters().items())
            table.add_row(kind, name, (cls.__doc__ or " ").strip().splitlines()[0], params)
    console.print(table)


def _venues(args: argparse.Namespace) -> None:
    from gammatrade.venues import venue_names

    names = venue_names()
    table = Table(box=None)
    table.add_column("Name", no_wrap=True)
    table.add_column("Markets")
    table.add_column("Trading")
    table.add_column("Keys", overflow="fold")
    table.add_row("alpaca", "US stocks, crypto", "yes, paper account", "ALPACA_API_KEY, ALPACA_API_SECRET")
    table.add_row("ib", "stocks, currencies, crypto", "yes, paper account", "a running TWS or IB Gateway")
    table.add_row("oanda", "currencies, metals", "yes, practice account", "OANDA_API_TOKEN, OANDA_ACCOUNT_ID")
    table.add_row(
        "fix44",
        "FIX 4.4 execution (pair with --source)",
        "yes (TCP / TLS)",
        "FIX_HOST, FIX_PORT, FIX_SENDER_ID, FIX_TARGET_ID",
    )
    table.add_row("yahoo", "stocks, indices, currencies, crypto", "no, past prices only", "none")
    for name in names["plugins"]:
        table.add_row(name, "from an installed package", "", "")
    popular = ["binance", "binanceus", "bitget", "bybit", "coinbase", "cryptocom", "gate",
               "hyperliquid", "kraken", "kucoin", "mexc", "okx"]  # fmt: skip
    for name in names["ccxt"] if args.all else [n for n in popular if n in names["ccxt"]]:
        key = "WALLET_ADDRESS" if name == "hyperliquid" else "API_KEY"
        table.add_row(name, "crypto", "yes", f"{name.upper()}_{key}, ... to trade")
    console.print(table)
    if not args.all:
        console.print(
            f"And {len(names['ccxt']) - len(popular)} more crypto exchanges: gammatrade venues --all"
        )


def _info(args: argparse.Namespace) -> None:
    from gammatrade.core import _native
    from gammatrade.core.engine import benchmark
    from gammatrade.data.cache import data_folder

    table = Table(show_header=False, box=None)
    table.add_row("GammaTrade", gammatrade.__version__)
    table.add_row("Python", sys.version.split()[0])
    table.add_row("C++ engine", str(getattr(_native.lib, "_name", "loaded")))
    table.add_row("Speed", f"{benchmark():.0f} ns per order, with risk checks and accounting")
    table.add_row("Data folder", str(data_folder()))
    defaults = [f"{f.name}={f.default}" for f in dataclasses.fields(RiskConfig) if f.default]
    table.add_row("Default risk limits", ", ".join(defaults))
    console.print(table, soft_wrap=True)


def _percent(value: float | None, sign: bool = True, color: bool = False) -> str:
    if value is None:
        return "n/a"
    text = f"{value:+,.2f}%" if sign else f"{value:,.2f}%"
    return f"[{'green' if value > 0 else 'red'}]{text}[/]" if color and value else text


def _number(value: float | None) -> str:
    return "n/a" if value is None else f"{value:,.2f}"


def _duration(hours: float | None) -> str:
    if hours is None:
        return "n/a"
    return f"{hours:.1f} hours" if hours < 72 else f"{hours / 24:.1f} days"


def _escape(text: str) -> str:
    return text.replace("[", "\\[")


if __name__ == "__main__":
    main()
