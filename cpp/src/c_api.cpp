#include "gammatrade/c_api.h"
#include "gammatrade/engine.hpp"
#include "gammatrade/fix/fix44.hpp"
#include "gammatrade/ipc/latency.hpp"
#include "gammatrade/ipc/spsc_ring.hpp"
#include "gammatrade/plugins.hpp"

#include <algorithm>
#include <atomic>
#include <chrono>
#include <cstring>
#include <filesystem>
#include <iterator>
#include <map>
#include <memory>
#include <string>
#include <thread>
#include <vector>

namespace gammatrade::batch {
int32_t run_batch(const GtPluginInfo *plugin, const GtEngineConfig *base_config,
                  const GtRiskConfig *risk_config, const GtBar *bars, int32_t bar_count,
                  const GtDataEvent *events, int32_t event_count,
                  const GtBatchScenario *scenarios, int32_t scenario_count, int32_t workers,
                  GtBatchOutcome *outcomes, double *returns_buffer, int32_t max_returns_per_run,
                  double *pnl_buffer, int32_t max_pnls_per_run);
}  // namespace gammatrade::batch

using namespace gammatrade::core;
using gammatrade::core::to_c;

struct GtEngine {
  Engine engine;
  std::vector<Report> reports;
};

struct GtLibrary {
  std::vector<GtPluginInfo> plugins;
};

namespace {
template <size_t N>
void copy_text(char (&out)[N], const std::string &text) {
  const size_t size = std::min(text.size(), N - 1);
  std::memcpy(out, text.data(), size);
  out[size] = '\0';
}

Order from_c(const GtOrder &in) {
  Order order;
  order.client_order_id = in.client_order_id;
  order.symbol = in.symbol;
  order.side = static_cast<Side>(in.side);
  order.type = static_cast<OrderType>(in.type);
  order.time_in_force = static_cast<TimeInForce>(in.time_in_force);
  order.status = static_cast<OrderStatus>(in.status);
  order.reduce_only = in.reduce_only != 0;
  order.post_only = in.post_only != 0;
  order.triggered = in.triggered != 0;
  order.is_exit = in.is_exit != 0;
  order.quantity = in.quantity;
  order.filled_quantity = in.filled_quantity;
  order.limit_price = in.limit_price;
  order.stop_price = in.stop_price;
  order.average_price = in.average_price;
  order.commission = in.commission;
  order.created_ms = in.created_ms;
  order.exits = {in.exit_stop_loss, in.exit_take_profit, in.exit_trailing_pct};
  return order;
}

void to_c(const Report &report, GtReport &out) {
  out.order_id = report.order_id;
  copy_text(out.client_order_id, report.client_order_id);
  copy_text(out.symbol, report.symbol);
  out.side = static_cast<int32_t>(report.side);
  out.status = static_cast<int32_t>(report.status);
  out.reject_reason = static_cast<int32_t>(report.reject_reason);
  out.is_exit = report.is_exit;
  out.quantity = report.quantity;
  out.filled_quantity = report.filled_quantity;
  out.average_price = report.average_price;
  out.last_quantity = report.last_quantity;
  out.last_price = report.last_price;
  out.commission = report.commission;
  out.realized_pnl = report.realized_pnl;
  out.timestamp_ms = report.timestamp_ms;
  copy_text(out.message, report.message);
}

void to_c(const Position &position, GtPosition &out) {
  copy_text(out.symbol, position.symbol);
  out.quantity = position.quantity;
  out.average_price = position.average_price;
  out.realized_pnl = position.realized_pnl;
  out.last_price = position.last_price;
  out.stop_loss = position.exits.stop_loss;
  out.take_profit = position.exits.take_profit;
  out.trailing_pct = position.exits.trailing_pct;
  out.best_price = position.best_price;
}

template <typename In, typename Out>
int32_t copy_all(const std::vector<In> &items, Out *out, int32_t capacity) {
  const int32_t count = static_cast<int32_t>(items.size());
  for (int32_t i = 0; out != nullptr && i < std::min(count, capacity); ++i) {
    to_c(items[static_cast<size_t>(i)], out[i]);
  }
  return count;
}

int32_t queue(GtEngine *engine, std::vector<Report> fresh) {
  engine->reports.insert(engine->reports.end(), std::make_move_iterator(fresh.begin()),
                         std::make_move_iterator(fresh.end()));
  return static_cast<int32_t>(engine->reports.size());
}
}  // namespace

int32_t gt_abi_version(void) { return GT_ABI_VERSION; }

