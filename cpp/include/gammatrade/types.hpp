#pragma once

#include <algorithm>
#include <cmath>
#include <cstdint>
#include <string>

namespace gammatrade::core {

// The numbers are part of the C ABI and are mirrored in gammatrade/core/models.py

enum class Side : int32_t { BUY = 1, SELL = 2 };

enum class OrderType : int32_t { MARKET = 0, LIMIT = 1, STOP = 2, STOP_LIMIT = 3 };

enum class TimeInForce : int32_t { DAY = 0, GTC = 1, IOC = 2, FOK = 3 };

enum class OrderStatus : int32_t {
  PENDING = 0,
  SUBMITTED = 1,
  PARTIAL_FILL = 2,
  FILLED = 3,
  CANCELLED = 4,
  REJECTED = 5,
  EXPIRED = 6,
};

enum class RejectReason : int32_t {
  NONE = 0,
  HALTED = 1,
  INVALID_ORDER = 2,
  NO_PRICE = 3,
  MAX_ORDER_SIZE = 4,
  MAX_ORDER_VALUE = 5,
  MAX_POSITION_VALUE = 6,
  MAX_POSITIONS = 7,
  RATE_LIMIT = 8,
  SHORT_NOT_ALLOWED = 9,
  INSUFFICIENT_FUNDS = 10,
  NOTHING_TO_REDUCE = 11,
  VENUE = 12,  // refused by the exchange or broker
  RULE = 13,   // refused by a RiskRule
  POST_ONLY = 14,      // maker-only limit order would cross the book immediately
  MIN_NOTIONAL = 15,   // order notional below instrument minimum
  PRICE_COLLAR = 16,   // limit price outside configured deviation collar
  STALE_DATA = 17,     // latest market quote exceeds max_staleness_ms
  SELF_TRADE = 18,     // would cross opposing order on same account/symbol
};

// What an exchange asks of orders in a symbol, and its fees
struct InstrumentSpec {
  std::string symbol;
  double tick_size = 0.0;       // 0 = disabled
  double lot_size = 0.0;        // 0 = disabled
  double min_notional = 0.0;    // 0 = disabled
  double maker_fee_bps = -1.0;  // < 0 falls back to EngineConfig::commission_bps
  double taker_fee_bps = -1.0;  // < 0 falls back to EngineConfig::commission_bps

  // The nearest price that is a multiple of tick_size
  double quantize_price(double price) const {
    if (tick_size <= 0.0 || !(price > 0.0)) {
      return price;
    }
    const double ticks = std::round(price / tick_size);
    return ticks * tick_size;
  }

  // Rounded down to a multiple of lot_size, so that it is never more than what is held
  double quantize_quantity(double qty) const {
    if (lot_size <= 0.0 || !(qty > 0.0)) {
      return qty;
    }
    const double lots = std::floor(qty / lot_size + 1e-9);
    return std::max(0.0, lots * lot_size);
  }
};

struct Tick {
  std::string symbol;
  double price = 0.0;
  double bid = 0.0;  // 0 if unknown
  double ask = 0.0;
  int64_t timestamp_ms = 0;
};

struct Bar {
  std::string symbol;
  double open = 0.0;
  double high = 0.0;
  double low = 0.0;
  double close = 0.0;
  double volume = 0.0;
  int64_t timestamp_ms = 0;  // when the bar closed
};

// Prices at which a position is closed. 0 means not set.
struct Exits {
  double stop_loss = 0.0;
  double take_profit = 0.0;
  double trailing_pct = 0.0;  // 0.02 follows the best price 2% behind

