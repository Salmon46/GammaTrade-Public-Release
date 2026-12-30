import json

import pytest

from gammatrade import cli
from gammatrade.config import load_env, read_config, read_values


@pytest.fixture(autouse=True)
def folder(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli.console, "_width", 200)
    return tmp_path


def run(*args: str) -> None:
    cli.main(args)


def test_from_a_new_strategy_to_a_report(folder, capsys):
    run("new", "my_idea", "--symbols", "AAA,BBB", "--source", "synthetic")
    run("backtest", "--report", "r.html")
    assert "MyIdea" in capsys.readouterr().out
    assert (folder / "r.html").stat().st_size > 100_000
    run("optimize", "--max-trials", "2")
    assert "Return on new data" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        run("new", "my_idea")


def test_json_output(capsys):
    run("backtest", "--source", "synthetic", "-s", "AAA", "--json")
    assert json.loads(capsys.readouterr().out)["trades"] > 0


def test_options_override_the_file(folder, capsys):
    (folder / "gammatrade.toml").write_text(
        'strategy = "sma_crossover"\nsource = "synthetic"\nsymbols = ["AAA"]\n[params]\nfast = 5\n[costs]\ncash = 500\n'
    )
    config = cli._config(cli._parser().parse_args(["backtest", "-p", "slow=40", "--cash", "900"]))
    assert config.params == {"fast": 5, "slow": "40"}
    assert config.cost_config().cash == 900
    # Parameters in the file belong to the strategy in the file
    config = cli._config(cli._parser().parse_args(["backtest", "bollinger_reversion"]))
    assert config.params == {}


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("nope = 1", "unknown setting nope"),
        ("[risk]\nmax_dradown = 0.1", "unknown setting max_dradown"),
        ("[risk]\nmax_drawdown = 20", "write 0.2 for 20%"),
        ('timeframe = "7m"', "7m"),
        ("strategy = ", "gammatrade.toml"),
    ],
)
def test_mistakes_in_the_file_are_explained(folder, text, message):
    (folder / "gammatrade.toml").write_text(text)
    with pytest.raises(ValueError, match=message):
        read_config()


@pytest.mark.parametrize(
    "args",
    [
        ("backtest", "missing"),
        ("backtest", "-p", "fast"),
        ("backtest", "--csv", "missing.csv"),
        ("live", "--source", "yahoo", "--cash", "100"),
        ("live", "--source", "coinbase"),
        ("paper", "--source", "nowhere"),
        ("sessions", "missing"),
    ],
)
def test_errors_are_one_line(args, capsys):
    with pytest.raises(SystemExit):
        run(*args)
    output = capsys.readouterr().out
    assert output.startswith("Error:")
    assert "Traceback" not in output


def test_real_money_needs_a_confirmation(capsys, monkeypatch):
    with pytest.raises(SystemExit):
        run("live", "--source", "coinbase", "--cash", "100", "--real-money")
    assert "Not confirmed" in capsys.readouterr().out

    # Windows NUL redirection can report isatty() == True and raise EOFError on input()
    import sys

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _prompt="": (_ for _ in ()).throw(EOFError()))
    with pytest.raises(SystemExit):
        run("live", "--source", "coinbase", "--cash", "100", "--real-money")
    out = capsys.readouterr().out
    assert "Not confirmed" in out
    assert "Traceback" not in out


@pytest.mark.parametrize("command", ["strategies", "venues", "info", "sessions"])
def test_lists(command, capsys):
    run(command)
    assert capsys.readouterr().out


def test_env_file(folder, monkeypatch):
    monkeypatch.setenv("GT_SET", "outside")
    for name in ("GT_A", "GT_B", "GT_C"):
        monkeypatch.delenv(name, raising=False)
    (folder / ".env").write_text("# note\nGT_A=1 # why\nexport GT_B='x # y'\nGT_SET=inside\nGT_C=\n")
    load_env()
    import os

    assert [os.environ[k] for k in ("GT_A", "GT_B", "GT_SET", "GT_C")] == ["1", "x # y", "outside", ""]
    for name in ("GT_A", "GT_B", "GT_C"):
        monkeypatch.delenv(name)