GtEngine *gt_engine_create(const GtEngineConfig *config, const GtRiskConfig *risk) {
  EngineConfig ec;
  ec.initial_cash = config->initial_cash;
  ec.slippage_bps = config->slippage_bps;
  ec.commission_bps = config->commission_bps;
  ec.max_volume_share = config->max_volume_share;
  ec.borrow_rate = config->borrow_rate;
  ec.cost_factor = config->cost_factor;
  ec.latency_ms = config->latency_ms;
  ec.live = config->live != 0;
  ec.fill_on_next_tick = config->fill_on_next_tick != 0;
  RiskConfig rc;
  rc.max_order_size = risk->max_order_size;
  rc.max_order_value = risk->max_order_value;
  rc.max_position_value = risk->max_position_value;
  rc.max_drawdown = risk->max_drawdown;
  rc.max_daily_loss = risk->max_daily_loss;
  rc.max_leverage = risk->max_leverage;
  rc.max_positions = risk->max_positions;
  rc.max_orders_per_second = risk->max_orders_per_second;
  rc.allow_short = risk->allow_short != 0;
  rc.max_price_deviation_pct = risk->max_price_deviation_pct;
  rc.max_staleness_ms = risk->max_staleness_ms;
  return new GtEngine{Engine(ec, rc), {}};
}

void gt_engine_destroy(GtEngine *engine) { delete engine; }

void gt_engine_add_risk_rule(GtEngine *engine, const GtRiskRule *rule) {
  engine->engine.add_risk_rule(wrap(*rule));
}

void gt_engine_set_execution_model(GtEngine *engine, const GtExecutionModel *model) {
  engine->engine.set_execution_model(wrap(*model, engine->engine.config()));
}

void gt_engine_register_instrument(GtEngine *engine, const GtInstrumentSpec *spec) {
  InstrumentSpec s;
  s.symbol = spec->symbol;
  s.tick_size = spec->tick_size;
  s.lot_size = spec->lot_size;
  s.min_notional = spec->min_notional;
  s.maker_fee_bps = spec->maker_fee_bps;
  s.taker_fee_bps = spec->taker_fee_bps;
  engine->engine.register_instrument(s);
}

const GtLibrary *gt_library_open(const char *path, char *error, int32_t capacity) {
  static std::map<std::string, std::unique_ptr<GtLibrary>> open;  // info pointers stay valid
  static std::map<std::string, int> times_loaded;
  // A plugin that was built again in the meantime is another library
  std::error_code no_file;
  const auto built = std::filesystem::last_write_time(std::filesystem::u8path(path), no_file);
  const std::string key =
      std::string(path) + "@" +
      std::to_string(no_file ? 0LL : static_cast<long long>(built.time_since_epoch().count()));
  try {
    auto &library = open[key];
    if (!library) {
      // The system would return the old one for the same path, so write the path differently
      std::string name = path;
      const size_t slash = name.rfind('/');
      if (slash != std::string::npos) {
        for (int i = 0; i < times_loaded[path]; ++i) {
          name.insert(slash + 1, "./");
        }
      }
      library = std::make_unique<GtLibrary>(GtLibrary{load_library(name)});
      ++times_loaded[path];
    }
    return library.get();
  } catch (const std::exception &problem) {
    open.erase(key);
    const std::string text = problem.what();
    const size_t size = std::min(text.size(), static_cast<size_t>(capacity) - 1);
    std::memcpy(error, text.data(), size);
    error[size] = '\0';
    return nullptr;
  }
}

int32_t gt_library_size(const GtLibrary *library) {
  return static_cast<int32_t>(library->plugins.size());
}

const GtPluginInfo *gt_library_plugin(const GtLibrary *library, int32_t index) {
  return &library->plugins.at(static_cast<size_t>(index));
}

int32_t gt_engine_on_bars(GtEngine *engine, const GtBar *bars, int32_t count) {
  std::vector<Bar> list;
  list.reserve(static_cast<size_t>(count));
  for (int32_t i = 0; i < count; ++i) {
    const GtBar &b = bars[i];
    list.push_back({b.symbol, b.open, b.high, b.low, b.close, b.volume, b.timestamp_ms});
  }
  return queue(engine, engine->engine.on_bars(std::move(list)));
}

namespace {
// Lets a compiled strategy trade in a backtest
struct Backtest {
  GtEngine *engine;
  const GtStrategy *strategy;
  GtHost host;
  int64_t now_ms = 0;
  int64_t orders = 0;
  std::string error;

