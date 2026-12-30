// Runs many backtests of a compiled strategy at once, for AlphaVerify

#include "gammatrade/c_api.h"
#include "gammatrade/engine.hpp"

#include <algorithm>
#include <atomic>
#include <cmath>
#include <cstring>
#include <map>
#include <numeric>
#include <random>
#include <string>
#include <thread>
#include <unordered_map>
#include <vector>

namespace gammatrade::batch {

namespace {

using namespace gammatrade::core;

struct OpenTrade {
  Side side = Side::BUY;
  double opened = 0.0;
  double entry_value = 0.0;
  double closed = 0.0;
  double exit_value = 0.0;
  double commission = 0.0;
};

class FastTradeBook {
public:
  void add(const Report &report) {
    double left = report.last_quantity;
    const double price = report.last_price;
    if (left <= 0.0) {
      return;
    }
    const double fee = report.commission / left;
    auto it = open_.find(report.symbol);
    if (it != open_.end() && it->second.side != report.side) {
      OpenTrade &t = it->second;
      const double qty = std::min(left, t.opened - t.closed);
      t.closed += qty;
      t.exit_value += qty * price;
      t.commission += qty * fee;
      left -= qty;
      if (t.opened - t.closed <= 1e-9 * t.opened) {
        const double sign_s = t.side == Side::BUY ? 1.0 : -1.0;
        const double gross = (t.exit_value - t.entry_value) * sign_s;
        pnls.push_back(gross - t.commission);
        open_.erase(it);
      }
    }
    if (left > 1e-9 * report.last_quantity) {
      auto [ins, is_new] = open_.try_emplace(report.symbol, OpenTrade{report.side});
      OpenTrade &t = ins->second;
      t.opened += left;
      t.entry_value += left * price;
      t.commission += left * fee;
    }
  }