def test_ranges():
    assert read_values("5:20:5") == [5, 10, 15, 20]
    assert read_values("0.1:0.3:0.1") == [0.1, 0.2, 0.3]
    assert read_values("1,4:6:1,yes") == [1, 4, 5, 6, "yes"]
    with pytest.raises(ValueError):
        read_values("20:5:5")


def test_a_parameter_from_the_command_line_beats_the_grid(folder, capsys):
    (folder / "gammatrade.toml").write_text(
        'source = "synthetic"\nsymbols = ["AAA"]\n[grid]\nfast = [5, 10]\nslow = [30, 40]\n'
    )
    run("optimize", "-p", "fast=7")
    out = capsys.readouterr().out
    assert "slow" in out and "fast" not in out
    run("optimize", "--walk-forward", "2")
    out = capsys.readouterr().out
    assert "Tested from" in out and "All test periods together" in out


def test_csv_without_a_symbol_column(folder, capsys):
    rows = [f"2026-01-{d:02},{100 + d}" for d in range(1, 31)]
    (folder / "AAPL.csv").write_text("date,close\n" + "\n".join(rows))
    run("backtest", "--csv", "AAPL.csv", "--start", "2026-01-10", "--trades", "t.csv")
    out = capsys.readouterr().out
    assert "on AAPL, 2026-01-11 to 2026-01-30" in out
    assert (folder / "t.csv").exists()


def test_compare_uses_the_parameters_of_the_file(folder, capsys, monkeypatch):
    (folder / "gammatrade.toml").write_text(
        'strategy = "sma_crossover"\nsource = "synthetic"\nsymbols = ["AAA"]\n[params]\nfast = 5\n'
    )
    loaded = {}
    original = cli.load_strategy
    monkeypatch.setattr(
        cli, "load_strategy", lambda s, **p: (loaded.setdefault(s, p) and None) or original(s, **p)
    )
    run("compare")
    assert loaded["sma_crossover"] == {"fast": 5}
    assert loaded["donchian_breakout"] == {}
    assert "1h bars" in capsys.readouterr().out


def test_dates_venue_and_risk_settings(folder):
    (folder / "gammatrade.toml").write_text('venue = "kraken"\nstart = 2026-01-31\n')
    parse = cli._parser().parse_args
    config = cli._config(parse(["live", "--allow-short", "--max-leverage", "2"]))
    assert (config.venue, config.source, config.start) == ("kraken", "kraken", "2026-01-31")
    assert config.risk_config().allow_short
    assert config.risk_config().max_leverage == 2


def test_wrong_kinds_of_settings(folder):
    (folder / "gammatrade.toml").write_text('[costs]\ncash = "1000"\n')
    with pytest.raises(ValueError, match="cash must be a number, not '1000'"):
        read_config()


def test_optimize_loads_external_events_and_errors_on_missing_csv(folder, capsys):
    (folder / "ext_strat.py").write_text(
        "from gammatrade import Strategy\n"
        "class ExtStrat(Strategy):\n"
        "    alloc = 0.5\n"
        "    def on_start(self):\n"
        "        self.signal = 0.0\n"
        "    def on_data(self, event):\n"
        "        self.signal = float(event.values.get('signal', 0.0))\n"
        "    def on_bar(self, bar):\n"
        "        if self.signal > 0 and not self.position(bar.symbol).is_open:\n"
        "            self.buy(bar.symbol, self.size(bar.symbol, self.alloc))\n"
        "        elif self.signal <= 0 and self.position(bar.symbol).is_open:\n"
        "            self.close(bar.symbol)\n",
        encoding="utf-8",
    )
    price_rows = [f"2026-01-{d:02},{100.0 + d * 2.0}" for d in range(1, 31)]
    (folder / "AAA.csv").write_text("date,close\n" + "\n".join(price_rows), encoding="utf-8")
    event_rows = [f"2026-01-{d:02},macro,signal,{1.0 if d % 4 in (1, 2) else 0.0}" for d in range(1, 31)]
    (folder / "events.csv").write_text(
        "timestamp,source,key,signal\n" + "\n".join(event_rows), encoding="utf-8"
    )

    run(
        "optimize",
        "ext_strat.py",
        "--csv",
        "AAA.csv",
        "--external",
        "csv_events:path=events.csv",
        "--grid",
        "alloc=0.4,0.8",
        "--train",
        "0.5",
        "--objective",
        "return_pct",
    )
    out = capsys.readouterr().out
    assert "+" in out and "Return on new data" in out

    with pytest.raises(SystemExit):
        run(
            "optimize",
            "ext_strat.py",
            "--csv",
            "AAA.csv",
            "--external",
            "csv_events:path=missing_events.csv",
            "--grid",
            "alloc=0.4,0.8",
        )
    err = capsys.readouterr().out
    assert err.startswith("Error:")