  Backtest(GtEngine *e, const GtStrategy *s) : engine(e), strategy(s) {
    host.context = this;
    host.submit = [](void *context, const GtOrder *order, GtReport *out) {
      auto &self = *static_cast<Backtest *>(context);
      Order request = from_c(*order);
      if (request.client_order_id.empty()) {
        request.client_order_id = "c" + std::to_string(++self.orders);
      }
      request.created_ms = self.now_ms;
      const Report report = self.engine->engine.submit(request);
      to_c(report, *out);
      self.tell({report});
    };
    host.cancel = [](void *context, const char *id) -> int32_t {
      auto &self = *static_cast<Backtest *>(context);
      Report report;
      if (!self.engine->engine.cancel(id, report)) {
        return 0;
      }
      self.tell({report});
      return 1;
    };
    host.amend = [](void *context, const char *id, double new_qty, double new_limit,
                    double new_stop, GtReport *out) -> int32_t {
      auto &self = *static_cast<Backtest *>(context);
      Report report;
      const bool ok = self.engine->engine.amend_order(id, new_qty, new_limit, new_stop, report);
      if (out != nullptr) {
        to_c(report, *out);
      }
      if (ok) {
        self.tell({report});
      }
      return ok ? 1 : 0;
    };
    host.set_exits = [](void *context, const char *symbol, double stop, double target,
                        double trailing) -> int32_t {
      return static_cast<Backtest *>(context)->engine->engine.set_exits(symbol,
                                                                        {stop, target, trailing});
    };
    host.position = [](void *context, const char *symbol, GtPosition *out) {
      gt_engine_position(static_cast<Backtest *>(context)->engine, symbol, out);
    };
    host.account = [](void *context, GtSnapshot *out) {
      gt_engine_snapshot(static_cast<Backtest *>(context)->engine, out);
    };
    host.last_price = [](void *context, const char *symbol) {
      return static_cast<Backtest *>(context)->engine->engine.last_price(symbol);
    };
    host.is_closing = [](void *context, const char *symbol) -> int32_t {
      return static_cast<Backtest *>(context)->engine->engine.is_closing(symbol) ? 1 : 0;
    };
    host.fail = [](void *context, const char *message) {
      auto &self = *static_cast<Backtest *>(context);
      if (self.error.empty()) {
        self.error = message;
      }
    };
  }

  void tell(const std::vector<Report> &fresh) {
    for (const Report &report : fresh) {
      engine->reports.push_back(report);
      if (strategy->on_order != nullptr) {
        GtReport out{};
        to_c(report, out);
        strategy->on_order(strategy->self, &host, &out);
      }
    }
  }

  bool holding() const {
    const auto positions = engine->engine.positions();
    return std::any_of(positions.begin(), positions.end(),
                       [](const Position &p) { return p.quantity != 0.0; });
  }
};
}  // namespace

int32_t gt_backtest(GtEngine *engine, const GtStrategy *strategy, const GtBar *bars, int32_t count,
                    int32_t old_bars, const GtDataEvent *events, int32_t event_count,
                    double *equity, uint8_t *exposed, char *error, int32_t capacity) {
  Backtest run(engine, strategy);
  if (strategy->on_start != nullptr) {
    strategy->on_start(strategy->self, &run.host);
  }
  for (int32_t i = 0; strategy->warm_up != nullptr && i < old_bars; ++i) {
    strategy->warm_up(strategy->self, &bars[i]);
  }
  int32_t next_event = 0;
  int32_t steps = 0;
  for (int32_t begin = old_bars; begin < count && run.error.empty();) {
    const int64_t now = bars[begin].timestamp_ms;
    if (now <= run.now_ms) {
      run.error = "Bars must be sorted by timestamp with at most one bar per symbol and timestamp";
      break;
    }
    run.now_ms = now;
    int32_t end = begin;
    std::vector<Bar> together;
    for (; end < count && bars[end].timestamp_ms == now; ++end) {
      const GtBar &b = bars[end];
      together.push_back({b.symbol, b.open, b.high, b.low, b.close, b.volume, b.timestamp_ms});
    }
    const bool held_before = run.holding();
    run.tell(engine->engine.on_bars(std::move(together)));
    while (events != nullptr && next_event < event_count &&
           events[next_event].timestamp_ms <= now && run.error.empty()) {
      if (strategy->on_data != nullptr) {
        strategy->on_data(strategy->self, &run.host, &events[next_event]);
      }
      ++next_event;
    }
    for (int32_t i = begin; strategy->warm_up != nullptr && i < end; ++i) {
      strategy->warm_up(strategy->self, &bars[i]);
    }
    for (int32_t i = begin; strategy->on_bar != nullptr && i < end && run.error.empty(); ++i) {
      strategy->on_bar(strategy->self, &run.host, &bars[i]);
    }
    equity[steps] = engine->engine.equity();
    exposed[steps] = held_before || run.holding();
    ++steps;
    begin = end;
  }
  if (!run.error.empty()) {
    const size_t size = std::min(run.error.size(), static_cast<size_t>(capacity) - 1);
    std::memcpy(error, run.error.data(), size);
    error[size] = '\0';
    return -1;
  }
  return steps;
}

int32_t gt_engine_on_tick(GtEngine *engine, const char *symbol, double price, double bid,
                          double ask, int64_t timestamp_ms) {
  return queue(engine, engine->engine.on_tick({symbol, price, bid, ask, timestamp_ms}));
}

int32_t gt_engine_on_book(GtEngine *engine, const GtOrderBook *book) {
  OrderBook ob;
  ob.symbol = book->symbol;
  ob.timestamp_ms = book->timestamp_ms;
  ob.sequence = book->sequence;
  const int32_t nb = std::min(book->bid_count, static_cast<int32_t>(GT_BOOK_DEPTH));
  const int32_t na = std::min(book->ask_count, static_cast<int32_t>(GT_BOOK_DEPTH));
  ob.bids.reserve(static_cast<size_t>(std::max(0, nb)));
  ob.asks.reserve(static_cast<size_t>(std::max(0, na)));
  for (int32_t i = 0; i < nb; ++i) {
    ob.bids.push_back({book->bids[i].price, book->bids[i].quantity});
  }
  for (int32_t i = 0; i < na; ++i) {
    ob.asks.push_back({book->asks[i].price, book->asks[i].quantity});
  }
  return queue(engine, engine->engine.on_book(std::move(ob)));
}