  bool any() const { return stop_loss > 0 || take_profit > 0 || trailing_pct > 0; }
};

struct Order {
  uint64_t order_id = 0;
  std::string client_order_id;
  std::string symbol;
  Side side = Side::BUY;
  OrderType type = OrderType::MARKET;
  TimeInForce time_in_force = TimeInForce::GTC;
  OrderStatus status = OrderStatus::PENDING;
  bool reduce_only = false;
  bool post_only = false;  // maker-only limit order; rejected if it would cross immediately
  bool triggered = false;  // a stop-limit order whose stop has been reached
  bool is_exit = false;    // created by a stop loss, take profit or trailing stop
  bool had_a_bar = false;  // a day order lives for at least one bar
  double quantity = 0.0;
  double filled_quantity = 0.0;
  double limit_price = 0.0;
  double stop_price = 0.0;
  double average_price = 0.0;
  double commission = 0.0;
  double closed_quantity = 0.0;    // filled quantity that closed an existing position
  double closed_cost_basis = 0.0;  // sum(closed * entry_average_price) for trade-bust reversal
  double realized_pnl = 0.0;       // cumulative realized PnL from this order's fills
  double queue_ahead = 0.0;  // estimated volume ahead in L2 resting queue
  int64_t created_ms = 0;
  Exits exits;  // applied to the position once this order fills

  double remaining() const { return quantity - filled_quantity; }
};

// Sent for every change to an order
struct Report {
  uint64_t order_id = 0;
  std::string client_order_id;
  std::string symbol;
  Side side = Side::BUY;
  OrderStatus status = OrderStatus::PENDING;
  RejectReason reject_reason = RejectReason::NONE;
  bool is_exit = false;
  double quantity = 0.0;
  double filled_quantity = 0.0;  // total so far
  double average_price = 0.0;    // over all fills so far
  double last_quantity = 0.0;    // this fill only
  double last_price = 0.0;
  double commission = 0.0;  // this fill only
  double realized_pnl = 0.0;  // this fill only, before commission
  int64_t timestamp_ms = 0;
  std::string message;
};

struct Position {
  std::string symbol;
  double quantity = 0.0;  // negative when short
  double average_price = 0.0;
  double realized_pnl = 0.0;
  double last_price = 0.0;
  Exits exits;
  double best_price = 0.0;    // since entry, for the trailing stop
  bool exit_pending = false;  // an exit order is on its way

  double unrealized_pnl() const { return (last_price - average_price) * quantity; }
};

struct Snapshot {
  double initial_cash = 0.0;
  double cash = 0.0;
  double equity = 0.0;
  double peak_equity = 0.0;
  double realized_pnl = 0.0;
  double unrealized_pnl = 0.0;
  double commission = 0.0;
  double drawdown = 0.0;      // fraction of the peak
  double max_drawdown = 0.0;  // fraction of the peak
  uint64_t orders = 0;
  uint64_t fills = 0;
  uint64_t rejects = 0;
  bool halted = false;
  bool halted_today = false;  // by the daily loss limit, which ends with the day
  int64_t day = -1;           // since 1970, in UTC
  double day_start_equity = 0.0;
  double committed = 0.0;     // notional held in open positions and non-exit open orders
};

// 0 turns a limit off, except for max_leverage
struct RiskConfig {
  double max_order_size = 0.0;
  double max_order_value = 0.0;
  double max_position_value = 0.0;
  double max_drawdown = 0.0;    // fraction of the peak, stops trading for good
  double max_daily_loss = 0.0;  // fraction of the equity at 00:00 UTC, stops trading for the day
  double max_leverage = 1.0;
  int32_t max_positions = 0;
  int32_t max_orders_per_second = 0;
  bool allow_short = false;
  double max_price_deviation_pct = 0.0;  // fat-finger price collar (e.g. 0.05 = 5%), 0 = off
  int64_t max_staleness_ms = 0;          // stale market-data kill switch in ms, 0 = off
};

struct EngineConfig {
  double initial_cash = 100000.0;
  double slippage_bps = 2.0;
  double commission_bps = 5.0;
  double max_volume_share = 0.0;  // largest part of a bar's volume an order can take, 0 = no limit
  double borrow_rate = 0.0;       // yearly, for short positions and money borrowed through leverage
  double cost_factor = 1.0;  // multiplies commission and slippage, for stress tests
  int64_t latency_ms = 0;  // before a new order reaches the market. Stop losses already wait there
  // Paper trading: orders wait for the next price, as they do in a backtest and at a real venue
  bool fill_on_next_tick = false;
  bool live = false;              // orders are filled by a real venue, see Engine::apply_venue_update
};

}  // namespace gammatrade::core
