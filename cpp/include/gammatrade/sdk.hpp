#pragma once

// Header-only C++ SDK for writing strategies, risk rules, and execution models.
// Build a plugin with `gammatrade build my_strategy.cpp` and compare it against
// a Python version with `gammatrade parity`.

#include "gammatrade/plugin.h"

#include <algorithm>
#include <atomic>
#include <cmath>
#include <cstdio>
#include <cstring>
#include <deque>
#include <initializer_list>
#include <limits>
#include <map>
#include <optional>
#include <stdexcept>
#include <string>
#include <string_view>
#include <utility>
#include <vector>

namespace gammatrade::sdk {

enum class Side : int32_t { BUY = 1, SELL = 2 };
enum class OrderType : int32_t { MARKET = 0, LIMIT = 1, STOP = 2, STOP_LIMIT = 3 };

class Params {
public:
  Params() = default;
  Params(std::initializer_list<std::pair<std::string, double>> values) : values_(values) {}

  double get(const std::string &name) const {
    for (const auto &[key, value] : values_) {
      if (key == name) {
        return value;
      }
    }
    throw std::invalid_argument("unknown parameter: " + name);
  }
  int whole(const std::string &name) const { return static_cast<int>(std::lround(get(name))); }

  void set(const std::string &name, double value) {
    for (auto &[key, current] : values_) {
      if (key == name) {
        current = value;
        return;
      }
    }
    throw std::invalid_argument("unknown parameter: " + name);
  }
  const std::vector<std::pair<std::string, double>> &all() const { return values_; }

private:
  std::vector<std::pair<std::string, double>> values_;
};

// Data other than prices, as Strategy::on_data gets it
class DataEvent {
public:
  explicit DataEvent(const GtDataEvent &raw) : raw_(raw) {}

  std::string_view source() const { return raw_.source ? std::string_view(raw_.source) : ""; }
  int64_t timestamp_ms() const { return raw_.timestamp_ms; }

  bool has(std::string_view key) const {
    for (int32_t i = 0; i < raw_.field_count; ++i) {
      if (raw_.fields[i].key != nullptr && key == raw_.fields[i].key) {
        return true;
      }
    }
    return false;
  }

  double get(std::string_view key, double fallback = 0.0) const {
    for (int32_t i = 0; i < raw_.field_count; ++i) {
      if (raw_.fields[i].key != nullptr && key == raw_.fields[i].key &&
          raw_.fields[i].text == nullptr) {
        return raw_.fields[i].value;
      }
    }
    return fallback;
  }

  std::string_view text(std::string_view key, std::string_view fallback = "") const {
    for (int32_t i = 0; i < raw_.field_count; ++i) {
      if (raw_.fields[i].key != nullptr && key == raw_.fields[i].key &&
          raw_.fields[i].text != nullptr) {
        return raw_.fields[i].text;
      }
    }
    return fallback;
  }

private:
  const GtDataEvent &raw_;
};

// The order book, as Strategy::on_book gets it
class OrderBookView {
public:
  explicit OrderBookView(const GtOrderBook &raw) : raw_(raw) {}

  std::string_view symbol() const { return raw_.symbol; }
  int64_t timestamp_ms() const { return raw_.timestamp_ms; }
  uint64_t sequence() const { return raw_.sequence; }
  int32_t bid_count() const { return raw_.bid_count; }
  int32_t ask_count() const { return raw_.ask_count; }
  const GtBookLevel &bid(int32_t level) const { return raw_.bids[level]; }
  const GtBookLevel &ask(int32_t level) const { return raw_.asks[level]; }

