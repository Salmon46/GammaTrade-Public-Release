# C++ strategies and parity

Most strategies never need C++. A Python strategy already runs on the C++ engine, and a backtest of a year of hourly bars takes well under a second. C++ becomes worthwhile in two situations: when a strategy is run thousands of times, as AlphaVerify and the optimizer do, or when it has to react within microseconds in the standalone runner. For those cases the header-only SDK, `gammatrade/sdk.hpp`, provides the same strategy model in C++17, and a strategy compiled with it is a drop-in replacement for the Python version.

A port is only useful if it is exact. A C++ version that trades slightly differently is a different strategy, and every verification of the Python original would no longer apply to it. The `gammatrade parity` command exists to prove that a port is exact.

## Requirements

`gammatrade build` needs CMake 3.16 or newer and a C++17 compiler: Visual Studio 2019 or newer with the C++ workload on Windows, the Xcode command line tools on macOS, or GCC or Clang on Linux. If CMake is not installed, `pip install cmake` provides it. On Windows, `build` also finds the CMake that ships with Visual Studio. The SDK headers are installed with the Python package, so nothing else is needed.

## A first strategy

```bash
gammatrade new trend --cpp       # writes trend.cpp and gammatrade.toml
gammatrade build trend.cpp       # compiles trend.dll, trend.so, or trend.dylib
gammatrade backtest --open       # gammatrade.toml already points at the library
```

`examples/cpp/trend.cpp` holds a strategy, a risk rule, and an execution model in one library. The strategy part:

```cpp
#include <gammatrade/sdk.hpp>

#include <map>

using namespace gammatrade::sdk;

class Trend : public Strategy {
public:
  static Params defaults() { return {{"fast", 12}, {"slow", 48}, {"allocation", 0.45}}; }

  explicit Trend(const Params &params)
      : fast_(params.whole("fast")), slow_(params.whole("slow")), allocation_(params.get("allocation")) {
    if (fast_ >= slow_) {
      throw std::invalid_argument("fast has to be smaller than slow");
    }
  }

  void update(const GtBar &bar) override {
    auto [averages, is_new] = averages_.try_emplace(bar.symbol, Averages{EMA(fast_), EMA(slow_)});
    averages->second.fast.update(bar.close);
    averages->second.slow.update(bar.close);
  }

  void on_bar(const GtBar &bar) override {
    const auto &averages = averages_.at(bar.symbol);
    if (!averages.slow.value()) {
      return;
    }
    const bool rising = *averages.fast.value() > *averages.slow.value();
    const bool holding = position(bar.symbol).quantity > 0.0;
    if (rising && !holding) {
      buy(bar.symbol, size(bar.symbol, allocation_), {bar.close * 0.9});
    } else if (!rising) {
      close(bar.symbol);
    }
  }

private:
  struct Averages {
    EMA fast;
    EMA slow;
  };
  int fast_;
  int slow_;
  double allocation_;
  std::map<std::string, Averages> averages_;
};

GAMMATRADE_PLUGINS(strategy<Trend>("trend"))
```

`gammatrade build` prints the name under which each part can be used:

```text
 Kind        Use it as
 strategy    trend.dll:trend
 risk rule   trend.dll:daily_entries
 execution…  trend.dll:broker
```

```bash
gammatrade backtest trend.dll:trend -p fast=20 --rule trend.dll:daily_entries:most=2 --execution trend.dll:broker
```

A library with only one strategy can be named without the `:trend` part.

## The SDK

### Strategies

A strategy derives from `gammatrade::sdk::Strategy` and overrides the hooks it needs:

| Method | Called |
| --- | --- |
| `on_start()` | Once before the first bar |
| `update(const GtBar &)` | For every bar, including warm-up bars, before `on_bar`. Update indicators here |
| `on_bar(const GtBar &)` | When a bar closes. Required |
| `on_tick(symbol, price, bid, ask, timestamp_ms)` | On every trade in a live session |
| `on_order(const GtReport &)` | When an order changes |
| `on_data(const DataEvent &)` | For external data; `event.get("temperature_celsius")`, `event.text(...)`, `event.has(...)` |
| `on_book(const OrderBookView &)` | For Level-2 books; `best_bid()`, `spread_bps()`, `imbalance(depth)` |

