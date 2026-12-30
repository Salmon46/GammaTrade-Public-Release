#include "gammatrade/risk_manager.hpp"

#include <algorithm>
#include <cmath>
#include <type_traits>
#include <iomanip>
#include <sstream>

namespace gammatrade::core {

namespace {
constexpr int64_t DAY_MS = 86400000;

template <typename... Parts>
std::string text(const Parts &...parts) {
  std::ostringstream out;
  const auto add = [&out](const auto &part) {
    if constexpr (std::is_same_v<std::decay_t<decltype(part)>, double>) {
      // 62148.70 and 0.00123, but never 1.2e+06
      const bool large = std::abs(part) >= 100.0;
      out << (large ? std::fixed : std::defaultfloat) << std::setprecision(large ? 2 : 4) << part;
    } else {
      out << part;
    }
  };
  (add(parts), ...);
  return out.str();
}
}  // namespace

double opening_quantity(double position, double signed_quantity) {
  const double size = std::abs(signed_quantity);
  if (position * signed_quantity >= 0.0) {
    return size;
  }
  return std::max(0.0, size - std::abs(position));
}

RiskDecision RiskManager::check(const Order &order, double price, const AccountView &account,
                                bool record) {
  if (!(order.quantity > 0.0) || !std::isfinite(order.quantity)) {
    return {RejectReason::INVALID_ORDER, "quantity must be positive"};
  }

  const double signed_quantity = order.side == Side::BUY ? order.quantity : -order.quantity;
  const double opening = opening_quantity(account.position, signed_quantity);
  // Orders that only close a position are always allowed. Otherwise a halted account
  // would be stuck in a losing position.
  if (opening <= 1e-9 * order.quantity) {
    return {};
  }

  if (!(price > 0.0) || !std::isfinite(price)) {
    return {RejectReason::NO_PRICE, text("no price for ", order.symbol, " yet")};
  }
  if (config_.max_staleness_ms > 0 && account.last_price_ms > 0 && order.created_ms > 0 &&
      order.created_ms - account.last_price_ms > config_.max_staleness_ms) {
    return {RejectReason::STALE_DATA,
            text("market data for ", order.symbol, " is stale by ",
                 order.created_ms - account.last_price_ms, " ms (limit ", config_.max_staleness_ms,
                 " ms)")};
  }
  if (config_.max_price_deviation_pct > 0.0 && account.reference_price > 0.0 &&
      (order.type == OrderType::LIMIT || order.type == OrderType::STOP_LIMIT) &&
      order.limit_price > 0.0) {
    const double dev = std::abs(order.limit_price - account.reference_price) / account.reference_price;
    if (dev > config_.max_price_deviation_pct) {
      return {RejectReason::PRICE_COLLAR,
              text("limit price ", order.limit_price, " deviates ", 100.0 * dev, "% from reference ",
                   account.reference_price, " (collar ", 100.0 * config_.max_price_deviation_pct,
                   "%)")};
    }
  }
  if (halted()) {
    return {RejectReason::HALTED, text("trading is halted: ", halt_reason_)};
  }
  if (order.side == Side::SELL && !config_.allow_short) {
    return {RejectReason::SHORT_NOT_ALLOWED, "short selling is off"};
  }
  if (config_.max_order_size > 0.0 && order.quantity > config_.max_order_size) {
    return {RejectReason::MAX_ORDER_SIZE,
            text("quantity ", order.quantity, " is over the limit of ", config_.max_order_size)};
  }
  const double value = order.quantity * price;
  if (config_.max_order_value > 0.0 && value > config_.max_order_value) {
    return {RejectReason::MAX_ORDER_VALUE,
            text("order value ", value, " is over the limit of ", config_.max_order_value)};
  }
  const double position_value = std::abs(account.position + signed_quantity) * price;
  if (config_.max_position_value > 0.0 && position_value > config_.max_position_value) {
    return {RejectReason::MAX_POSITION_VALUE,
            text("position value ", position_value, " would be over the limit of ",
                 config_.max_position_value)};
  }
  if (config_.max_positions > 0 && std::abs(account.position) < 1e-12 &&
      account.open_positions >= config_.max_positions) {
    return {RejectReason::MAX_POSITIONS,
            text("already holding ", account.open_positions, " positions")};
  }

  // Closing part of the order frees funds, so only the opening part has to be covered
  if (!std::isfinite(config_.max_leverage) || config_.max_leverage <= 0.0) {
    return {RejectReason::INVALID_ORDER, "max_leverage must be positive and finite"};
  }
  const double closing_value = (order.quantity - opening) * price;
  const double exposure = account.gross_exposure - closing_value + opening * price;
  const double allowed = account.equity * config_.max_leverage;
  if (!std::isfinite(allowed) || exposure > allowed * (1.0 + 1e-9)) {
    return {RejectReason::INSUFFICIENT_FUNDS,
            text("needs ", opening * price, ", but only ",
                 std::max(0.0, allowed - account.gross_exposure + closing_value), " is available")};
  }

  if (const RiskDecision rate = check_rate(order.created_ms, false); !rate.approved()) {
    return rate;
  }
  for (const auto &rule : rules_) {
    const std::string refusal = rule->check(order, price, account);
    if (!refusal.empty()) {
      return {RejectReason::RULE, refusal};
    }
  }
  const RiskDecision final_rate = check_rate(order.created_ms, record);
  if (final_rate.approved() && record) {
    for (const auto &rule : rules_) {
      rule->on_approved(order, price, account);
    }
  }
  return final_rate;
}

RiskDecision RiskManager::check_rate(int64_t now_ms, bool record) {
  if (config_.max_orders_per_second <= 0) {
    return {};
  }
  while (!recent_orders_ms_.empty() && recent_orders_ms_.front() <= now_ms - 1000) {
    recent_orders_ms_.pop_front();
  }
  if (static_cast<int32_t>(recent_orders_ms_.size()) >= config_.max_orders_per_second) {
    return {RejectReason::RATE_LIMIT,
            text("more than ", config_.max_orders_per_second, " orders in a second")};
  }
  if (record) {
    recent_orders_ms_.push_back(now_ms);
  }
  return {};
}

void RiskManager::update_equity(double equity, int64_t timestamp_ms) {
  const int64_t day = timestamp_ms / DAY_MS;
  if (day > day_) {  // a late price can still belong to yesterday
    day_ = day;
    day_start_equity_ = last_equity_ > 0.0 ? last_equity_ : equity;
    halted_today_ = false;
    if (!halted_) {
      halt_reason_.clear();
    }
  }
  last_equity_ = equity;

  peak_equity_ = std::max(peak_equity_, equity);
  drawdown_ = peak_equity_ > 0.0 ? (peak_equity_ - equity) / peak_equity_ : 0.0;
  max_drawdown_ = std::max(max_drawdown_, drawdown_);
  if (config_.max_drawdown > 0.0 && drawdown_ >= config_.max_drawdown && !halted_) {
    halt(text("down ", 100.0 * drawdown_, "% from the peak"));
  }
  update_daily_loss(equity, day_start_equity_);
}

void RiskManager::update_daily_loss(double equity, double day_start_equity) {
  if (config_.max_daily_loss <= 0.0 || day_start_equity <= 0.0) {
    return;
  }
  const double loss = (day_start_equity - equity) / day_start_equity;
  if (loss >= config_.max_daily_loss && !halted_today_) {
    halted_today_ = true;
    if (!halted_) {
      halt_reason_ = text("down ", 100.0 * loss, "% today");
    }
  }
}

void RiskManager::halt(const std::string &reason) {
  halted_ = true;
  halt_reason_ = reason;
}

void RiskManager::resume() {
  halted_ = halted_today_ = false;
  halt_reason_.clear();
  // Otherwise the next price would halt it again
  peak_equity_ = day_start_equity_ = last_equity_;
  drawdown_ = 0.0;
}

void RiskManager::restore_day(int64_t day, double day_start_equity, bool halted,
                              const std::string &reason) {
  day_ = day;
  day_start_equity_ = day_start_equity;
  halted_today_ = halted;
  if (halted) {
    halt_reason_ = reason;
  }
}

void RiskManager::restore_peak(double peak_equity) {
  peak_equity_ = std::max(peak_equity_, peak_equity);
}

}  // namespace gammatrade::core
