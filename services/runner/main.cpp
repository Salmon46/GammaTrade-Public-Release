// Standalone C++ strategy runner.
//
// Modes:
//   CSV replay:    gammatrade_runner --plugin trend.so:trend --csv bars.csv [--cash 100000]
//   SHM IPC loop:  gammatrade_runner --plugin trend.so:trend --shm-in gt_mkt --shm-out gt_ord
//   SHM pipeline:  gammatrade_runner --plugin trend.so:trend --shm-demo 5000
//   IPC latency:   gammatrade_runner --ipc-bench 50000

#include "gammatrade/c_api.h"
#include "gammatrade/engine.hpp"
#include "gammatrade/ipc/latency.hpp"
#include "gammatrade/ipc/messages.hpp"
#include "gammatrade/ipc/spsc_ring.hpp"

#include <atomic>
#include <cctype>
#include <cmath>
#include <cstring>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <memory>
#include <sstream>
#include <string>
#include <thread>
#include <vector>

namespace {

using gammatrade::ipc::LatencyRecorder;
using gammatrade::ipc::MarketEventKind;
using gammatrade::ipc::ShmMarketEvent;
using gammatrade::ipc::ShmOrderSignal;
using gammatrade::ipc::ShmSpscChannel;

struct CliOptions {
  std::string plugin_spec;
  std::string csv_path;
  std::string shm_in;
  std::string shm_out;
  std::string symbol = "BTC/USD";
  double cash = 100000.0;
  double commission_bps = 5.0;
  double slippage_bps = 2.0;
  int32_t ipc_bench = 0;
  int32_t shm_demo = 0;
  std::vector<std::pair<std::string, double>> params;
};

std::pair<std::string, std::string> split_plugin_spec(const std::string &spec) {
  const size_t pos = spec.rfind(':');
  if (pos != std::string::npos && pos > 1) {
    return {spec.substr(0, pos), spec.substr(pos + 1)};
  }
  return {spec, ""};
}

template <size_t N>
void copy_cstr(char (&dst)[N], const char *src) {
  if (src == nullptr) {
    dst[0] = '\0';
    return;
  }
  const size_t n = std::min(std::strlen(src), N - 1);
  std::memcpy(dst, src, n);
  dst[n] = '\0';
}

int64_t days_from_civil(int64_t y, unsigned m, unsigned d) {
  y -= m <= 2;
  const int64_t era = (y >= 0 ? y : y - 399) / 400;
  const unsigned yoe = static_cast<unsigned>(y - era * 400);
  const unsigned doy = (153 * (m + (m > 2 ? -3 : 9)) + 2) / 5 + d - 1;
  const unsigned doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
  return era * 146097 + static_cast<int64_t>(doe) - 719468;
}

int64_t parse_timestamp_ms(const std::string &raw) {
  std::string s = raw;
  while (!s.empty() && (s.front() == ' ' || s.front() == '\t')) s.erase(s.begin());
  while (!s.empty() && (s.back() == ' ' || s.back() == '\t' || s.back() == '\r')) s.pop_back();
  if (s.empty()) {
    throw std::runtime_error("empty timestamp in CSV");
  }
  // Numeric epoch milliseconds or seconds (strictly full-string numeric match).
  size_t pos = 0;
  bool all_numeric = true;
  for (size_t i = 0; i < s.size(); ++i) {
    const char ch = s[i];
    if (!(std::isdigit(static_cast<unsigned char>(ch)) || ch == '.' || (i == 0 && ch == '-'))) {
      all_numeric = false;
      break;
    }
  }
  if (all_numeric) {
    const double val = std::stod(s, &pos);
    if (pos == s.size() && std::isfinite(val)) {
      return std::abs(val) >= 1e10 ? static_cast<int64_t>(std::llround(val))
                                   : static_cast<int64_t>(std::llround(val * 1000.0));
    }
  }
  // ISO-8601: YYYY-MM-DD[T| HH:MM[:SS[.fff]][Z|+HH:MM|-HH:MM]]
  if (s.size() < 10 || s[4] != '-' || s[7] != '-') {
    throw std::runtime_error("invalid timestamp in CSV: " + s);
  }
  int year = 0, month = 0, day = 0;
  try {
    year = std::stoi(s.substr(0, 4));
    month = std::stoi(s.substr(5, 2));
    day = std::stoi(s.substr(8, 2));
  } catch (...) {
    throw std::runtime_error("invalid ISO date in CSV: " + s);
  }
  if (month < 1 || month > 12 || day < 1 || day > 31) {
    throw std::runtime_error("out-of-range ISO date in CSV: " + s);
  }
  int hour = 0, minute = 0, second = 0, millis = 0;
  int tz_offset_min = 0;
  size_t idx = 10;
  if (idx < s.size() && (s[idx] == 'T' || s[idx] == 't' || s[idx] == ' ')) {
    ++idx;
    if (idx + 5 > s.size() || s[idx + 2] != ':') {
      throw std::runtime_error("invalid ISO time in CSV: " + s);
    }
    hour = std::stoi(s.substr(idx, 2));
    minute = std::stoi(s.substr(idx + 3, 2));
    idx += 5;
    if (idx < s.size() && s[idx] == ':') {
      ++idx;
      if (idx + 2 > s.size()) {
        throw std::runtime_error("invalid ISO seconds in CSV: " + s);
      }
      second = std::stoi(s.substr(idx, 2));
      idx += 2;
      if (idx < s.size() && s[idx] == '.') {
        ++idx;
        int scale = 100;
        while (idx < s.size() && std::isdigit(static_cast<unsigned char>(s[idx]))) {
          if (scale > 0) {
            millis += (s[idx] - '0') * scale;
            scale /= 10;
          }
          ++idx;
        }
      }
    }
    if (idx < s.size()) {
      if (s[idx] == 'Z' || s[idx] == 'z') {
        ++idx;
      } else if (s[idx] == '+' || s[idx] == '-') {
        const int sign = (s[idx] == '+') ? 1 : -1;
        ++idx;
        if (idx + 2 > s.size()) {
          throw std::runtime_error("invalid ISO timezone offset in CSV: " + s);
        }
        const int tzh = std::stoi(s.substr(idx, 2));
        idx += 2;
        if (idx < s.size() && s[idx] == ':') ++idx;
        int tzm = 0;
        if (idx + 2 <= s.size() && std::isdigit(static_cast<unsigned char>(s[idx]))) {
          tzm = std::stoi(s.substr(idx, 2));
          idx += 2;
        }
        tz_offset_min = sign * (tzh * 60 + tzm);
      }
    }
  }
  if (idx != s.size()) {
    throw std::runtime_error("unexpected trailing characters in timestamp: " + s);
  }
  const int64_t days = days_from_civil(year, static_cast<unsigned>(month), static_cast<unsigned>(day));
  const int64_t total_sec = days * 86400LL + hour * 3600LL + minute * 60LL + second - tz_offset_min * 60LL;
  return total_sec * 1000LL + millis;
}

std::vector<GtBar> load_csv_bars(const std::string &path, const std::string &default_symbol) {
  std::ifstream in(path);
  if (!in) {
    throw std::runtime_error("cannot open CSV file: " + path);
  }
  std::string header;
  if (!std::getline(in, header)) {
    return {};
  }
  std::vector<std::string> cols;
  {
    std::stringstream ss(header);
    std::string col;
    while (std::getline(ss, col, ',')) {
      while (!col.empty() && (col.back() == '\r' || col.back() == ' ')) col.pop_back();
      cols.push_back(col);
    }
  }
  auto find_col = [&](const std::vector<std::string> &names) -> int {
    for (size_t i = 0; i < cols.size(); ++i) {
      for (const auto &n : names) {
        if (cols[i] == n) return static_cast<int>(i);
      }
    }
    return -1;
  };
  const int c_ts = find_col({"timestamp_ms", "timestamp", "datetime", "date", "time"});
  const int c_sym = find_col({"symbol"});
  const int c_o = find_col({"open"});
  const int c_h = find_col({"high"});
  const int c_l = find_col({"low"});
  const int c_c = find_col({"close"});
  const int c_v = find_col({"volume"});
  if (c_c < 0) {
    throw std::runtime_error("CSV must contain a 'close' column");
  }

  std::vector<GtBar> bars;
  std::string line;
  int64_t synthetic_ts = 1700000000000LL;
  while (std::getline(in, line)) {
    if (line.empty()) continue;
    std::vector<std::string> cells;
    std::stringstream ss(line);
    std::string cell;
    while (std::getline(ss, cell, ',')) {
      while (!cell.empty() && (cell.back() == '\r' || cell.back() == ' ')) cell.pop_back();
      cells.push_back(cell);
    }
    if (static_cast<int>(cells.size()) <= c_c) continue;
    GtBar b{};
    const std::string sym = (c_sym >= 0 && c_sym < static_cast<int>(cells.size()) && !cells[c_sym].empty())
                                ? cells[c_sym]
                                : default_symbol;
    copy_cstr(b.symbol, sym.c_str());
    b.close = std::stod(cells[c_c]);
    b.open = (c_o >= 0 && c_o < static_cast<int>(cells.size())) ? std::stod(cells[c_o]) : b.close;
    b.high = (c_h >= 0 && c_h < static_cast<int>(cells.size())) ? std::stod(cells[c_h]) : b.close;
    b.low = (c_l >= 0 && c_l < static_cast<int>(cells.size())) ? std::stod(cells[c_l]) : b.close;
    b.volume = (c_v >= 0 && c_v < static_cast<int>(cells.size())) ? std::stod(cells[c_v]) : 1000.0;
    if (c_ts >= 0 && c_ts < static_cast<int>(cells.size())) {
      b.timestamp_ms = parse_timestamp_ms(cells[c_ts]);
    } else {
      b.timestamp_ms = synthetic_ts;
    }
    synthetic_ts += 3600000LL;
    bars.push_back(b);
  }
  return bars;
}

int run_ipc_bench(int32_t messages) {
  GtLatencyStats inproc{}, spsc{};
  gt_benchmark_ipc(messages, &inproc, &spsc);
  std::cout << std::fixed << std::setprecision(1)
            << "{\n"
            << "  \"messages\": " << messages << ",\n"
            << "  \"in_process_ns\": {\"p50\": " << inproc.p50_ns << ", \"p95\": " << inproc.p95_ns
            << ", \"p99\": " << inproc.p99_ns << ", \"p999\": " << inproc.p999_ns << "},\n"
            << "  \"lock_free_spsc_ns\": {\"p50\": " << spsc.p50_ns << ", \"p95\": " << spsc.p95_ns
            << ", \"p99\": " << spsc.p99_ns << ", \"p999\": " << spsc.p999_ns << "}\n"
            << "}\n";
  return 0;
}

struct LiveShmContext {
  GtEngine *engine = nullptr;
  const GtStrategy *strategy = nullptr;
  ShmSpscChannel<ShmOrderSignal, 4096> *out_chan = nullptr;
  GtHost host{};
  int64_t now_ms = 0;
  int64_t current_ingest_ns = 0;
  uint64_t order_seq = 0;
  uint64_t signals_emitted = 0;
  LatencyRecorder tick_to_order_ns;
  std::string error;