int32_t gt_engine_on_book_delta(GtEngine *engine, const char *symbol, int32_t side, double price,
                                double quantity, uint64_t sequence, int64_t timestamp_ms,
                                int32_t *gap_detected) {
  bool gap = false;
  auto reports = engine->engine.apply_book_delta(symbol ? symbol : "", static_cast<Side>(side),
                                                 price, quantity, sequence, timestamp_ms, gap);
  if (gap_detected != nullptr) {
    *gap_detected = gap ? 1 : 0;
  }
  return queue(engine, std::move(reports));
}

int32_t gt_engine_waiting(const GtEngine *engine) {
  return static_cast<int32_t>(engine->reports.size());
}

int32_t gt_engine_take_reports(GtEngine *engine, GtReport *out, int32_t capacity) {
  const int32_t count = std::min(copy_all(engine->reports, out, capacity), capacity);
  engine->reports.erase(engine->reports.begin(), engine->reports.begin() + count);
  return count;
}

void gt_engine_submit(GtEngine *engine, const GtOrder *order, GtReport *out) {
  to_c(engine->engine.submit(from_c(*order)), *out);
}

int32_t gt_engine_cancel(GtEngine *engine, const char *client_order_id, GtReport *out) {
  Report report;
  const bool changed = engine->engine.cancel(client_order_id, report);
  to_c(report, *out);
  return changed;
}

int32_t gt_engine_amend(GtEngine *engine, const char *client_order_id, double new_quantity,
                        double new_limit_price, double new_stop_price, int64_t now_ms,
                        GtReport *out) {
  Report report;
  const bool changed =
      engine->engine.amend_order(client_order_id, new_quantity, new_limit_price, new_stop_price,
                                 report, now_ms);
  if (out != nullptr) {
    to_c(report, *out);
  }
  return changed ? 1 : 0;
}

int32_t gt_engine_check_amend(GtEngine *engine, const char *client_order_id,
                              double new_quantity, double new_limit_price, double new_stop_price,
                              int64_t now_ms, int32_t record, GtReport *out) {
  Report report;
  const bool ok = engine->engine.check_amend(client_order_id, new_quantity, new_limit_price,
                                             new_stop_price, report, now_ms, record != 0);
  if (out != nullptr) {
    to_c(report, *out);
  }
  return ok ? 1 : 0;
}

int32_t gt_engine_set_exits(GtEngine *engine, const char *symbol, double stop_loss,
                            double take_profit, double trailing_pct) {
  return engine->engine.set_exits(symbol, {stop_loss, take_profit, trailing_pct});
}

int32_t gt_engine_venue_update(GtEngine *engine, const char *client_order_id, int32_t status,
                               double filled_quantity, double average_price, double commission,
                               int64_t timestamp_ms, const char *message, GtReport *out) {
  Report report;
  const bool changed = engine->engine.apply_venue_update(
      client_order_id, static_cast<OrderStatus>(status), filled_quantity, average_price,
      commission, timestamp_ms, message, report);
  to_c(report, *out);
  return changed;
}

void gt_engine_remove_from_position(GtEngine *engine, const char *symbol, double quantity) {
  engine->engine.remove_from_position(symbol, quantity);
}

void gt_engine_restore_account(GtEngine *engine, double cash, double realized_pnl,
                               double commission, double peak_equity) {
  engine->engine.restore_account(cash, realized_pnl, commission, peak_equity);
}

void gt_engine_restore_limits(GtEngine *engine, const GtSnapshot *before, const char *reason) {
  Snapshot snap;
  snap.halted = before->halted != 0;
  snap.halted_today = before->halted_today != 0;
  snap.day = before->day;
  snap.day_start_equity = before->day_start_equity;
  engine->engine.restore_limits(snap, reason);
}

void gt_engine_restore_position(GtEngine *engine, const GtPosition *in) {
  Position position;
  position.symbol = in->symbol;
  position.quantity = in->quantity;
  position.average_price = in->average_price;
  position.realized_pnl = in->realized_pnl;
  position.last_price = in->last_price;
  position.exits = {in->stop_loss, in->take_profit, in->trailing_pct};
  position.best_price = in->best_price;
  engine->engine.restore_position(position);
}

void gt_engine_restore_order(GtEngine *engine, const GtOrder *order) {
  engine->engine.restore_order(from_c(*order));
}

void gt_engine_halt(GtEngine *engine, const char *reason) { engine->engine.halt(reason); }
void gt_engine_resume(GtEngine *engine) { engine->engine.resume(); }

