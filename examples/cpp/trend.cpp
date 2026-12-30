// A strategy, a risk rule and an execution model in C++, in one library.
//
//   gammatrade build examples/cpp/trend.cpp
//   gammatrade backtest examples/cpp/trend.dll        (.so on Linux, .dylib on macOS)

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

// At most this many new positions on one day
class DailyEntries : public RiskRule {
public:
  static Params defaults() { return {{"most", 3}}; }
  explicit DailyEntries(const Params &params) : most_(params.whole("most")) {}

  std::string check(const GtOrder &order, double, const GtAccount &) override {
    if (last_order_ == order.client_order_id) {
      return "";  // a change to an order that was counted already
    }
    const int64_t day = order.created_ms / 86'400'000;
    const int count = day == day_ ? entries_ : 0;
    if (count >= most_) {
      return "already " + std::to_string(most_) + " entries today";
    }
    return "";
  }

  void on_approved(const GtOrder &order, double, const GtAccount &) override {
    if (last_order_ == order.client_order_id) {
      return;
    }
    const int64_t day = order.created_ms / 86'400'000;
    if (day != day_) {
      day_ = day;
      entries_ = 0;
    }
    ++entries_;
    last_order_ = order.client_order_id;
  }

private:
  int most_;
  int entries_ = 0;
  int64_t day_ = -1;
  std::string last_order_;
};

// A fee in basis points with a minimum for each trade, and a spread
class Broker : public ExecutionModel {
public:
  static Params defaults() { return {{"fee_bps", 10}, {"minimum", 1}, {"spread_bps", 4}}; }
  explicit Broker(const Params &params)
      : fee_(params.get("fee_bps") / 10'000),
        minimum_(params.get("minimum")),
        half_spread_(params.get("spread_bps") / 20'000) {}

  double commission(const GtTrade &trade) override {
    return std::max(minimum_, trade.quantity * trade.price * fee_);
  }
  double fill_price(const GtTrade &trade) override {
    return trade.price * (trade.side == 1 ? 1 + half_spread_ : 1 - half_spread_);
  }

private:
  double fee_;
  double minimum_;
  double half_spread_;
};

GAMMATRADE_PLUGINS(strategy<Trend>("trend"), risk_rule<DailyEntries>("daily_entries"),
                   execution_model<Broker>("broker"))