  double best_bid() const { return raw_.bid_count > 0 ? raw_.bids[0].price : 0.0; }
  double best_ask() const { return raw_.ask_count > 0 ? raw_.asks[0].price : 0.0; }
  double mid_price() const {
    if (raw_.bid_count > 0 && raw_.ask_count > 0) {
      return 0.5 * (raw_.bids[0].price + raw_.asks[0].price);
    }
    return raw_.bid_count > 0 ? raw_.bids[0].price : best_ask();
  }
  double spread_bps() const {
    const double mid = mid_price();
    return (mid > 0.0 && raw_.bid_count > 0 && raw_.ask_count > 0)
               ? 10000.0 * (raw_.asks[0].price - raw_.bids[0].price) / mid
               : 0.0;
  }
  double imbalance(int32_t depth = 5) const {
    double b = 0.0, a = 0.0;
    for (int32_t i = 0; i < std::min(depth, raw_.bid_count); ++i) b += raw_.bids[i].quantity;
    for (int32_t i = 0; i < std::min(depth, raw_.ask_count); ++i) a += raw_.asks[i].quantity;
    return (b + a) > 0.0 ? (b - a) / (b + a) : 0.0;
  }

private:
  const GtOrderBook &raw_;
};

class RiskRule {
public:
  virtual ~RiskRule() = default;
  static Params defaults() { return {}; }
  // Return an empty string to allow the order, or a rejection reason to block it.
  // Only invoked for position-opening or position-increasing orders.
  virtual std::string check(const GtOrder &order, double price, const GtAccount &account) = 0;
  // Called only after every limit and rule approves the order. Keep stateful updates here.
  virtual void on_approved(const GtOrder &, double, const GtAccount &) {}
};

class ExecutionModel {
public:
  virtual ~ExecutionModel() = default;
  static Params defaults() { return {}; }
  virtual double commission(const GtTrade &trade) = 0;
  // Slippage-adjusted fill price for market and stop orders.
  virtual double fill_price(const GtTrade &trade) { return trade.price; }
  // Fill quantity available on this bar/tick (supports partial-fill simulation).
  virtual double fill_quantity(const GtTrade &trade) { return trade.quantity; }
};

struct Exits {
  double stop_loss = 0.0;
  double take_profit = 0.0;
  double trailing_stop = 0.0;  // fraction, e.g. 0.02 = 2% trailing stop
};

class Strategy {
public:
  virtual ~Strategy() = default;
  static Params defaults() { return {}; }