def test_new_cpp_in_existing_config_folder_runs_new_strategy(folder, capsys):
    from gammatrade.native import ENDING

    (folder / "gammatrade.toml").write_text('strategy = "old.py"\n', encoding="utf-8")
    run("new", "fresh", "--cpp")
    out = capsys.readouterr().out
    assert "gammatrade build fresh.cpp" in out
    assert f"gammatrade backtest fresh{ENDING} --open" in out


def test_compare_verify_fits_80_columns(folder, monkeypatch):
    from rich.console import Console

    from gammatrade import cli

    buf = Console(width=80, record=True, force_terminal=False)
    monkeypatch.setattr(cli, "console", buf)
    run(
        "compare",
        "sma_crossover",
        "bollinger_reversion",
        "donchian_breakout",
        "--source",
        "synthetic",
        "--symbols",
        "AAA",
        "--verify",
        "--perm-runs",
        "5",
    )
    rendered = buf.export_text()
    assert "…" not in rendered
    assert "FDR q" in rendered
    assert "bollinger_reversion" in rendered


def test_tables_do_not_truncate_plugin_names_at_80_columns(monkeypatch):
    from rich.console import Console

    from gammatrade import native

    monkeypatch.setattr(
        native,
        "describe",
        lambda path: [
            ("strategy", "trend", {"fast": 12.0, "slow": 48.0, "allocation": 0.5}),
            ("risk rule", "daily_entries", {"max_per_day": 3.0}),
            ("execution model", "tiered_fee", {"fee_bps": 4.0, "min_fee": 1.0}),
        ],
    )
    buf = Console(width=80, record=True, force_terminal=False)
    monkeypatch.setattr(cli, "console", buf)
    cli._print_library("examples/cpp/trend.so")
    rendered = buf.export_text()
    assert "…" not in rendered
    assert "examples/cpp/trend.so:daily_entries" in rendered
    assert "examples/cpp/trend.so:tiered_fee" in rendered

    for cmd in ("strategies", "parts", "venues"):
        buf = Console(width=80, record=True, force_terminal=False)
        monkeypatch.setattr(cli, "console", buf)
        run(cmd)
        assert "…" not in buf.export_text()


def test_services_cli_reports_missing_extra_without_traceback(monkeypatch, capsys):
    from gammatrade.services import __main__ as services_main

    monkeypatch.setattr(services_main, "_has_module", lambda name: False)
    with pytest.raises(SystemExit) as exc:
        services_main.main(["market-data"])
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "gammatrade[services]" in err
    assert "Traceback" not in err


def test_services_cli_does_not_mask_unrelated_missing_imports(monkeypatch):
    import sys
    import types

    from gammatrade.services import __main__ as services_main

    monkeypatch.setattr(services_main, "_has_module", lambda name: True)
    fake_prom = types.SimpleNamespace(start_http_server=lambda port: None)
    monkeypatch.setitem(sys.modules, "prometheus_client", fake_prom)

    async def fail_strategy(stopping):
        raise ModuleNotFoundError("No module named 'some_user_package'", name="some_user_package")

    monkeypatch.setattr(services_main, "_strategy", fail_strategy)
    with pytest.raises(ModuleNotFoundError, match="some_user_package"):
        services_main.main(["strategy"])