int32_t gt_engine_halt_reason(const GtEngine *engine, char *out, int32_t capacity) {
  const RiskManager &risk = engine->engine.risk();
  if (!risk.halted() || capacity <= 0) {
    return 0;
  }
  const std::string &reason = risk.halt_reason();
  const size_t size = std::min(reason.size(), static_cast<size_t>(capacity) - 1);
  std::memcpy(out, reason.data(), size);
  out[size] = '\0';
  return 1;
}

double gt_engine_equity(const GtEngine *engine) { return engine->engine.equity(); }

double gt_engine_last_price(const GtEngine *engine, const char *symbol) {
  return engine->engine.last_price(symbol);
}

void gt_engine_snapshot(const GtEngine *engine, GtSnapshot *out) {
  const Snapshot snap = engine->engine.snapshot();
  *out = {snap.initial_cash, snap.cash,     snap.equity,       snap.peak_equity, snap.realized_pnl,
          snap.unrealized_pnl, snap.commission, snap.drawdown, snap.max_drawdown, snap.orders,
          snap.fills,        snap.rejects,  snap.halted,       snap.halted_today, snap.day,
          snap.day_start_equity, snap.committed};
}

void gt_engine_position(const GtEngine *engine, const char *symbol, GtPosition *out) {
  to_c(engine->engine.position(symbol), *out);
}

int32_t gt_engine_positions(const GtEngine *engine, GtPosition *out, int32_t capacity) {
  return copy_all(engine->engine.positions(), out, capacity);
}

int32_t gt_engine_open_orders(const GtEngine *engine, GtOrder *out, int32_t capacity) {
  return copy_all(engine->engine.open_orders(), out, capacity);
}

int32_t gt_engine_is_closing(const GtEngine *engine, const char *symbol) {
  return engine->engine.is_closing(symbol) ? 1 : 0;
}

int64_t gt_benchmark(int32_t orders) {
  EngineConfig config;
  config.initial_cash = 1e9;
  Engine engine(config, RiskConfig());
  engine.on_tick({"BTC/USD", 50000.0, 49999.0, 50001.0, 1});
  Order order;
  order.symbol = "BTC/USD";
  order.quantity = 0.1;
  const auto start = std::chrono::steady_clock::now();
  for (int32_t i = 0; i < orders; ++i) {
    order.client_order_id = std::to_string(i);
    order.side = i % 2 == 0 ? Side::BUY : Side::SELL;
    order.created_ms = i;
    engine.submit(order);
  }
  return std::chrono::duration_cast<std::chrono::nanoseconds>(std::chrono::steady_clock::now() -
                                                              start)
      .count();
}

namespace {
void to_c(const gammatrade::ipc::LatencySummary &s, GtLatencyStats &out) {
  out.min_ns = s.min_ns;
  out.p50_ns = s.p50_ns;
  out.p95_ns = s.p95_ns;
  out.p99_ns = s.p99_ns;
  out.p999_ns = s.p999_ns;
  out.max_ns = s.max_ns;
  out.mean_ns = s.mean_ns;
  out.samples = s.samples;
}

int32_t copy_str(const std::string &src, char *out, int32_t capacity) {
  if (out == nullptr || capacity <= 0) {
    return -1;
  }
  const size_t n = std::min(src.size(), static_cast<size_t>(capacity) - 1);
  std::memcpy(out, src.data(), n);
  out[n] = '\0';
  return static_cast<int32_t>(n);
}
}  // namespace

void gt_benchmark_ipc(int32_t messages, GtLatencyStats *in_process,
                      GtLatencyStats *lock_free_spsc) {
  const int32_t n = std::max(100, messages);
  using gammatrade::ipc::LatencyRecorder;
  using gammatrade::ipc::SpscRing;

  if (in_process != nullptr) {
    EngineConfig cfg;
    cfg.initial_cash = 1e9;
    Engine engine(cfg, RiskConfig());
    LatencyRecorder rec(static_cast<size_t>(n));
    for (int32_t i = 0; i < n; ++i) {
      const int64_t t0 = LatencyRecorder::now_ns();
      engine.on_tick({"BTC/USD", 50000.0 + (i & 15), 49999.0, 50001.0, i + 1});
      rec.record(LatencyRecorder::now_ns() - t0);
    }
    to_c(rec.summarize(), *in_process);
  }

  if (lock_free_spsc != nullptr) {
    // Two-ring ping-pong times one-way SPSC ring transit (RTT / 2).
    struct Ping {
      int64_t seq;
      double price;
    };
    auto req = std::make_unique<SpscRing<Ping, 64>>();
    auto ack = std::make_unique<SpscRing<int64_t, 64>>();
    std::thread consumer([&]() {
      Ping msg{};
      for (int32_t got = 0; got < n; ++got) {
        while (!req->try_pop(msg)) {
        }
        while (!ack->try_push(msg.seq)) {
        }
      }
    });
    LatencyRecorder rec(static_cast<size_t>(n));
    int64_t reply = 0;
    for (int32_t i = 0; i < n; ++i) {
      const int64_t t0 = LatencyRecorder::now_ns();
      while (!req->try_push({i, 50000.0 + (i & 15)})) {
      }
      while (!ack->try_pop(reply)) {
      }
      rec.record((LatencyRecorder::now_ns() - t0) / 2);
    }
    consumer.join();
    to_c(rec.summarize(), *lock_free_spsc);
  }
}