  virtual void on_start() {}
  // Called for every bar prior to on_bar, as well as historical warm-up bars.
  virtual void update(const GtBar &) {}
  virtual void on_bar(const GtBar &bar) = 0;
  virtual void on_tick(const std::string &, double /*price*/, double /*bid*/, double /*ask*/,
                       int64_t /*timestamp_ms*/) {}
  virtual void on_order(const GtReport &) {}
  virtual void on_data(const DataEvent &) {}
  virtual void on_book(const OrderBookView &) {}

protected:
  GtReport buy(const std::string &symbol, double quantity, const Exits &exits = {}) {
    return send(symbol, Side::BUY, quantity, OrderType::MARKET, 0.0, 0.0, exits);
  }
  GtReport sell(const std::string &symbol, double quantity, const Exits &exits = {}) {
    return send(symbol, Side::SELL, quantity, OrderType::MARKET, 0.0, 0.0, exits);
  }
  GtReport send(const std::string &symbol, Side side, double quantity, OrderType type,
                double limit_price, double stop_price, const Exits &exits = {},
                bool reduce_only = false, bool post_only = false) {
    GtOrder order{};
    copy(order.symbol, symbol);
    order.side = static_cast<int32_t>(side);
    order.type = static_cast<int32_t>(type);
    order.time_in_force = 1;  // GTC
    order.quantity = quantity;
    order.limit_price = limit_price;
    order.stop_price = stop_price;
    order.reduce_only = reduce_only;
    order.post_only = post_only;
    order.exit_stop_loss = exits.stop_loss;
    order.exit_take_profit = exits.take_profit;
    order.exit_trailing_pct = exits.trailing_stop;
    GtReport report{};
    host().submit(host().context, &order, &report);
    return report;
  }
  void close(const std::string &symbol) {
    const double held = position(symbol).quantity;
    if (held == 0.0 ||
        (host().is_closing != nullptr && host().is_closing(host().context, symbol.c_str()) != 0)) {
      return;
    }
    send(symbol, held > 0.0 ? Side::SELL : Side::BUY, std::abs(held), OrderType::MARKET, 0.0, 0.0,
         {}, true);
  }
  bool cancel(const std::string &client_order_id) {
    return host().cancel(host().context, client_order_id.c_str()) != 0;
  }
  GtReport amend(const std::string &client_order_id, double new_quantity = 0.0,
                 double new_limit_price = 0.0, double new_stop_price = 0.0) {
    GtReport report{};
    if (host().amend != nullptr) {
      host().amend(host().context, client_order_id.c_str(), new_quantity, new_limit_price,
                   new_stop_price, &report);
    }
    return report;
  }
  bool set_exits(const std::string &symbol, const Exits &exits) {
    return host().set_exits(host().context, symbol.c_str(), exits.stop_loss, exits.take_profit,
                            exits.trailing_stop) != 0;
  }
  GtPosition position(const std::string &symbol) const {
    GtPosition out{};
    host().position(host().context, symbol.c_str(), &out);
    return out;
  }
  GtSnapshot account() const {
    GtSnapshot out{};
    host().account(host().context, &out);
    return out;
  }
  double last_price(const std::string &symbol) const {
    return host().last_price(host().context, symbol.c_str());
  }
  // Position quantity corresponding to `fraction` of current equity (matches Python Strategy.size).
  double size(const std::string &symbol, double fraction) const {
    const double price = last_price(symbol);
    if (price <= 0.0) {
      return 0.0;
    }
    const double capped = std::min(fraction, 0.998 * std::max(1.0, fraction));
    return std::max(0.0, account().equity * capped / price);
  }
  // Quantity that loses a fraction `risk` of the equity if the price reaches `stop_loss`
  double size_by_risk(const std::string &symbol, double stop_loss, double risk = 0.01) const {
    const double price = last_price(symbol);
    const double distance = std::abs(price - stop_loss);
    if (price <= 0.0 || distance <= 0.0) {
      return 0.0;
    }
    const GtSnapshot snap = account();
    const double free = std::max(0.0, 0.998 * snap.equity - snap.committed);
    return std::min(snap.equity * risk / distance, free / price);
  }

private:
  template <typename>
  friend struct StrategyCalls;

  template <size_t N>
  static void copy(char (&out)[N], const std::string &text) {
    const size_t size = std::min(text.size(), N - 1);
    std::memcpy(out, text.data(), size);
    out[size] = '\0';
  }
  const GtHost &host() const {
    if (host_ == nullptr) {
      throw std::logic_error("host operations are only valid inside strategy callbacks");
    }
    return *host_;
  }
  const GtHost *host_ = nullptr;
  std::string warm_up_error_;
};

/* Indicators, with the same results as gammatrade/indicators.py */

namespace detail {

class Window {
public:
  explicit Window(int period) : period_(checked(period)) {}

  bool push(double value) {
    values_.push_back(value);
    if (values_.size() > period_) {
      values_.pop_front();
    }
    return values_.size() == period_;
  }

  bool full() const { return values_.size() == period_; }
  // Neumaier sum so results match math.fsum in Python
  template <typename F>
  double total(F term) const {
    double sum = 0.0, lost = 0.0;
    for (double v : values_) {
      const double x = term(v);
      const double t = sum + x;
      lost += std::abs(sum) >= std::abs(x) ? (sum - t) + x : (x - t) + sum;
      sum = t;
    }
    return sum + lost;
  }
  double mean() const {
    return total([](double v) { return v; }) / static_cast<double>(values_.size());
  }
  double deviation() const {
    const double m = mean();
    return std::sqrt(total([m](double v) { return (v - m) * (v - m); }) /
                     static_cast<double>(values_.size()));
  }
  double front() const { return values_.front(); }
  double max() const { return *std::max_element(values_.begin(), values_.end()); }
  double min() const { return *std::min_element(values_.begin(), values_.end()); }

private:
  static size_t checked(int period) {
    if (period < 1) {
      throw std::invalid_argument("indicator period must be >= 1");
    }
    return static_cast<size_t>(period);
  }
  size_t period_;
  std::deque<double> values_;
};

class Smoothed {
public:
  Smoothed(int period, double alpha) : start_(period), alpha_(alpha) {}