  LiveShmContext(GtEngine *e, const GtStrategy *s, ShmSpscChannel<ShmOrderSignal, 4096> *out)
      : engine(e), strategy(s), out_chan(out), tick_to_order_ns(4096) {
    host.context = this;
    host.submit = [](void *ctx, const GtOrder *order, GtReport *out_rep) {
      auto &self = *static_cast<LiveShmContext *>(ctx);
      GtOrder req = *order;
      if (req.client_order_id[0] == '\0') {
        const std::string cid = "shm-" + std::to_string(++self.order_seq);
        copy_cstr(req.client_order_id, cid.c_str());
      }
      req.created_ms = self.now_ms;
      gt_engine_submit(self.engine, &req, out_rep);
      const int64_t emit_ns = LatencyRecorder::now_ns();
      if (self.current_ingest_ns > 0) {
        self.tick_to_order_ns.record(emit_ns - self.current_ingest_ns);
      }
      if (self.out_chan != nullptr) {
        ShmOrderSignal sig{};
        sig.kind = 1;
        sig.side = req.side;
        sig.order_type = req.type;
        sig.status = out_rep->status;
        sig.ingest_ns = self.current_ingest_ns;
        sig.emit_ns = emit_ns;
        sig.order_id = out_rep->order_id;
        copy_cstr(sig.client_order_id, out_rep->client_order_id);
        copy_cstr(sig.symbol, out_rep->symbol);
        sig.quantity = out_rep->quantity;
        sig.limit_price = req.limit_price;
        sig.fill_price = out_rep->last_price > 0.0 ? out_rep->last_price : out_rep->average_price;
        while (!self.out_chan->try_push(sig)) {
        }
        ++self.signals_emitted;
      }
      if (self.strategy->on_order != nullptr) {
        self.strategy->on_order(self.strategy->self, &self.host, out_rep);
      }
    };
    host.cancel = [](void *ctx, const char *cid) -> int32_t {
      auto &self = *static_cast<LiveShmContext *>(ctx);
      GtReport rep{};
      return gt_engine_cancel(self.engine, cid, &rep);
    };
    host.amend = [](void *ctx, const char *cid, double qty, double lim, double stp,
                    GtReport *rep) -> int32_t {
      auto &self = *static_cast<LiveShmContext *>(ctx);
      return gt_engine_amend(self.engine, cid, qty, lim, stp, 0, rep);
    };
    host.set_exits = [](void *ctx, const char *sym, double sl, double tp, double tr) -> int32_t {
      return gt_engine_set_exits(static_cast<LiveShmContext *>(ctx)->engine, sym, sl, tp, tr);
    };
    host.position = [](void *ctx, const char *sym, GtPosition *out) {
      gt_engine_position(static_cast<LiveShmContext *>(ctx)->engine, sym, out);
    };
    host.account = [](void *ctx, GtSnapshot *out) {
      gt_engine_snapshot(static_cast<LiveShmContext *>(ctx)->engine, out);
    };
    host.last_price = [](void *ctx, const char *sym) {
      return gt_engine_last_price(static_cast<LiveShmContext *>(ctx)->engine, sym);
    };
    host.is_closing = [](void *ctx, const char *sym) -> int32_t {
      return gt_engine_is_closing(static_cast<LiveShmContext *>(ctx)->engine, sym);
    };
    host.fail = [](void *ctx, const char *msg) {
      auto &self = *static_cast<LiveShmContext *>(ctx);
      if (self.error.empty()) {
        self.error = msg ? msg : "strategy failure";
      }
    };
  }
};

struct LoadedPlugin {
  const GtPluginInfo *info = nullptr;
  GtStrategy strategy{};
};

LoadedPlugin load_strategy_plugin(const CliOptions &opt) {
  const auto [lib_path, wanted_name] = split_plugin_spec(opt.plugin_spec);
  char err[400] = {};
  const GtLibrary *lib = gt_library_open(lib_path.c_str(), err, sizeof(err));
  if (lib == nullptr) {
    throw std::runtime_error(std::string("loading library: ") + err);
  }
  const GtPluginInfo *chosen = nullptr;
  const int32_t count = gt_library_size(lib);
  for (int32_t i = 0; i < count; ++i) {
    const GtPluginInfo *p = gt_library_plugin(lib, i);
    if (p->kind == GT_STRATEGY && (wanted_name.empty() || wanted_name == p->name)) {
      chosen = p;
      break;
    }
  }
  if (chosen == nullptr) {
    throw std::runtime_error("strategy plugin not found in " + lib_path);
  }
  std::vector<GtParam> c_params;
  for (const auto &[k, v] : opt.params) {
    c_params.push_back({k.c_str(), v});
  }
  GtStrategy strategy{};
  if (!chosen->create(c_params.data(), static_cast<int32_t>(c_params.size()), &strategy, err,
                      sizeof(err))) {
    throw std::runtime_error(std::string("instantiating strategy: ") + err);
  }
  return {chosen, strategy};
}

int run_shm_loop(const CliOptions &opt, ShmSpscChannel<ShmMarketEvent, 4096> &in_chan,
                 ShmSpscChannel<ShmOrderSignal, 4096> &out_chan) {
  LoadedPlugin loaded = load_strategy_plugin(opt);
  GtEngineConfig ec{};
  ec.initial_cash = opt.cash;
  ec.commission_bps = opt.commission_bps;
  ec.slippage_bps = opt.slippage_bps;
  ec.cost_factor = 1.0;
  GtRiskConfig rc{};
  rc.max_leverage = 1.0;

  GtEngine *engine = gt_engine_create(&ec, &rc);
  LiveShmContext ctx(engine, &loaded.strategy, &out_chan);
  if (loaded.strategy.on_start != nullptr) {
    loaded.strategy.on_start(loaded.strategy.self, &ctx.host);
  }

  uint64_t events_processed = 0;
  LatencyRecorder ingest_to_done(4096);
  std::vector<GtReport> rep_buf(64);
  ShmMarketEvent ev{};
  const int64_t wall_start = LatencyRecorder::now_ns();

  while (ctx.error.empty()) {
    if (!in_chan.try_pop(ev)) {
      std::this_thread::yield();
      continue;
    }
    if (ev.kind == static_cast<int32_t>(MarketEventKind::SHUTDOWN)) {
      break;
    }
    const int64_t pop_ns = LatencyRecorder::now_ns();
    ctx.current_ingest_ns = pop_ns;
    ctx.now_ms = ev.timestamp_ms;

    if (ev.kind == static_cast<int32_t>(MarketEventKind::BAR)) {
      GtBar bar{};
      copy_cstr(bar.symbol, ev.symbol);
      bar.open = ev.open;
      bar.high = ev.high;
      bar.low = ev.low;
      bar.close = ev.close;
      bar.volume = ev.volume;
      bar.timestamp_ms = ev.timestamp_ms;
      const int32_t waiting = gt_engine_on_bars(engine, &bar, 1);
      if (waiting > 0) {
        if (static_cast<int32_t>(rep_buf.size()) < waiting) {
          rep_buf.resize(static_cast<size_t>(waiting));
        }
        const int32_t taken = gt_engine_take_reports(engine, rep_buf.data(), waiting);
        for (int32_t i = 0; i < taken; ++i) {
          if (loaded.strategy.on_order != nullptr) {
            loaded.strategy.on_order(loaded.strategy.self, &ctx.host, &rep_buf[i]);
          }
        }
      }
      if (loaded.strategy.warm_up != nullptr) {
        loaded.strategy.warm_up(loaded.strategy.self, &bar);
      }
      if (loaded.strategy.on_bar != nullptr) {
        loaded.strategy.on_bar(loaded.strategy.self, &ctx.host, &bar);
      }
    } else if (ev.kind == static_cast<int32_t>(MarketEventKind::TICK)) {
      const int32_t waiting =
          gt_engine_on_tick(engine, ev.symbol, ev.close, ev.bid, ev.ask, ev.timestamp_ms);
      if (waiting > 0) {
        if (static_cast<int32_t>(rep_buf.size()) < waiting) {
          rep_buf.resize(static_cast<size_t>(waiting));
        }
        const int32_t taken = gt_engine_take_reports(engine, rep_buf.data(), waiting);
        for (int32_t i = 0; i < taken; ++i) {
          if (loaded.strategy.on_order != nullptr) {
            loaded.strategy.on_order(loaded.strategy.self, &ctx.host, &rep_buf[i]);
          }
        }
      }
      if (loaded.strategy.on_tick != nullptr) {
        loaded.strategy.on_tick(loaded.strategy.self, &ctx.host, ev.symbol, ev.close, ev.bid,
                                ev.ask, ev.timestamp_ms);
      }
    }
    ingest_to_done.record(LatencyRecorder::now_ns() - ctx.current_ingest_ns);
    ++events_processed;
  }

  ShmOrderSignal stop_sig{};
  stop_sig.kind = static_cast<int32_t>(MarketEventKind::SHUTDOWN);
  while (!out_chan.try_push(stop_sig)) {
  }

  const int64_t wall_ns = LatencyRecorder::now_ns() - wall_start;
  GtSnapshot snap{};
  gt_engine_snapshot(engine, &snap);
  loaded.strategy.destroy(loaded.strategy.self);
  gt_engine_destroy(engine);

  const auto bar_lat = ingest_to_done.summarize();
  const auto ord_lat = ctx.tick_to_order_ns.summarize();
  std::cout << std::fixed << std::setprecision(2)
            << "{\n"
            << "  \"runtime\": \"standalone_cpp_shm\",\n"
            << "  \"strategy\": \"" << loaded.info->name << "\",\n"
            << "  \"events_processed\": " << events_processed << ",\n"
            << "  \"orders\": " << snap.orders << ",\n"
            << "  \"fills\": " << snap.fills << ",\n"
            << "  \"signals_emitted\": " << ctx.signals_emitted << ",\n"
            << "  \"final_equity\": " << snap.equity << ",\n"
            << "  \"elapsed_ms\": " << (static_cast<double>(wall_ns) / 1e6) << ",\n"
            << "  \"event_latency_ns\": {\"p50\": " << bar_lat.p50_ns << ", \"p99\": "
            << bar_lat.p99_ns << ", \"p999\": " << bar_lat.p999_ns << "},\n"
            << "  \"tick_to_order_ns\": {\"p50\": " << ord_lat.p50_ns << ", \"p99\": "
            << ord_lat.p99_ns << ", \"p999\": " << ord_lat.p999_ns << ", \"samples\": "
            << ord_lat.samples << "}\n"
            << "}\n";
  return ctx.error.empty() ? 0 : 1;
}

int run_shm_demo(const CliOptions &opt) {
  const std::string tag = std::to_string(LatencyRecorder::now_ns() & 0xFFFFFF);
  const std::string in_name = "gt_demo_in_" + tag;
  const std::string out_name = "gt_demo_out_" + tag;
  ShmSpscChannel<ShmMarketEvent, 4096> in_chan(in_name, true);
  ShmSpscChannel<ShmOrderSignal, 4096> out_chan(out_name, true);

  std::thread sink([&]() {
    ShmOrderSignal sig{};
    while (true) {
      if (out_chan.try_pop(sig)) {
        if (sig.kind == static_cast<int32_t>(MarketEventKind::SHUTDOWN)) {
          break;
        }
      } else {
        std::this_thread::yield();
      }
    }
  });

  std::thread producer([&]() {
    double price = 100.0;
    int64_t ts = 1700000000000LL;
    for (int32_t i = 0; i < opt.shm_demo; ++i) {
      price *= std::exp(0.00008 + 0.003 * std::sin(static_cast<double>(i) * 0.025));
      ShmMarketEvent ev{};
      ev.kind = static_cast<int32_t>(MarketEventKind::BAR);
      ev.timestamp_ms = ts;
      copy_cstr(ev.symbol, opt.symbol.c_str());
      ev.open = price;
      ev.high = price * 1.003;
      ev.low = price * 0.997;
      ev.close = price * (1.0 + 0.0005 * std::cos(static_cast<double>(i) * 0.05));
      ev.volume = 1000.0;
      ev.send_ns = LatencyRecorder::now_ns();
      while (!in_chan.try_push(ev)) {
        std::this_thread::yield();
      }
      ts += 3600000LL;
    }
    ShmMarketEvent stop{};
    stop.kind = static_cast<int32_t>(MarketEventKind::SHUTDOWN);
    while (!in_chan.try_push(stop)) {
      std::this_thread::yield();
    }
  });

  const int rc = run_shm_loop(opt, in_chan, out_chan);
  producer.join();
  sink.join();
  return rc;
}

}  // namespace

