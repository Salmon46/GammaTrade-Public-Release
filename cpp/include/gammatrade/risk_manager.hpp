#pragma once

#include "gammatrade/extensions.hpp"
#include "gammatrade/types.hpp"

#include <deque>
#include <memory>
#include <string>
#include <vector>

namespace gammatrade::core {

struct RiskDecision {
  RejectReason reason = RejectReason::NONE;
  std::string detail;

  bool approved() const { return reason == RejectReason::NONE; }
};

// What the account holds when an order is checked
struct AccountView {
  double position = 0.0;        // in the order's symbol, negative when short
  double gross_exposure = 0.0;  // value of all positions and opening orders
  double equity = 0.0;
  int32_t open_positions = 0;
  double reference_price = 0.0;  // latest market mid/last price for collar checks
  int64_t last_price_ms = 0;     // timestamp of latest market quote for staleness checks
};

// Checks orders against RiskConfig. Used by the engine for one strategy, and by the order
// router for a whole account.
class RiskManager {
public:
  explicit RiskManager(const RiskConfig &config = RiskConfig()) : config_(config) {}

  // Asked after the limits of the config, about orders that open or add to a position
  void add_rule(std::shared_ptr<RiskRule> rule) { rules_.push_back(std::move(rule)); }

  // With `record` off, the order doesn't count towards the rate limit
  RiskDecision check(const Order &order, double price, const AccountView &account, bool record = true);
  RiskDecision check_rate(int64_t now_ms, bool record = true);

  // Applies the drawdown and daily loss limits
  void update_equity(double equity, int64_t timestamp_ms);
  // For accounts that report their own equity at the start of the day
  void update_daily_loss(double equity, double day_start_equity);

  void halt(const std::string &reason);
  void resume();
  void restore_peak(double peak_equity);
  // So that a restart doesn't lift the daily loss limit
  void restore_day(int64_t day, double day_start_equity, bool halted, const std::string &reason);

  bool halted_today() const { return halted_today_ && !halted_; }
  int64_t day() const { return day_; }
  double day_start_equity() const { return day_start_equity_; }
  bool halted() const { return halted_ || halted_today_; }
  const std::string &halt_reason() const { return halt_reason_; }
  double peak_equity() const { return peak_equity_; }
  double drawdown() const { return drawdown_; }
  double max_drawdown() const { return max_drawdown_; }
  const RiskConfig &config() const { return config_; }

private:
  RiskConfig config_;
  std::vector<std::shared_ptr<RiskRule>> rules_;
  std::deque<int64_t> recent_orders_ms_;
  double peak_equity_ = 0.0;
  double drawdown_ = 0.0;
  double max_drawdown_ = 0.0;
  double last_equity_ = 0.0;
  double day_start_equity_ = 0.0;
  int64_t day_ = -1;
  bool halted_ = false;
  bool halted_today_ = false;
  std::string halt_reason_;
};

// The part of an order that adds to a position instead of closing it
double opening_quantity(double position, double signed_quantity);

}  // namespace gammatrade::core