  std::optional<double> push(double value) {
    if (current_) {
      *current_ += alpha_ * (value - *current_);
    } else if (start_.push(value)) {
      current_ = start_.mean();
    }
    return current_;
  }

private:
  Window start_;
  double alpha_;
  std::optional<double> current_;
};

}  // namespace detail

class ScalarIndicator {
public:
  bool ready() const { return current_.has_value(); }
  std::optional<double> value() const { return current_; }
  std::optional<double> previous() const { return previous_; }

protected:
  void record(std::optional<double> next) {
    if (next) {
      previous_ = current_;
      current_ = next;
    }
  }
  std::optional<double> previous_;
  std::optional<double> current_;
};

class SMA : public ScalarIndicator {
public:
  explicit SMA(int period) : window_(period) {}
  void update(double price) {
    if (window_.push(price)) {
      record(window_.mean());
    }
  }

private:
  detail::Window window_;
};

class EMA : public ScalarIndicator {
public:
  explicit EMA(int period) : smoothed_(period, 2.0 / (period + 1.0)) {}
  void update(double price) { record(smoothed_.push(price)); }

private:
  detail::Smoothed smoothed_;
};

class StdDev : public ScalarIndicator {
public:
  explicit StdDev(int period) : window_(period) {}
  void update(double price) {
    if (window_.push(price)) {
      record(window_.deviation());
    }
  }

private:
  detail::Window window_;
};

class RSI : public ScalarIndicator {
public:
  explicit RSI(int period = 14)
      : gain_(period, 1.0 / period), loss_(period, 1.0 / period) {}
  void update(double price) {
    if (!last_) {
      last_ = price;
      return;
    }
    const double delta = price - *last_;
    last_ = price;
    const auto g = gain_.push(delta > 0.0 ? delta : 0.0);
    const auto l = loss_.push(delta < 0.0 ? -delta : 0.0);
    if (g && l) {
      const double denom = *g + *l;
      record(denom > 0.0 ? 100.0 * (*g) / denom : 50.0);
    }
  }

private:
  detail::Smoothed gain_;
  detail::Smoothed loss_;
  std::optional<double> last_;
};

class ATR : public ScalarIndicator {
public:
  explicit ATR(int period = 14) : smoothed_(period, 1.0 / period) {}
  void update(const GtBar &bar) {
    if (!prev_close_) {
      prev_close_ = bar.close;
      return;
    }
    const double tr = std::max(bar.high, *prev_close_) - std::min(bar.low, *prev_close_);
    prev_close_ = bar.close;
    record(smoothed_.push(tr));
  }

private:
  detail::Smoothed smoothed_;
  std::optional<double> prev_close_;
};

class ROC : public ScalarIndicator {
public:
  explicit ROC(int period = 10) : window_(period + 1) {}
  void update(double price) {
    if (window_.push(price)) {
      const double first = window_.front();
      if (first != 0.0) {
        record(100.0 * (price / first - 1.0));
      }
    }
  }

private:
  detail::Window window_;
};

class BollingerBands {
public:
  explicit BollingerBands(int period = 20, double deviations = 2.0)
      : window_(period), deviations_(deviations) {}

  void update(double price) {
    if (window_.push(price)) {
      middle_ = window_.mean();
      const double width = deviations_ * window_.deviation();
      upper_ = *middle_ + width;
      lower_ = *middle_ - width;
    }
  }

  bool ready() const { return middle_.has_value(); }
  std::optional<double> middle() const { return middle_; }
  std::optional<double> upper() const { return upper_; }
  std::optional<double> lower() const { return lower_; }

private:
  detail::Window window_;
  double deviations_;
  std::optional<double> middle_;
  std::optional<double> upper_;
  std::optional<double> lower_;
};

class MACD {
public:
  explicit MACD(int fast = 12, int slow = 26, int signal = 9)
      : fast_(fast, 2.0 / (fast + 1.0)),
        slow_(slow, 2.0 / (slow + 1.0)),
        signal_(signal, 2.0 / (signal + 1.0)) {
    if (fast >= slow) {
      throw std::invalid_argument("MACD fast period must be shorter than slow period");
    }
  }

