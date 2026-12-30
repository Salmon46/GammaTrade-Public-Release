# Installation

GammaTrade is a Python package with a compiled C++ core. The core is a shared library (`gammatrade_core`) that Python loads through `ctypes`, so one wheel per platform works for every supported Python version.

## Requirements

- Python 3.11, 3.12, 3.13, or 3.14
- Windows (x64), macOS 11 or newer (Apple silicon or Intel), or a glibc-based Linux on x86-64 or ARM64 (the wheels are tagged `manylinux_2_28`; there are no wheels for musl-based distributions such as Alpine, which need a source install)
- For C++ plugins only: CMake 3.16 or newer and a C++17 compiler (MSVC, Clang, or GCC)

## Install from PyPI

```bash
python -m venv .venv
source .venv/bin/activate          # .venv\Scripts\activate on Windows
pip install gammatrade
```

This installs the wheel for your platform, with the C++ core already compiled, and the three required dependencies: `ccxt`, `numpy`, and `rich`. Where no wheel fits, pip builds the core from the source distribution instead, which needs CMake 3.16 or newer and a C++17 compiler.

## Optional extras

The base package can backtest, verify, and paper trade on any CCXT exchange. Other venues and features need extra packages, which are installed as extras:

| Extra | Installs | Needed for |
| --- | --- | --- |
| `alpaca` | `alpaca-py` | The `alpaca` venue |
| `ib` | `ib_async` | The `ib` venue (Interactive Brokers) |
| `oanda` | `aiohttp` | The `oanda` venue |
| `yahoo` | `yfinance` | The `yahoo` data source |
| `pandas` | `pandas` | `BacktestResult.to_dataframe()` |
| `services` | `asyncpg`, `prometheus-client`, `protobuf`, `redis` | Running the Docker services outside Docker |
| `all` | All of the above | |

```bash
pip install "gammatrade[alpaca,yahoo]"
```

## Check the installation

```bash
gammatrade info
```

`info` prints the version, the Python version, the path of the loaded C++ library, a quick engine timing, the data folder, and the default risk limits:

```text
 GammaTrade           1.0.0
 Python               3.13.14
 C++ engine           .../site-packages/gammatrade/core/gammatrade_core.dll
 Speed                227 ns per order, with risk checks and accounting
 Data folder          C:\Users\you\.gammatrade
 Default risk limits  max_leverage=1.0
```

If the C++ library is missing, importing `gammatrade` raises an `ImportError` that names the file it looked for. Reinstalling the wheel fixes it. The environment variable `GAMMATRADE_CORE_LIB` can point at a library built elsewhere.

## Install from source

A source install compiles the C++ core, so it needs CMake and a C++17 compiler. The `--group` option needs pip 25.1 or newer.

```bash
git clone https://github.com/Salmon46/GammaTrade-Public-Release.git
cd GammaTrade-Public-Release
python -m venv .venv
source .venv/bin/activate          # .venv\Scripts\activate on Windows
pip install -e . --group dev
```

The `dev` group adds every extra plus the test and lint tools. After changing anything in `cpp/`, run the last command again to rebuild the core. [Contributing](contributing.md) lists the checks to run before a pull request.

## Where GammaTrade keeps data

Downloaded bars, saved sessions, and AlphaVerify records live in one folder, `~/.gammatrade` by default:

| File | Contents |
| --- | --- |
| `bars.db` | Cached historical bars, so each bar is downloaded only once |
| `sessions.db` | Paper and live session state, fills, equity, and the order-intent log |
| `verified/*.json` | AlphaVerify records, keyed by strategy fingerprint |

Set `GAMMATRADE_HOME` to use another folder, for example one per project or a mounted volume in a container.