int32_t gt_batch_backtest(const GtPluginInfo *plugin, const GtEngineConfig *config,
                          const GtRiskConfig *risk, const GtBar *bars, int32_t bar_count,
                          const GtDataEvent *events, int32_t event_count,
                          const GtBatchScenario *scenarios, int32_t scenario_count,
                          int32_t workers, GtBatchOutcome *outcomes, double *returns_buffer,
                          int32_t max_returns_per_run, double *pnl_buffer,
                          int32_t max_pnls_per_run) {
  return gammatrade::batch::run_batch(plugin, config, risk, bars, bar_count, events, event_count,
                                      scenarios, scenario_count, workers, outcomes, returns_buffer,
                                      max_returns_per_run, pnl_buffer, max_pnls_per_run);
}

int32_t gt_fix_encode_new_order(const char *sender_id, const char *target_id, int64_t seq_num,
                                const GtOrder *order, int64_t now_ms, char *out, int32_t capacity) {
  gammatrade::fix::FixSession session({sender_id ? sender_id : "GAMMATRADE",
                                       target_id ? target_id : "VENUE", 30});
  gammatrade::fix::FixMessage msg = session.make_new_order(from_c(*order), now_ms);
  msg.set_int(34, seq_num);
  return copy_str(msg.encode(), out, capacity);
}

int32_t gt_fix_encode_cancel(const char *sender_id, const char *target_id, int64_t seq_num,
                             const GtOrder *order, const char *cancel_id, int64_t now_ms,
                             char *out, int32_t capacity) {
  gammatrade::fix::FixSession session({sender_id ? sender_id : "GAMMATRADE",
                                       target_id ? target_id : "VENUE", 30});
  gammatrade::fix::FixMessage msg =
      session.make_cancel(from_c(*order), cancel_id ? cancel_id : "", now_ms);
  msg.set_int(34, seq_num);
  return copy_str(msg.encode(), out, capacity);
}

int32_t gt_fix_encode_replace(const char *sender_id, const char *target_id, int64_t seq_num,
                              const GtOrder *order, const char *replace_id, int64_t now_ms,
                              char *out, int32_t capacity) {
  gammatrade::fix::FixSession session({sender_id ? sender_id : "GAMMATRADE",
                                       target_id ? target_id : "VENUE", 30});
  gammatrade::fix::FixMessage msg =
      session.make_replace(from_c(*order), replace_id ? replace_id : "", now_ms);
  msg.set_int(34, seq_num);
  return copy_str(msg.encode(), out, capacity);
}

int32_t gt_fix_encode_status_request(const char *sender_id, const char *target_id, int64_t seq_num,
                                     const char *client_order_id, const char *symbol, int32_t side,
                                     int64_t now_ms, char *out, int32_t capacity) {
  gammatrade::fix::FixSession session({sender_id ? sender_id : "GAMMATRADE",
                                       target_id ? target_id : "VENUE", 30});
  gammatrade::fix::FixMessage msg = session.make_status_request(
      client_order_id ? client_order_id : "", symbol ? symbol : "", static_cast<Side>(side), now_ms);
  msg.set_int(34, seq_num);
  return copy_str(msg.encode(), out, capacity);
}

int32_t gt_fix_decode_exec_report(const char *raw, int32_t raw_len, GtReport *out,
                                  char *venue_order_id, int32_t venue_id_capacity, char *error,
                                  int32_t error_capacity) {
  if (raw == nullptr || raw_len <= 0 || out == nullptr) {
    copy_str("invalid input buffer", error, error_capacity);
    return 0;
  }
  gammatrade::fix::FixMessage msg;
  std::string err;
  if (!gammatrade::fix::FixMessage::parse(std::string_view(raw, static_cast<size_t>(raw_len)), msg,
                                          err)) {
    copy_str(err, error, error_capacity);
    return 0;
  }
  Report rep;
  if (!gammatrade::fix::FixSession::to_report(msg, rep)) {
    copy_str("FIX message is not an ExecutionReport (35=8)", error, error_capacity);
    return 0;
  }
  to_c(rep, *out);
  if (venue_order_id != nullptr && venue_id_capacity > 0) {
    const auto oid = msg.get(37);
    copy_str(oid ? std::string(*oid) : "", venue_order_id, venue_id_capacity);
  }
  return 1;
}