  void update(double price) {
    const auto f = fast_.push(price);
    const auto s = slow_.push(price);
    if (!f || !s) {
      return;
    }
    const double line = *f - *s;
    const auto sig = signal_.push(line);
    if (sig) {
      prev_macd_ = macd_;
      prev_signal_ = signal_val_;
      macd_ = line;
      signal_val_ = *sig;
      histogram_ = line - *sig;
    }
  }

  bool ready() const { return macd_.has_value(); }
  std::optional<double> value() const { return macd_; }
  std::optional<double> previous() const { return prev_macd_; }
  std::optional<double> signal() const { return signal_val_; }
  std::optional<double> previous_signal() const { return prev_signal_; }
  std::optional<double> histogram() const { return histogram_; }

private:
  detail::Smoothed fast_;
  detail::Smoothed slow_;
  detail::Smoothed signal_;
  std::optional<double> macd_;
  std::optional<double> prev_macd_;
  std::optional<double> signal_val_;
  std::optional<double> prev_signal_;
  std::optional<double> histogram_;
};

class Donchian {
public:
  explicit Donchian(int period = 20) : high_(period), low_(period) {}

  void update(const GtBar &bar) {
    if (high_.full()) {
      upper_ = high_.max();
      lower_ = low_.min();
      middle_ = (*upper_ + *lower_) / 2.0;
    }
    high_.push(bar.high);
    low_.push(bar.low);
  }

  bool ready() const { return middle_.has_value(); }
  std::optional<double> middle() const { return middle_; }
  std::optional<double> upper() const { return upper_; }
  std::optional<double> lower() const { return lower_; }

private:
  detail::Window high_;
  detail::Window low_;
  std::optional<double> middle_;
  std::optional<double> upper_;
  std::optional<double> lower_;
};

inline bool crossed_above(const ScalarIndicator &a, const ScalarIndicator &b) {
  return a.previous() && b.previous() && (*a.previous() <= *b.previous()) &&
         (*a.value() > *b.value());
}

inline bool crossed_below(const ScalarIndicator &a, const ScalarIndicator &b) {
  return a.previous() && b.previous() && (*a.previous() >= *b.previous()) &&
         (*a.value() < *b.value());
}

inline bool crossed_above(const ScalarIndicator &a, double level) {
  return a.previous() && (*a.previous() <= level) && (*a.value() > level);
}

inline bool crossed_below(const ScalarIndicator &a, double level) {
  return a.previous() && (*a.previous() >= level) && (*a.value() < level);
}

// Aggregates base-timeframe bars into a higher timeframe (e.g., 1h -> 4h or 1d).
class BarResampler {
public:
  explicit BarResampler(int64_t timeframe_ms) : length_(timeframe_ms) {
    if (timeframe_ms <= 0) {
      throw std::invalid_argument("timeframe_ms must be positive");
    }
  }

  // Returns every higher-timeframe bar completed by this input bar (0, 1, or 2 after a gap).
  std::vector<GtBar> update_all(const GtBar &bar) {
    std::vector<GtBar> completed;
    if (pending_) {
      completed.push_back(*pending_);
      pending_.reset();
    }
    const int64_t bucket = (bar.timestamp_ms - 1) / length_;
    if (has_open_ && bucket != current_bucket_) {
      completed.push_back(open_);
      has_open_ = false;
    }
    if (!has_open_) {
      open_ = bar;
      open_.timestamp_ms = (bucket + 1) * length_;
      current_bucket_ = bucket;
      has_open_ = true;
    } else {
      open_.high = std::max(open_.high, bar.high);
      open_.low = std::min(open_.low, bar.low);
      open_.close = bar.close;
      open_.volume += bar.volume;
    }
    if (bar.timestamp_ms % length_ == 0) {
      completed.push_back(open_);
      has_open_ = false;
    }
    return completed;
  }

