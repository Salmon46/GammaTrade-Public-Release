# Performance

Speed matters to GammaTrade mostly for research rather than for trading. A strategy on hourly bars has an hour to make each decision, but AlphaVerify runs the same strategy hundreds of times, on permuted, noisy, and stressed copies of the data, and an optimization runs it once per combination of parameters. Consequently, the time of one backtest multiplies quickly, and it is what decides whether a full verification takes seconds or an afternoon. This page reports what each layer costs, and how to measure it on your own machine.

## Reference measurements

Measured on December 30, 2026, on an AMD Ryzen 9 7900X with Windows 11, the C++ code compiled with MSVC in Release mode, and Python 3.13.14, with `scripts/benchmark_suite.py`. The strategy rows run the `Trend` example on the same 10,000 synthetic hourly BTC/USD bars (`synthetic_bars` with seed 42), with 100,000 in cash, 5 basis points of commission, and 2 of slippage. All three produce the same 228 fills and the same final equity of 112,906.69.

| Workload | Result |
| --- | --- |
| C++ engine, 200,000 market orders with risk checks and accounting | 236.6 ns per order, 4,227,097 orders per second |
| Python strategy (`examples/cpp/trend_py.py`) through the Python engine host | 139.54 ms, 71,662 bars per second |
| The same strategy compiled from `examples/cpp/trend.cpp`, run by the same host | 16.26 ms, 615,093 bars per second, 8.58× the Python strategy |
| The compiled strategy in the standalone runner, from a CSV file | 3.281 ms, 3,047,665 bars per second, 42.53× the Python strategy |

The strategy times are medians of five runs. In both of the last two rows the loop over the bars runs entirely in C++. The difference between them is the Python host's work around that loop: it checks the bars, converts them for the engine, and builds the equity curve, trades, and metrics that reports and AlphaVerify use.

### Latency

| Measurement | p50 | p95 | p99 | p99.9 | Max | Mean |
| --- | --- | --- | --- | --- | --- | --- |
| One price update into the engine (`on_tick`), 50,000 samples | 0 ns | 100 ns | 100 ns | 100 ns | 400 ns | 34 ns |
| One-way transit through the lock-free ring between two threads, 50,000 samples | 50 ns | 100 ns | 100 ns | 150 ns | 41,250 ns | 63 ns |

The ring figure is half of a round trip: one thread pushes a message onto one ring, and another thread pops it and answers on a second ring. The single maximum of 41 µs is a thread being descheduled by the operating system, which no lock-free structure prevents; pinning threads to isolated cores is what removes such outliers.

### Shared-memory pipeline

`gammatrade_runner --shm-demo 10000` streams 10,000 bars through a shared-memory ring into the runner, which runs the compiled `trend` strategy and writes its orders onto a second shared-memory ring. Over 10,000 bars it placed 80 orders in 3.15 ms in total:

| Stage | p50 | p99 | p99.9 |
| --- | --- | --- | --- |
| From taking a bar off the ring to the strategy returning | 300 ns | 700 ns | 1,400 ns |
| From taking a bar off the ring to the engine accepting the resulting order (80 samples) | 600 ns | 1,500 ns | 1,500 ns |

### Timer resolution

Windows' `std::chrono::steady_clock` ticks every 100 ns. Measurements below that are therefore rounded to 0 or 100 ns each, which is why the medians above are 0 and 50 ns; the means are the more informative figures there. Linux timers are finer.

## Measuring on your machine

The `bench` command times the parts that need no compiler:

```bash
gammatrade bench --orders 200000         # the C++ engine
gammatrade bench --ipc --messages 50000  # price updates and the ring
gammatrade bench sma_crossover --runs 10 # a backtest of any strategy
```

The full suite builds `examples/cpp/trend.cpp`, which needs CMake and a C++17 compiler. It runs from the root of the repository, and the runner rows are only included when the runner is given:

```bash
cmake -S services/runner -B build/runner -DCMAKE_BUILD_TYPE=Release
cmake --build build/runner --config Release
python scripts/benchmark_suite.py --bars 10000 --messages 50000 --runner build/runner/gammatrade_runner
```

With MSVC the runner is at `build/runner/Release/gammatrade_runner.exe`. The suite prints its results as JSON.

`gammatrade parity` reports the time of a Python strategy and its compiled version on any data:

```bash
gammatrade parity examples/cpp/trend_py.py examples/cpp/trend.so:trend --repeats 5
```

## What makes a backtest faster

| Change | Why it helps |
| --- | --- |
| Compile the strategy in C++ | Removes the Python call for every bar; about 8× in the measurement above |
| Leave out `costs.model`, `risk.rules`, and `instruments` where they don't matter | Without them, AlphaVerify runs many scenarios of a compiled strategy on a C++ thread pool; see [the architecture](architecture.md#python-and-c-strategies) |
| Use a longer timeframe | Time grows with the number of bars |
| Narrow the grid, or set `--max-trials` | Each combination is a full backtest |
| Run `--suite validity`, or single checks with `--check`, while developing | Runs 7 of the 18 checks |