int main(int argc, char **argv) {
  CliOptions opt;
  for (int i = 1; i < argc; ++i) {
    const std::string arg = argv[i];
    auto next = [&]() -> std::string {
      if (i + 1 >= argc) throw std::invalid_argument("missing value for " + arg);
      return argv[++i];
    };
    try {
      if (arg == "--plugin") opt.plugin_spec = next();
      else if (arg == "--csv") opt.csv_path = next();
      else if (arg == "--shm-in") opt.shm_in = next();
      else if (arg == "--shm-out") opt.shm_out = next();
      else if (arg == "--shm-demo") opt.shm_demo = std::stoi(next());
      else if (arg == "--symbol") opt.symbol = next();
      else if (arg == "--cash") opt.cash = std::stod(next());
      else if (arg == "--commission-bps") opt.commission_bps = std::stod(next());
      else if (arg == "--slippage-bps") opt.slippage_bps = std::stod(next());
      else if (arg == "--ipc-bench") opt.ipc_bench = std::stoi(next());
      else if (arg == "--param") {
        const std::string kv = next();
        const size_t eq = kv.find('=');
        if (eq == std::string::npos) throw std::invalid_argument("expected key=value for --param");
        opt.params.emplace_back(kv.substr(0, eq), std::stod(kv.substr(eq + 1)));
      } else {
        throw std::invalid_argument("unknown argument: " + arg);
      }
    } catch (const std::exception &e) {
      std::cerr << "Error: " << e.what() << "\n";
      return 1;
    }
  }

  try {
    if (opt.ipc_bench > 0) {
      return run_ipc_bench(opt.ipc_bench);
    }
    if (opt.shm_demo > 0 && !opt.plugin_spec.empty()) {
      return run_shm_demo(opt);
    }
    if (!opt.shm_in.empty() && !opt.shm_out.empty() && !opt.plugin_spec.empty()) {
      ShmSpscChannel<ShmMarketEvent, 4096> in_chan(opt.shm_in, false);
      ShmSpscChannel<ShmOrderSignal, 4096> out_chan(opt.shm_out, false);
      return run_shm_loop(opt, in_chan, out_chan);
    }
    if (opt.plugin_spec.empty() || opt.csv_path.empty()) {
      std::cerr << "Usage:\n"
                << "  gammatrade_runner --plugin <lib[:name]> --csv <bars.csv> [--cash N] [--param k=v]\n"
                << "  gammatrade_runner --plugin <lib[:name]> --shm-in <chan> --shm-out <chan>\n"
                << "  gammatrade_runner --plugin <lib[:name]> --shm-demo <bars>\n"
                << "  gammatrade_runner --ipc-bench <messages>\n";
      return 1;
    }

    LoadedPlugin loaded = load_strategy_plugin(opt);
    const std::vector<GtBar> bars = load_csv_bars(opt.csv_path, opt.symbol);
    if (bars.empty()) {
      loaded.strategy.destroy(loaded.strategy.self);
      std::cerr << "Error: no bars loaded from " << opt.csv_path << "\n";
      return 1;
    }

    GtEngineConfig ec{};
    ec.initial_cash = opt.cash;
    ec.commission_bps = opt.commission_bps;
    ec.slippage_bps = opt.slippage_bps;
    ec.cost_factor = 1.0;
    GtRiskConfig rc{};
    rc.max_leverage = 1.0;

    GtEngine *engine = gt_engine_create(&ec, &rc);
    std::vector<double> equity(bars.size(), 0.0);
    std::vector<uint8_t> exposed(bars.size(), 0);
    char err[400] = {};

    const int64_t t0 = LatencyRecorder::now_ns();
    const int32_t steps = gt_backtest(engine, &loaded.strategy, bars.data(),
                                      static_cast<int32_t>(bars.size()), 0, nullptr, 0,
                                      equity.data(), exposed.data(), err, sizeof(err));
    const int64_t elapsed_ns = LatencyRecorder::now_ns() - t0;
    loaded.strategy.destroy(loaded.strategy.self);

    if (steps < 0) {
      gt_engine_destroy(engine);
      std::cerr << "Backtest error: " << err << "\n";
      return 1;
    }

    GtSnapshot snap{};
    gt_engine_snapshot(engine, &snap);
    const double ret_pct = 100.0 * (snap.equity / opt.cash - 1.0);
    const double ns_per_bar = static_cast<double>(elapsed_ns) / static_cast<double>(bars.size());

    std::cout << std::fixed << std::setprecision(4)
              << "{\n"
              << "  \"runtime\": \"standalone_cpp\",\n"
              << "  \"strategy\": \"" << loaded.info->name << "\",\n"
              << "  \"bars\": " << bars.size() << ",\n"
              << "  \"orders\": " << snap.orders << ",\n"
              << "  \"fills\": " << snap.fills << ",\n"
              << "  \"final_equity\": " << snap.equity << ",\n"
              << "  \"return_pct\": " << ret_pct << ",\n"
              << "  \"max_drawdown_pct\": " << (100.0 * snap.max_drawdown) << ",\n"
              << "  \"elapsed_ms\": " << (static_cast<double>(elapsed_ns) / 1e6) << ",\n"
              << "  \"ns_per_bar\": " << ns_per_bar << "\n"
              << "}\n";

    gt_engine_destroy(engine);
    return 0;
  } catch (const std::exception &e) {
    std::cerr << "Error: " << e.what() << "\n";
    return 1;
  }
}