int32_t gt_fix_verify_frame(const char *raw, int32_t raw_len, char *msg_type,
                            int32_t msg_type_capacity, char *error, int32_t error_capacity) {
  if (raw == nullptr || raw_len <= 0) {
    copy_str("empty FIX frame", error, error_capacity);
    return 0;
  }
  gammatrade::fix::FixMessage msg;
  std::string err;
  if (!gammatrade::fix::FixMessage::parse(std::string_view(raw, static_cast<size_t>(raw_len)), msg,
                                          err)) {
    copy_str(err, error, error_capacity);
    return 0;
  }
  if (msg_type != nullptr && msg_type_capacity > 0) {
    copy_str(msg.msg_type(), msg_type, msg_type_capacity);
  }
  return 1;
}

struct GtFixSession {
  gammatrade::fix::FixSession session;
  std::vector<std::string> last_replies;
  explicit GtFixSession(gammatrade::fix::FixSessionConfig cfg) : session(std::move(cfg)) {}
};

namespace {
int32_t encode_session_msg(const gammatrade::fix::FixMessage &msg, int64_t *out_seq, char *out,
                           int32_t capacity) {
  if (out_seq != nullptr) {
    *out_seq = msg.get_int(34).value_or(0);
  }
  const std::string encoded = msg.encode();
  if (out == nullptr || capacity <= static_cast<int32_t>(encoded.size())) {
    return -1;
  }
  std::memcpy(out, encoded.data(), encoded.size());
  out[encoded.size()] = '\0';
  return static_cast<int32_t>(encoded.size());
}

template <size_t N>
void copy_fixed(const std::string &src, char (&dst)[N]) {
  const size_t n = std::min(src.size(), N - 1);
  std::memcpy(dst, src.data(), n);
  dst[n] = '\0';
}
}  // namespace

GtFixSession *gt_fix_session_create(const char *sender_id, const char *target_id,
                                    int32_t heart_bt_int, const char *username,
                                    const char *password, const char *account,
                                    int32_t short_sell_side) {
  gammatrade::fix::FixSessionConfig cfg;
  cfg.sender_comp_id = sender_id ? sender_id : "GAMMATRADE";
  cfg.target_comp_id = target_id ? target_id : "VENUE";
  cfg.heart_bt_int = std::max(1, heart_bt_int);
  if (username != nullptr) cfg.username = username;
  if (password != nullptr) cfg.password = password;
  if (account != nullptr) cfg.account = account;
  cfg.short_sell_side = short_sell_side != 0;
  return new GtFixSession(std::move(cfg));
}

void gt_fix_session_destroy(GtFixSession *session) { delete session; }

void gt_fix_session_set_custom_tag(GtFixSession *session, int32_t tag, const char *value) {
  if (session != nullptr && value != nullptr) {
    session->session.set_custom_tag(tag, value);
  }
}

void gt_fix_session_restore_sequences(GtFixSession *session, int64_t next_out_seq,
                                      int64_t expected_in_seq) {
  if (session != nullptr) {
    session->session.restore_sequences(next_out_seq, expected_in_seq);
  }
}

void gt_fix_session_get_sequences(const GtFixSession *session, int64_t *next_out_seq,
                                  int64_t *expected_in_seq) {
  if (session == nullptr) return;
  if (next_out_seq != nullptr) *next_out_seq = session->session.next_out_seq();
  if (expected_in_seq != nullptr) *expected_in_seq = session->session.expected_in_seq();
}

void gt_fix_session_clear_resend(GtFixSession *session) {
  if (session != nullptr) {
    session->session.clear_resend_state();
  }
}

int32_t gt_fix_session_make_logon(GtFixSession *session, int64_t now_ms, int32_t reset_seq,
                                  int64_t *out_seq, char *out, int32_t capacity) {
  if (session == nullptr) return -1;
  return encode_session_msg(session->session.make_logon(now_ms, reset_seq != 0), out_seq, out,
                            capacity);
}

int32_t gt_fix_session_make_logout(GtFixSession *session, int64_t now_ms, const char *text,
                                   int64_t *out_seq, char *out, int32_t capacity) {
  if (session == nullptr) return -1;
  return encode_session_msg(session->session.make_logout(now_ms, text ? text : ""), out_seq, out,
                            capacity);
}

int32_t gt_fix_session_make_heartbeat(GtFixSession *session, int64_t now_ms,
                                      const char *test_req_id, int64_t *out_seq, char *out,
                                      int32_t capacity) {
  if (session == nullptr) return -1;
  return encode_session_msg(
      session->session.make_heartbeat(now_ms, test_req_id ? test_req_id : ""), out_seq, out,
      capacity);
}

int32_t gt_fix_session_make_test_request(GtFixSession *session, int64_t now_ms,
                                         const char *test_req_id, int64_t *out_seq, char *out,
                                         int32_t capacity) {
  if (session == nullptr) return -1;
  return encode_session_msg(
      session->session.make_test_request(now_ms, test_req_id ? test_req_id : ""), out_seq, out,
      capacity);
}

int32_t gt_fix_session_make_reject(GtFixSession *session, int64_t now_ms, int64_t ref_seq_num,
                                   const char *text, int64_t *out_seq, char *out,
                                   int32_t capacity) {
  if (session == nullptr) return -1;
  return encode_session_msg(session->session.make_reject(now_ms, ref_seq_num, text ? text : ""),
                            out_seq, out, capacity);
}

