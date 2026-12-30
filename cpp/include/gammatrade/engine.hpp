#pragma once

#include "gammatrade/order_book.hpp"
#include "gammatrade/risk_manager.hpp"
#include "gammatrade/types.hpp"

#include <cstdint>
#include <map>
#include <memory>
#include <string>
#include <unordered_map>
#include <vector>

namespace gammatrade::core {

// Checks orders, tracks them until they are done, and keeps positions, cash and P&L.
//
// In a backtest or paper run the engine also fills the orders, from the prices it is given.
// With EngineConfig::live the orders go to a real venue, and apply_venue_update() reports
// what happened to them. Everything else is the same code.
//
// Not thread-safe.
class Engine {
public:
  explicit Engine(const EngineConfig &config = EngineConfig(),
                  const RiskConfig &risk = RiskConfig());

  // Replaceable parts, see extensions.hpp. Set them before the first price.
  void add_risk_rule(std::shared_ptr<RiskRule> rule) { risk_.add_rule(std::move(rule)); }
  void set_execution_model(std::shared_ptr<ExecutionModel> model) { model_ = std::move(model); }
  void register_instrument(const InstrumentSpec &spec) { instruments_[spec.symbol] = spec; }
  const InstrumentSpec *instrument(const std::string &symbol) const;
  const EngineConfig &config() const { return config_; }

  // Each returns the order changes it caused. In live mode, a SUBMITTED report with is_exit
  // set is a new order that has to be sent to the venue.
  // Bars that closed at the same time belong in one call.
  std::vector<Report> on_bars(std::vector<Bar> bars);
  std::vector<Report> on_tick(const Tick &tick);
  std::vector<Report> on_book(OrderBook book);
  std::vector<Report> apply_book_delta(const std::string &symbol, Side side, double price,
                                       double quantity, uint64_t sequence, int64_t timestamp_ms,
                                       bool &gap_detected);

  // After a tick, market orders fill at once. After a bar they fill at the next bar's open,
  // because the bar's own prices are already in the past.
  Report submit(const Order &request);

  // Live mode only gets the venue's answer through apply_venue_update()
  bool cancel(const std::string &client_order_id, Report &report);

  // In-place modification of a resting order's quantity and/or limit/stop prices (0 = keep current).
  // Preserves queue priority when price is unchanged and quantity decreases.
  // `now_ms` is for the rate and staleness limits, by default the time of the last price.
  bool amend_order(const std::string &client_order_id, double new_quantity, double new_limit_price,
                   double new_stop_price, Report &report, int64_t now_ms = 0);

  // Whether amend_order() would accept the change. `record` counts it towards the rate limit, for a
  // change that is sent to a venue.
  bool check_amend(const std::string &client_order_id, double new_quantity, double new_limit_price,
                   double new_stop_price, Report &report, int64_t now_ms = 0, bool record = false);

  // Changes the exits of an open position. Returns false if there is none.
  bool set_exits(const std::string &symbol, const Exits &exits);

  // filled_quantity, average_price and commission are totals for the order, as venues report
  // them. Repeated and out-of-order updates are ignored. Returns false if nothing changed.
  bool apply_venue_update(const std::string &client_order_id, OrderStatus status,
                          double filled_quantity, double average_price, double commission,
                          int64_t timestamp_ms, const std::string &message, Report &report);

  // Takes coins that the venue kept as a fee out of a position
  void remove_from_position(const std::string &symbol, double quantity);

  // For continuing after a restart
  void restore_account(double cash, double realized_pnl, double commission, double peak_equity);
  void restore_limits(const Snapshot &before, const std::string &halt_reason);
  void restore_position(const Position &position);
  void restore_order(const Order &order);

  void halt(const std::string &reason) { risk_.halt(reason); }
  void resume() { risk_.resume(); }