  std::vector<double> pnls;

private:
  std::unordered_map<std::string, OpenTrade> open_;
};

// The same as shuffle_bars() in gammatrade/verify/lab.py
std::vector<GtBar> shuffle_bars_native(const std::vector<GtBar> &bars, uint64_t seed) {
  if (bars.size() <= 1) {
    return bars;
  }
  std::vector<int64_t> times;
  times.reserve(bars.size());
  for (const auto &b : bars) {
    times.push_back(b.timestamp_ms);
  }
  std::sort(times.begin(), times.end());
  times.erase(std::unique(times.begin(), times.end()), times.end());

  std::mt19937_64 rng(seed);
  std::uniform_real_distribution<double> uni(0.0, 1.0);
  std::vector<double> inside(times.size()), between(times.size());
  for (size_t i = 0; i < times.size(); ++i) {
    inside[i] = uni(rng);
    between[i] = uni(rng);
  }

  std::map<std::string, std::vector<GtBar>> by_sym;
  for (const auto &b : bars) {
    by_sym[b.symbol].push_back(b);
  }

  std::vector<GtBar> out;
  out.reserve(bars.size());
  for (const auto &[sym, series] : by_sym) {
    out.push_back(series.front());
    const size_t n = series.size();
    if (n <= 1) {
      continue;
    }
    const size_t m = n - 1;
    std::vector<size_t> moves(m), gaps(m);
    std::iota(moves.begin(), moves.end(), 0);
    std::iota(gaps.begin(), gaps.end(), 0);

    std::vector<size_t> at(m);
    for (size_t i = 0; i < m; ++i) {
      auto it = std::lower_bound(times.begin(), times.end(), series[i + 1].timestamp_ms);
      at[i] = static_cast<size_t>(it - times.begin());
    }
    std::sort(moves.begin(), moves.end(),
              [&](size_t a, size_t b) { return inside[at[a]] < inside[at[b]]; });
    std::sort(gaps.begin(), gaps.end(),
              [&](size_t a, size_t b) { return between[at[a]] < between[at[b]]; });

    double running_close = std::log(series[0].close);
    for (size_t i = 0; i < m; ++i) {
      const GtBar &ms = series[moves[i] + 1];
      const GtBar &gs = series[gaps[i] + 1];
      const GtBar &gs_prev = series[gaps[i]];

      const double lo_open = std::log(ms.open);
      const double up = std::log(ms.high) - lo_open;
      const double down = std::log(ms.low) - lo_open;
      const double move = std::log(ms.close) - lo_open;
      const double gap = std::log(gs.open) - std::log(gs_prev.close);

      running_close += gap + move;
      const double start = running_close - move;
      const double o = std::exp(start);
      const double h = std::exp(start + up);
      const double l = std::exp(start + down);
      const double c = std::exp(running_close);

      GtBar nb = series[i + 1];
      nb.open = o;
      nb.high = std::max({o, h, c});
      nb.low = std::min({o, l, c});
      nb.close = c;
      nb.volume = ms.volume;
      out.push_back(nb);
    }
  }
  std::stable_sort(out.begin(), out.end(),
                   [](const GtBar &a, const GtBar &b) { return a.timestamp_ms < b.timestamp_ms; });
  return out;
}

std::vector<GtBar> add_noise_native(const std::vector<GtBar> &bars, uint64_t seed, double size) {
  std::map<std::string, std::vector<double>> ranges;
  for (const auto &b : bars) {
    ranges[b.symbol].push_back((b.high - b.low) / b.close);
  }
  std::unordered_map<std::string, double> usual;
  for (auto &[sym, vals] : ranges) {
    std::sort(vals.begin(), vals.end());
    const size_t n = vals.size();
    usual[sym] = (n % 2 == 1) ? vals[n / 2] : 0.5 * (vals[n / 2 - 1] + vals[n / 2]);
  }
  std::mt19937_64 rng(seed);
  std::normal_distribution<double> norm(0.0, size);
  std::vector<GtBar> out;
  out.reserve(bars.size());
  for (const auto &b : bars) {
    const double u = usual[b.symbol];
    auto jitter = [&]() { return 1.0 + u * std::max(-4.0, std::min(4.0, norm(rng))); };
    const double o = b.open * jitter();
    const double h = b.high * jitter();
    const double l = b.low * jitter();
    const double c = b.close * jitter();
    GtBar nb = b;
    nb.open = o;
    nb.high = std::max({o, h, l, c});
    nb.low = std::min({o, h, l, c});
    nb.close = c;
    out.push_back(nb);
  }
  return out;
}

}  // namespace

int32_t run_batch(const GtPluginInfo *plugin, const GtEngineConfig *base_config,
                  const GtRiskConfig *risk_config, const GtBar *bars, int32_t bar_count,
                  const GtDataEvent *events, int32_t event_count,
                  const GtBatchScenario *scenarios, int32_t scenario_count, int32_t workers,
                  GtBatchOutcome *outcomes, double *returns_buffer, int32_t max_returns_per_run,
                  double *pnl_buffer, int32_t max_pnls_per_run) {
  if (plugin == nullptr || base_config == nullptr || risk_config == nullptr || bars == nullptr ||
      scenarios == nullptr || outcomes == nullptr || bar_count <= 0 || scenario_count <= 0) {
    return -1;
  }

  std::vector<GtBar> all_bars(bars, bars + bar_count);
  const int32_t num_threads =
      std::max(1, std::min(scenario_count,
                           workers > 0 ? workers : static_cast<int32_t>(std::thread::hardware_concurrency())));

  std::atomic<int32_t> cursor{0};

  auto worker = [&]() {
    while (true) {
      const int32_t idx = cursor.fetch_add(1, std::memory_order_relaxed);
      if (idx >= scenario_count) {
        break;
      }
      const GtBatchScenario &sc = scenarios[idx];
      GtBatchOutcome &out = outcomes[idx];
      out = {};

      GtStrategy strat{};
      char err_buf[200] = {};
      if (!plugin->create(sc.params, sc.param_count, &strat, err_buf, sizeof(err_buf))) {
        out.refused = 1;
        continue;
      }

      std::vector<GtBar> warm_up;
      std::vector<GtBar> active;
      if (sc.start_ms > 0 || sc.end_ms > 0) {
        const int64_t end_lim = sc.end_ms > 0 ? sc.end_ms : INT64_MAX;
        for (const auto &b : all_bars) {
          if (sc.start_ms > 0 && b.timestamp_ms < sc.start_ms) {
            warm_up.push_back(b);
          } else if (b.timestamp_ms >= sc.start_ms && b.timestamp_ms <= end_lim) {
            active.push_back(b);
          }
        }
      } else {
        active = all_bars;
      }

      if (sc.shuffle_seed >= 0) {
        active = shuffle_bars_native(active, static_cast<uint64_t>(sc.shuffle_seed));
      }
      if (sc.noise_seed >= 0 && sc.noise_size > 0.0) {
        active = add_noise_native(active, static_cast<uint64_t>(sc.noise_seed), sc.noise_size);
      }

      std::vector<GtBar> combined;
      combined.reserve(warm_up.size() + active.size());
      combined.insert(combined.end(), warm_up.begin(), warm_up.end());
      combined.insert(combined.end(), active.begin(), active.end());

      std::vector<GtDataEvent> filtered_events;
      if (events != nullptr && event_count > 0) {
        const int64_t end_lim = sc.end_ms > 0 ? sc.end_ms : INT64_MAX;
        for (int32_t e = 0; e < event_count; ++e) {
          if (events[e].timestamp_ms <= end_lim) {
            filtered_events.push_back(events[e]);
          }
        }
      }

      GtEngineConfig ec = *base_config;
      ec.cost_factor *= sc.cost_factor > 0.0 ? sc.cost_factor : (sc.cost_factor == 0.0 ? 0.0 : 1.0);
      ec.latency_ms += sc.latency_ms;
      GtEngine *eng = gt_engine_create(&ec, risk_config);

      std::vector<double> equity(combined.size(), 0.0);
      std::vector<uint8_t> exposed(combined.size(), 0);
      const int32_t steps = gt_backtest(
          eng, &strat, combined.data(), static_cast<int32_t>(combined.size()),
          static_cast<int32_t>(warm_up.size()),
          filtered_events.empty() ? nullptr : filtered_events.data(),
          static_cast<int32_t>(filtered_events.size()), equity.data(), exposed.data(), err_buf,
          sizeof(err_buf));

      strat.destroy(strat.self);

      if (steps < 0) {
        gt_engine_destroy(eng);
        out.refused = 1;
        continue;
      }

      const int32_t ret_cap = std::min(steps, max_returns_per_run);
      double *ret_dst = returns_buffer != nullptr ? (returns_buffer + static_cast<size_t>(idx) * max_returns_per_run)
                                                  : nullptr;
      double prev = ec.initial_cash;
      for (int32_t i = 0; i < ret_cap; ++i) {
        const double r = prev > 0.0 ? std::max(-1.0, (equity[static_cast<size_t>(i)] - prev) / prev) : 0.0;
        if (ret_dst != nullptr) {
          ret_dst[i] = r;
        }
        prev = equity[static_cast<size_t>(i)];
      }
      out.return_count = ret_cap;

      const int32_t waiting = gt_engine_waiting(eng);
      if (waiting > 0) {
        std::vector<GtReport> reps(static_cast<size_t>(waiting));
        const int32_t got = gt_engine_take_reports(eng, reps.data(), waiting);
        FastTradeBook book;
        for (int32_t i = 0; i < got; ++i) {
          Report r;
          r.symbol = reps[static_cast<size_t>(i)].symbol;
          r.side = static_cast<Side>(reps[static_cast<size_t>(i)].side);
          r.last_quantity = reps[static_cast<size_t>(i)].last_quantity;
          r.last_price = reps[static_cast<size_t>(i)].last_price;
          r.commission = reps[static_cast<size_t>(i)].commission;
          book.add(r);
        }
        out.trades = static_cast<int32_t>(book.pnls.size());
        const int32_t pnl_cap = std::min(out.trades, max_pnls_per_run);
        if (pnl_buffer != nullptr && pnl_cap > 0) {
          double *pnl_dst = pnl_buffer + static_cast<size_t>(idx) * max_pnls_per_run;
          std::memcpy(pnl_dst, book.pnls.data(), static_cast<size_t>(pnl_cap) * sizeof(double));
        }
        out.pnl_count = pnl_cap;
      }

      gt_engine_destroy(eng);
    }
  };

  std::vector<std::thread> pool;
  pool.reserve(static_cast<size_t>(num_threads));
  for (int32_t t = 0; t < num_threads; ++t) {
    pool.emplace_back(worker);
  }
  for (auto &t : pool) {
    t.join();
  }
  return scenario_count;
}

}  // namespace gammatrade::batch