A Python strategy receives `on_bar` only once its indicators are ready. C++ indicators are plain objects owned by the strategy, so a C++ strategy receives `on_bar` for every bar and checks readiness itself, as `trend.cpp` does with `if (!averages.slow.value())`.

The protected helpers mirror the Python ones:

| Helper | Does |
| --- | --- |
| `buy(symbol, quantity, exits)`, `sell(...)` | Market orders, with optional `Exits{stop_loss, take_profit, trailing_stop}` |
| `send(symbol, side, quantity, type, limit, stop, exits, reduce_only, post_only)` | Any order type |
| `close(symbol)` | Closes the position with a reduce-only market order |
| `cancel(id)`, `amend(id, quantity, limit, stop)`, `set_exits(symbol, exits)` | As in Python |
| `position(symbol)`, `account()`, `last_price(symbol)` | Account state |
| `size(symbol, fraction)`, `size_by_risk(symbol, stop_loss, risk)` | The same sizing as in Python |

### Parameters

`static Params defaults()` declares the parameters and their defaults, and the constructor receives the values for the run. `params.get(name)` returns a `double` and `params.whole(name)` an `int`. Parameters given with `-p`, in `gammatrade.toml`, or in a grid reach the constructor the same way as for a Python strategy, so the optimizer and AlphaVerify work unchanged. An exception thrown in the constructor, such as the one `trend.cpp` throws for `fast >= slow`, becomes a `ValueError` with its message, and the optimizer and AlphaVerify skip that combination as one the strategy refuses.

### Indicators

The SDK has `SMA`, `EMA`, `StdDev`, `RSI`, `ATR`, `ROC`, `BollingerBands`, `MACD`, and `Donchian`, plus `crossed_above` and `crossed_below`, and a `BarResampler` that builds longer bars from shorter ones. Each indicator's `value()` is a `std::optional<double>` that is empty until the indicator has enough bars, and `previous()` holds the value before. They compute the same numbers as the Python indicators of the same name; window sums use Neumaier compensation so that they agree with Python's `math.fsum`.

### Risk rules and execution models

```cpp
class DailyEntries : public RiskRule {
public:
  static Params defaults() { return {{"most", 3}}; }
  explicit DailyEntries(const Params &params) : most_(params.whole("most")) {}

  std::string check(const GtOrder &order, double price, const GtAccount &account) override {
    return count_today(order) >= most_ ? "already " + std::to_string(most_) + " entries today" : "";
  }
  void on_approved(const GtOrder &order, double, const GtAccount &) override { count(order); }
  ...
};

class Broker : public ExecutionModel {
public:
  double commission(const GtTrade &trade) override { ... }
  double fill_price(const GtTrade &trade) override { ... }      // optional
  double fill_quantity(const GtTrade &trade) override { ... }   // optional
};

GAMMATRADE_PLUGINS(strategy<Trend>("trend"), risk_rule<DailyEntries>("daily_entries"),
                   execution_model<Broker>("broker"))
```

A rule's `check` returns an empty string to allow an order and a reason to refuse it. As in Python, it is only asked about orders that open or increase a position, and `on_approved` is called only once every limit and rule has approved. An exception in a rule refuses the order with the exception's message; an exception in an execution model makes the engine fall back to the `CostConfig` settings and say so once.

Compiled rules and models work with Python strategies too, and the other way around.

## Parity

```bash
gammatrade parity examples/cpp/trend_py.py trend.dll:trend --source synthetic
```

```text
PASS Parity: Trend vs. trend (2,000 bars)
Metric             Reference    Candidate                  Delta / Speedup
Closed trades             20           20                      exact match
Final equity      106,937.34   106,937.34               max rel 0.0000 bps
Median runtime      27.76 ms      3.44 ms                            8.07x
Latency per bar     13.88 us      1.72 us   200-run verify: 5.55s -> 0.69s
```