  double equity() const { return equity_; }
  double last_price(const std::string &symbol) const;
  const OrderBook *order_book(const std::string &symbol) const;
  Snapshot snapshot() const;
  std::vector<Position> positions() const;
  Position position(const std::string &symbol) const;
  std::vector<Order> open_orders() const;
  bool is_closing(const std::string &symbol) const;
  const RiskManager &risk() const { return risk_; }

private:
  struct Market {
    double price = 0.0;
    double bid = 0.0;
    double ask = 0.0;
    int64_t timestamp_ms = 0;
    bool from_bar = false;
  };
  struct BarFills;

  using Orders = std::map<uint64_t, Order>;  // by order id, so older orders fill first

  void process_bar(const Bar &bar, std::vector<Report> &out);
  void fill_from_bar(const Bar &bar, std::vector<Report> &out);
  void check_exits_in_bar(const Bar &bar, bool stop_only, BarFills &fills, std::vector<Report> &out);
  void check_exits_at_price(const std::string &symbol, double price, int64_t ts,
                            std::vector<Report> &out);
  bool match_at_price(Order &order, const Market &market, double &price) const;
  void trigger_exit(Position &position, double price, int64_t ts, const char *why, double quantity,
                    std::vector<Report> &out);
  void follow_best_price(Position &position, double high, double low);

  // The limits for a change to an open order, without counting the order twice
  RiskDecision check_change(const Order &order, const Order &changed, double price, bool record);
  // Reduces the order first if the position or the funds are too small for it
  Report fill(Order &order, double quantity, double price, int64_t ts);
  void apply_fill(Order &order, double quantity, double price, double commission, int64_t ts,
                  Report &report);
  Report report_for(const Order &order, int64_t ts, const std::string &message = "") const;
  Report finish(Order &order, OrderStatus status, int64_t ts, const std::string &message);
  void drop_finished();

  AccountView account_for(const Order &order, double price) const;
  double affordable(const Order &order, double price) const;
  // Whether an order needs the money of an earlier sale that hasn't filled yet
  bool waits_for_a_sale(const Order &order, double price) const;
  // Whether an order was already at the market at this time
  bool has_arrived(const Order &order, int64_t ts) const {
    return config_.latency_ms <= 0 || order.created_ms + config_.latency_ms <= ts;
  }
  const OrderBook *current_book(const std::string &symbol, const Market &market) const;
  double taker_price(const Market &market, Side side, const std::string &symbol,
                     double quantity) const;
  double with_slippage(double price, Side side, const std::string &symbol, double quantity) const;
  double fee_bps_for(const Order &order) const;
  double commission_for(const Order &order, double quantity, double price) const;
  Trade trade_for(const std::string &symbol, Side side, bool is_maker, double quantity,
                  double price) const;
  // How much of an order the book can fill. Changes the price of a limit order to the average.
  double shown_in_book(const Order &order, const Market &market, double &price) const;
  // How much of an order can trade now, out of what the bar has left
  double available(BarFills &fills, const std::string &symbol, Side side, bool is_maker,
                   double wanted, double price) const;
  void refresh_equity(int64_t ts);
  void charge_interest(int64_t ts);
  void check_margin(int64_t ts, std::vector<Report> &out);

  EngineConfig config_;
  RiskManager risk_;
  std::shared_ptr<ExecutionModel> model_;  // null for the costs in config_
  const Bar *bar_ = nullptr;               // while it is being processed
  int64_t now_ms_ = 0;
  double cash_ = 0.0;
  double equity_ = 0.0;
  double realized_pnl_ = 0.0;
  double commission_ = 0.0;
  int64_t interest_until_ms_ = 0;
  std::string exit_prefix_;
  uint64_t next_id_ = 1;
  uint64_t order_count_ = 0;
  uint64_t fill_count_ = 0;
  uint64_t reject_count_ = 0;
  std::unordered_map<std::string, Market> markets_;
  std::unordered_map<std::string, OrderBook> books_;
  std::unordered_map<std::string, InstrumentSpec> instruments_;
  std::map<std::string, Position> positions_;
  Orders orders_;
  std::unordered_map<std::string, uint64_t> ids_;  // client order id -> order id
};

}  // namespace gammatrade::core