  // Single-bar convenience wrapper; buffers a second bar when a gap lands on a boundary.
  std::optional<GtBar> update(const GtBar &bar) {
    auto all = update_all(bar);
    if (all.empty()) {
      return std::nullopt;
    }
    if (all.size() > 1) {
      pending_ = all[1];
    }
    return all[0];
  }

  // Emit any buffered bar that completed on a boundary after a gap.
  std::optional<GtBar> flush() {
    if (!pending_) {
      return std::nullopt;
    }
    GtBar out = *pending_;
    pending_.reset();
    return out;
  }

private:
  int64_t length_;
  int64_t current_bucket_ = -1;
  bool has_open_ = false;
  GtBar open_{};
  std::optional<GtBar> pending_;
};

/* Plugin ABI Glue */

inline void write(char *out, int32_t capacity, const std::string &text) {
  if (capacity > 0) {
    const size_t size = std::min(text.size(), static_cast<size_t>(capacity) - 1);
    std::memcpy(out, text.data(), size);
    out[size] = '\0';
  }
}

struct RiskRuleCalls {
  static int32_t check(void *self, const GtOrder *order, double price, const GtAccount *account,
                       char *reason, int32_t capacity) {
    std::string refusal;
    try {
      refusal = static_cast<RiskRule *>(self)->check(*order, price, *account);
    } catch (const std::exception &error) {
      refusal = std::string("risk rule error: ") + error.what();
    } catch (...) {
      refusal = "risk rule error: unknown exception";
    }
    write(reason, capacity, refusal);
    return refusal.empty();
  }
  static void on_approved(void *self, const GtOrder *order, double price, const GtAccount *account) {
    try {
      static_cast<RiskRule *>(self)->on_approved(*order, price, *account);
    } catch (...) {
    }
  }
  static void fill(RiskRule *rule, void *out) {
    *static_cast<GtRiskRule *>(out) = {
        rule, check, on_approved, [](void *self) { delete static_cast<RiskRule *>(self); }};
  }
};

struct ExecutionModelCalls {
  // There is nobody to report an error to, so the engine falls back to EngineConfig (CostConfig in Python). Say so once.
  template <typename Call>
  static double safely(Call call) {
    const char *problem = "unknown exception";
    std::string text;
    try {
      return call();
    } catch (const std::exception &error) {
      text = error.what();
      problem = text.c_str();
    } catch (...) {
    }
    static std::atomic<bool> said{false};
    if (!said.exchange(true)) {
      std::fprintf(stderr, "execution model error: %s. Using the costs of CostConfig instead\n", problem);
    }
    return std::numeric_limits<double>::quiet_NaN();
  }
  static void fill(ExecutionModel *model, void *out) {
    *static_cast<GtExecutionModel *>(out) = {
        model,
        [](void *self, const GtTrade *t) {
          return safely([&] { return static_cast<ExecutionModel *>(self)->commission(*t); });
        },
        [](void *self, const GtTrade *t) {
          return safely([&] { return static_cast<ExecutionModel *>(self)->fill_price(*t); });
        },
        [](void *self, const GtTrade *t) {
          return safely([&] { return static_cast<ExecutionModel *>(self)->fill_quantity(*t); });
        },
        [](void *self) { delete static_cast<ExecutionModel *>(self); }};
  }
};

template <typename T>
struct StrategyCalls {
  template <typename Call>
  static void with_host(void *self, const GtHost *host, Call call) {
    auto *strategy = static_cast<Strategy *>(self);
    if (!strategy->warm_up_error_.empty()) {
      host->fail(host->context, strategy->warm_up_error_.c_str());
      return;
    }
    const GtHost *before = std::exchange(strategy->host_, host);
    try {
      call(*strategy);
    } catch (const std::exception &error) {
      host->fail(host->context, error.what());
    } catch (...) {
      host->fail(host->context, "unknown C++ exception in strategy");
    }
    strategy->host_ = before;
  }
  static void fill(Strategy *strategy, void *out) {
    GtStrategy calls{};
    calls.self = strategy;
    calls.on_start = [](void *self, const GtHost *host) {
      with_host(self, host, [](Strategy &s) { s.on_start(); });
    };
    calls.warm_up = [](void *self, const GtBar *bar) {
      auto *s = static_cast<Strategy *>(self);
      if (!s->warm_up_error_.empty()) {
        return;
      }
      try {
        s->update(*bar);
      } catch (const std::exception &error) {
        s->warm_up_error_ = error.what();
      } catch (...) {
        s->warm_up_error_ = "unknown C++ exception in update()";
      }
    };
    calls.on_bar = [](void *self, const GtHost *host, const GtBar *bar) {
      with_host(self, host, [&](Strategy &s) { s.on_bar(*bar); });
    };
    calls.on_tick = [](void *self, const GtHost *host, const char *symbol, double price, double bid,
                       double ask, int64_t timestamp_ms) {
      with_host(self, host, [&](Strategy &s) { s.on_tick(symbol, price, bid, ask, timestamp_ms); });
    };
    calls.on_order = [](void *self, const GtHost *host, const GtReport *report) {
      with_host(self, host, [&](Strategy &s) { s.on_order(*report); });
    };
    calls.on_data = [](void *self, const GtHost *host, const GtDataEvent *event) {
      with_host(self, host, [&](Strategy &s) { s.on_data(DataEvent(*event)); });
    };
    calls.on_book = [](void *self, const GtHost *host, const GtOrderBook *book) {
      with_host(self, host, [&](Strategy &s) { s.on_book(OrderBookView(*book)); });
    };
    calls.destroy = [](void *self) { delete static_cast<Strategy *>(self); };
    *static_cast<GtStrategy *>(out) = calls;
  }
};

template <typename T, typename Calls, typename Base>
GtPluginInfo describe(int32_t kind, const char *name) {
  static const Params defaults = T::defaults();
  static const std::vector<GtParam> list = [] {
    std::vector<GtParam> out;
    for (const auto &[key, value] : defaults.all()) {
      out.push_back({key.c_str(), value});
    }
    return out;
  }();
  GtPluginInfo info{};
  info.kind = kind;
  info.name = name;
  info.defaults = list.data();
  info.default_count = static_cast<int32_t>(list.size());
  info.create = [](const GtParam *params, int32_t count, void *out, char *error,
                   int32_t capacity) -> int32_t {
    try {
      Params values = defaults;
      for (int32_t i = 0; i < count; ++i) {
        values.set(params[i].name, params[i].value);
      }
      Base *part = new T(values);
      Calls::fill(part, out);
      return 1;
    } catch (const std::exception &problem) {
      write(error, capacity, problem.what());
      return 0;
    } catch (...) {
      write(error, capacity, "unknown C++ exception while creating plugin");
      return 0;
    }
  };
  return info;
}

template <typename T>
GtPluginInfo strategy(const char *name) {
  return describe<T, StrategyCalls<T>, Strategy>(GT_STRATEGY, name);
}
template <typename T>
GtPluginInfo risk_rule(const char *name) {
  return describe<T, RiskRuleCalls, RiskRule>(GT_RISK_RULE, name);
}
template <typename T>
GtPluginInfo execution_model(const char *name) {
  return describe<T, ExecutionModelCalls, ExecutionModel>(GT_EXECUTION_MODEL, name);
}

}  // namespace gammatrade::sdk

#if defined(_WIN32)
#define GAMMATRADE_EXPORT extern "C" __declspec(dllexport)
#else
#define GAMMATRADE_EXPORT extern "C" __attribute__((visibility("default")))
#endif

#define GAMMATRADE_PLUGINS(...)                                                  \
  GAMMATRADE_EXPORT int32_t gt_plugin_version() { return GT_PLUGIN_VERSION; }    \
  GAMMATRADE_EXPORT int32_t gt_plugin_list(const GtPluginInfo **out) {           \
    static const std::vector<GtPluginInfo> plugins = {__VA_ARGS__};              \
    *out = plugins.data();                                                       \
    return static_cast<int32_t>(plugins.size());                                 \
  }