`parity` backtests both strategies on the same bars with the same settings, `--repeats 3` times each, and compares every closed trade and the equity curve. It passes only if both runs made the same number of trades, each with the same symbol, side, entry and exit times, and exit reason, with quantities, prices, profit, and commission that agree to a relative 1e-5 (or `--tol`, if larger), and if the equity curves differ by no more than `--tol`, a relative 1e-6 by default. It exits with status 1 otherwise, so a CI job can guard a port against drifting from its reference. The last line estimates what the speedup means for a 200-run verification.

The usual causes of a mismatch are an indicator updated in `on_bar` instead of `update`, which skips the warm-up bars; a different warm-up check; and integer division where Python divides floats.

## Where compiled strategies run

| Where | How |
| --- | --- |
| `backtest()` and `gammatrade backtest` | The whole run happens inside the engine (`gt_backtest`), without returning to Python per bar |
| AlphaVerify | Many runs at once on a C++ thread pool (`gt_batch_backtest`), when the run uses no risk rules, execution models, or instrument specs. The stress and ablation scenarios run in Python worker processes |
| Paper and live sessions | Through the same wrapper as a Python strategy, bar by bar and tick by tick |
| Docker services | Mounted from `strategies/` and run by the strategy service |
| `gammatrade_runner` | Without Python at all |

## The standalone runner

`services/runner/` builds `gammatrade_runner`, a C++ program that loads a compiled strategy and runs it against the engine directly.

```bash
cmake -S services/runner -B build/runner
cmake --build build/runner --config Release
```

```bash
gammatrade_runner --plugin trend.so:trend --csv bars.csv --cash 100000 --param fast=20
gammatrade_runner --plugin trend.so:trend --shm-in market --shm-out orders
gammatrade_runner --plugin trend.so:trend --shm-demo 10000
gammatrade_runner --ipc-bench 50000
```

| Mode | Does |
| --- | --- |
| `--csv FILE` | Replays a CSV of bars and prints the result, like a backtest |
| `--shm-in`, `--shm-out` | Reads market events from one shared-memory channel and writes order signals to another, for a low-latency pipeline |
| `--shm-demo N` | Runs the shared-memory pipeline on N generated events and reports the latency from event to order |
| `--ipc-bench N` | Measures the latency of the lock-free ring itself |

`--symbol`, `--cash`, `--commission-bps`, `--slippage-bps`, and `--param` set the run. The channels use the single-producer, single-consumer ring in `cpp/include/gammatrade/ipc/`. [Performance](performance.md) lists measured latencies.

## Using the engine from C++ or other languages

The C++ library installs as a CMake package:

```bash
cmake -S cpp -B build/core && cmake --build build/core --config Release
cmake --install build/core --prefix /opt/gammatrade
```

```cmake
find_package(GammaTrade REQUIRED)
target_link_libraries(my_program PRIVATE GammaTrade::gammatrade_engine)   # or GammaTrade::gammatrade_core
```

`gammatrade_engine` is the static engine library with its C++ API (`engine.hpp`, `risk_manager.hpp`). `gammatrade_core` is the shared library with the plain C interface declared in `c_api.h`, which any language with a C foreign-function interface can call; it is what the Python package loads.

## More examples

| File | Shows |
| --- | --- |
| `examples/cpp/trend.cpp` | A strategy, a risk rule, and an execution model in one library |
| `examples/cpp/trend_py.py` | The Python original of `trend.cpp`, for parity |
| `examples/cpp/book_imbalance.cpp` | Trading on Level-2 book imbalance |
| `examples/cpp/weather_strategy.cpp` | Combining bars with external `DataEvent`s |
| `examples/cpp/market_adapter_redis.cpp` | A standalone market data adapter that publishes Protobuf ticks to the Docker services' Redis streams |