int32_t gt_fix_session_make_new_order(GtFixSession *session, const GtOrder *order, int64_t now_ms,
                                      int64_t *out_seq, char *out, int32_t capacity) {
  if (session == nullptr || order == nullptr) return -1;
  return encode_session_msg(session->session.make_new_order(from_c(*order), now_ms), out_seq, out,
                            capacity);
}

int32_t gt_fix_session_make_cancel(GtFixSession *session, const GtOrder *order,
                                   const char *cancel_id, int64_t now_ms, int64_t *out_seq,
                                   char *out, int32_t capacity) {
  if (session == nullptr || order == nullptr) return -1;
  return encode_session_msg(
      session->session.make_cancel(from_c(*order), cancel_id ? cancel_id : "", now_ms), out_seq,
      out, capacity);
}

int32_t gt_fix_session_make_replace(GtFixSession *session, const GtOrder *order,
                                    const char *replace_id, int64_t now_ms, int64_t *out_seq,
                                    char *out, int32_t capacity) {
  if (session == nullptr || order == nullptr) return -1;
  return encode_session_msg(
      session->session.make_replace(from_c(*order), replace_id ? replace_id : "", now_ms), out_seq,
      out, capacity);
}

int32_t gt_fix_session_make_status_request(GtFixSession *session, const char *client_order_id,
                                           const char *symbol, int32_t side, int64_t now_ms,
                                           int64_t *out_seq, char *out, int32_t capacity) {
  if (session == nullptr) return -1;
  return encode_session_msg(
      session->session.make_status_request(client_order_id ? client_order_id : "",
                                           symbol ? symbol : "", static_cast<Side>(side), now_ms),
      out_seq, out, capacity);
}

int32_t gt_fix_session_on_message(GtFixSession *session, const char *raw, int32_t raw_len,
                                  int64_t now_ms, GtFixAction *out_action, GtReport *out_report,
                                  char *error, int32_t error_capacity) {
  if (session == nullptr || raw == nullptr || raw_len <= 0 || out_action == nullptr) {
    copy_str("invalid FIX session input", error, error_capacity);
    return 0;
  }
  gammatrade::fix::FixMessage msg;
  std::string err;
  if (!gammatrade::fix::FixMessage::parse(std::string_view(raw, static_cast<size_t>(raw_len)), msg,
                                          err)) {
    copy_str(err, error, error_capacity);
    return 0;
  }
  const gammatrade::fix::InboundAction act = session->session.on_message(msg, now_ms);
  *out_action = GtFixAction{};
  copy_fixed(act.msg_type, out_action->msg_type);
  out_action->sequence_gap = act.sequence_gap ? 1 : 0;
  out_action->poss_dup = act.poss_dup ? 1 : 0;
  out_action->rejected = act.rejected ? 1 : 0;
  out_action->comp_id_mismatch = act.comp_id_mismatch ? 1 : 0;
  out_action->session_logon = act.session_logon ? 1 : 0;
  out_action->session_logout = act.session_logout ? 1 : 0;
  out_action->is_status_reply = act.is_status_reply ? 1 : 0;
  out_action->is_pending_replace = act.is_pending_replace ? 1 : 0;
  out_action->is_trade_cancel = act.is_trade_cancel ? 1 : 0;
  out_action->is_unknown_order = act.is_unknown_order ? 1 : 0;
  out_action->has_report = act.report.has_value() ? 1 : 0;
  out_action->expected_seq = act.expected_seq;
  out_action->received_seq = act.received_seq;
  out_action->ref_seq_num = act.ref_seq_num;
  copy_fixed(act.ref_id, out_action->ref_id);
  copy_fixed(act.orig_cl_ord_id, out_action->orig_cl_ord_id);
  copy_fixed(act.venue_order_id, out_action->venue_order_id);
  copy_fixed(act.exec_id, out_action->exec_id);
  copy_fixed(act.exec_type, out_action->exec_type);
  copy_fixed(act.reject_text, out_action->reject_text);

  session->last_replies.clear();
  session->last_replies.reserve(act.replies.size());
  for (const auto &rep : act.replies) {
    session->last_replies.push_back(rep.encode());
  }
  out_action->reply_count = static_cast<int32_t>(session->last_replies.size());
  if (act.report && out_report != nullptr) {
    to_c(*act.report, *out_report);
  }
  return 1;
}

int32_t gt_fix_session_reply(const GtFixSession *session, int32_t index, char *out,
                             int32_t capacity) {
  if (session == nullptr || index < 0 ||
      static_cast<size_t>(index) >= session->last_replies.size()) {
    return -1;
  }
  const std::string &frame = session->last_replies[static_cast<size_t>(index)];
  if (out == nullptr || capacity <= static_cast<int32_t>(frame.size())) {
    return -1;
  }
  std::memcpy(out, frame.data(), frame.size());
  out[frame.size()] = '\0';
  return static_cast<int32_t>(frame.size());
}
