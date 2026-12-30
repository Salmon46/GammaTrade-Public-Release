#include "gammatrade/engine.hpp"
#include "gammatrade/fix/fix44.hpp"
#include "gammatrade/ipc/latency.hpp"
#include "gammatrade/ipc/spsc_ring.hpp"
#include "gammatrade/sdk.hpp"

#include <thread>

#include <cmath>
#include <functional>
#include <iostream>
#include <random>
#include <stdexcept>
#include <string>
#include <utility>
#include <vector>

using namespace gammatrade::core;

namespace {

#define CHECK(condition)                                                            \
  do {                                                                              \
    if (!(condition)) {                                                             \
      throw std::runtime_error("line " + std::to_string(__LINE__) + ": " #condition); \
    }                                                                               \
  } while (false)

#define CHECK_NEAR(actual, expected)                                                   \
  do {                                                                                 \
    const double a = (actual), e = (expected);                                         \
    if (!(std::abs(a - e) <= 1e-6 * std::max(1.0, std::abs(e)))) {                     \
      throw std::runtime_error("line " + std::to_string(__LINE__) + ": " #actual " is " + \
                               std::to_string(a) + ", expected " + std::to_string(e)); \
    }                                                                                  \
  } while (false)

const std::string BTC = "BTC/USD";
constexpr int64_t HOUR = 3600000;
constexpr int64_t DAY = 24 * HOUR;

EngineConfig no_costs(double cash = 100000.0) {
  EngineConfig config;
  config.initial_cash = cash;
  config.slippage_bps = config.commission_bps = 0.0;
  return config;
}

Order make(const std::string &id, Side side, double quantity, OrderType type = OrderType::MARKET,
           double limit = 0.0, double stop = 0.0) {
  Order order;
  order.client_order_id = id;
  order.symbol = BTC;
  order.side = side;
  order.quantity = quantity;
  order.type = type;
  order.limit_price = limit;
  order.stop_price = stop;
  order.created_ms = 1;
  return order;
}

Bar bar(double open, double high, double low, double close, int64_t ts, double volume = 1000.0) {
  return {BTC, open, high, low, close, volume, ts};
}

void market_orders_wait_for_the_next_open() {
  Engine engine(no_costs());
  engine.on_bars({bar(100, 110, 90, 105, HOUR)});
  CHECK(engine.submit(make("a", Side::BUY, 1)).status == OrderStatus::SUBMITTED);
  const auto reports = engine.on_bars({bar(107, 120, 100, 111, 2 * HOUR)});
  CHECK(reports.size() == 1);
  CHECK(reports[0].status == OrderStatus::FILLED);
  CHECK_NEAR(reports[0].average_price, 107);
  CHECK_NEAR(engine.equity(), 100004);
}

void market_orders_fill_at_once_on_ticks() {
  Engine engine(no_costs());
  engine.on_tick({BTC, 100, 99, 101, 1});
  CHECK_NEAR(engine.submit(make("a", Side::BUY, 1)).average_price, 101);
  CHECK_NEAR(engine.submit(make("b", Side::SELL, 1)).average_price, 99);
  CHECK_NEAR(engine.snapshot().realized_pnl, -2);
}

void paper_orders_wait_for_the_next_price() {
  EngineConfig config = no_costs(1000);
  config.fill_on_next_tick = true;
  Engine engine(config);
  const std::string eth = "ETH/USD";
  engine.on_tick({BTC, 100, 99, 101, 1});
  engine.on_tick({eth, 10, 0, 0, 1});
  CHECK(engine.submit(make("a", Side::BUY, 9)).status == OrderStatus::SUBMITTED);
  CHECK(engine.on_tick({eth, 10, 0, 0, 2}).empty());
  CHECK_NEAR(engine.on_tick({BTC, 102, 101, 103, 3}).at(0).average_price, 103);

  // The purchase needs the money of the sale, so it lets that one go first
  engine.submit(make("b", Side::SELL, 9));
  Order next = make("c", Side::BUY, 90);
  next.symbol = eth;
  CHECK(engine.submit(next).status == OrderStatus::SUBMITTED);
  CHECK(engine.on_tick({eth, 10, 0, 0, 4}).empty());
  CHECK(engine.on_tick({BTC, 102, 0, 0, 5}).at(0).status == OrderStatus::FILLED);
  CHECK_NEAR(engine.on_tick({eth, 10, 0, 0, 6}).at(0).filled_quantity, 90);
}

void costs_are_charged() {
  EngineConfig config = no_costs();
  config.slippage_bps = 10;
  config.commission_bps = 20;
  Engine engine(config);
  engine.on_tick({BTC, 100, 0, 0, 1});
  const Report report = engine.submit(make("a", Side::BUY, 10));
  CHECK_NEAR(report.average_price, 100.1);
  CHECK_NEAR(report.commission, 10 * 100.1 * 0.002);
  CHECK_NEAR(engine.snapshot().cash, 100000 - 1001 - report.commission);
}

void limits_use_the_bar_range() {
  Engine engine(no_costs());
  engine.on_bars({bar(100, 100, 100, 100, HOUR)});
  engine.submit(make("low", Side::BUY, 1, OrderType::LIMIT, 95));
  CHECK(engine.on_bars({bar(100, 105, 96, 100, 2 * HOUR)}).empty());
  auto reports = engine.on_bars({bar(100, 105, 94, 100, 3 * HOUR)});
  CHECK(reports.size() == 1);
  CHECK_NEAR(reports[0].average_price, 95);
  // Opens below the limit: the order gets the better price
  engine.submit(make("gap", Side::BUY, 1, OrderType::LIMIT, 95));
  CHECK_NEAR(engine.on_bars({bar(90, 91, 89, 90, 4 * HOUR)})[0].average_price, 90);
}

void stops_fill_at_the_open_after_a_gap() {
  Engine engine(no_costs());
  engine.on_tick({BTC, 100, 0, 0, 1});
  engine.submit(make("in", Side::BUY, 2));
  engine.submit(make("s1", Side::SELL, 1, OrderType::STOP, 0, 95));
  engine.submit(make("s2", Side::SELL, 1, OrderType::STOP, 0, 85));
  CHECK_NEAR(engine.on_bars({bar(98, 99, 94, 96, HOUR)})[0].average_price, 95);
  CHECK_NEAR(engine.on_bars({bar(80, 82, 79, 81, 2 * HOUR)})[0].average_price, 80);
}

void stop_limits_rest_when_the_limit_is_missed() {
  Engine engine(no_costs());
  engine.on_bars({bar(100, 100, 100, 100, HOUR)});
  engine.submit(make("sl", Side::BUY, 1, OrderType::STOP_LIMIT, 105, 104));
  CHECK(engine.on_bars({bar(110, 112, 109, 111, 2 * HOUR)}).empty());
  const auto reports = engine.on_bars({bar(108, 109, 103, 104, 3 * HOUR)});
  CHECK(reports.size() == 1);
  CHECK_NEAR(reports[0].average_price, 105);
}

void a_stop_loss_beats_a_take_profit_in_the_same_bar() {
  Engine engine(no_costs());
  engine.on_tick({BTC, 100, 0, 0, 1});
  Order order = make("a", Side::BUY, 1);
  order.exits = {95, 105, 0};
  engine.submit(order);
  const auto reports = engine.on_bars({bar(100, 110, 90, 100, HOUR)});
  CHECK(reports.size() == 1);
  CHECK(reports[0].is_exit && reports[0].message == "stop loss");
  CHECK_NEAR(reports[0].average_price, 95);
  CHECK_NEAR(engine.position(BTC).quantity, 0);
  CHECK(!engine.position(BTC).exits.any());
}

void a_take_profit_closes_a_short() {
  RiskConfig risk;
  risk.allow_short = true;
  Engine engine(no_costs(), risk);
  engine.on_tick({BTC, 100, 0, 0, 1});
  Order order = make("a", Side::SELL, 1);
  order.exits = {110, 90, 0};
  engine.submit(order);
  const auto reports = engine.on_bars({bar(100, 101, 89, 95, HOUR)});
  CHECK(reports.size() == 1 && reports[0].message == "take profit");
  CHECK_NEAR(engine.equity(), 100010);
}

void a_trailing_stop_follows_the_high() {
  Engine engine(no_costs());
  engine.on_tick({BTC, 100, 0, 0, 1});
  Order order = make("a", Side::BUY, 1);
  order.exits = {0, 0, 0.1};
  engine.submit(order);
  CHECK(engine.on_bars({bar(100, 150, 99, 145, HOUR)}).empty());
  const auto reports = engine.on_bars({bar(145, 146, 130, 131, 2 * HOUR)});
  CHECK(reports.size() == 1 && reports[0].message == "trailing stop");
  CHECK_NEAR(reports[0].average_price, 135);
}

void a_target_before_the_entry_does_not_count() {
  Engine engine(no_costs());
  engine.on_bars({bar(100, 100, 100, 100, HOUR)});
  Order order = make("a", Side::BUY, 1, OrderType::LIMIT, 95);
  order.exits = {80, 104, 0};
  engine.submit(order);
  // The high of 105 may have come before the price fell to 95
  CHECK(engine.on_bars({bar(100, 105, 94, 96, 2 * HOUR)}).size() == 1);
  CHECK_NEAR(engine.position(BTC).quantity, 1);
}

void volume_limits_split_an_order() {
  EngineConfig config = no_costs();
  config.max_volume_share = 0.1;
  Engine engine(config);
  engine.on_bars({bar(10, 10, 10, 10, HOUR)});
  engine.submit(make("a", Side::BUY, 25));
  auto reports = engine.on_bars({bar(10, 10, 10, 10, 2 * HOUR, 100)});
  CHECK(reports[0].status == OrderStatus::PARTIAL_FILL);
  CHECK_NEAR(reports[0].last_quantity, 10);
  engine.on_bars({bar(12, 12, 12, 12, 3 * HOUR, 100)});
  reports = engine.on_bars({bar(12, 12, 12, 12, 4 * HOUR, 100)});
  CHECK(reports[0].status == OrderStatus::FILLED);
  CHECK_NEAR(reports[0].last_quantity, 5);
  CHECK_NEAR(reports[0].average_price, (10 * 10 + 15 * 12) / 25.0);
}

void orders_cannot_spend_more_than_the_account_has() {
  Engine engine(no_costs(1000));
  engine.on_tick({BTC, 100, 0, 0, 1});
  CHECK(engine.submit(make("a", Side::BUY, 11)).reject_reason == RejectReason::INSUFFICIENT_FUNDS);
  CHECK(engine.submit(make("b", Side::BUY, 6)).status == OrderStatus::FILLED);
  // Resting orders reserve funds
  CHECK(engine.submit(make("c", Side::BUY, 4, OrderType::LIMIT, 90)).status == OrderStatus::SUBMITTED);
  CHECK(engine.submit(make("d", Side::BUY, 1)).reject_reason == RejectReason::INSUFFICIENT_FUNDS);
}

void an_order_shrinks_if_the_open_is_too_expensive() {
  Engine engine(no_costs(1000));
  engine.on_bars({bar(100, 100, 100, 100, HOUR)});
  engine.submit(make("a", Side::BUY, 10));
  const auto reports = engine.on_bars({bar(125, 125, 125, 125, 2 * HOUR)});
  CHECK(reports[0].status == OrderStatus::FILLED);
  CHECK_NEAR(reports[0].filled_quantity, 8);
  CHECK_NEAR(engine.snapshot().cash, 0);
}

void money_moves_between_symbols_in_one_bar() {
  Engine engine(no_costs(1000));
  const Bar a{"AAA", 100, 100, 100, 100, 1e6, HOUR}, z{"ZZZ", 50, 50, 50, 50, 1e6, HOUR};
  engine.on_bars({a, z});
  Order order = make("1", Side::BUY, 20);
  order.symbol = "ZZZ";
  engine.submit(order);
  engine.on_bars({a, z});
  Order sell = make("2", Side::SELL, 20);
  sell.symbol = "ZZZ";
  Order buy = make("3", Side::BUY, 10);
  buy.symbol = "AAA";
  engine.submit(sell);
  CHECK(engine.submit(buy).status == OrderStatus::SUBMITTED);
  engine.on_bars({a, z});
  CHECK_NEAR(engine.position("AAA").quantity, 10);
  CHECK_NEAR(engine.position("ZZZ").quantity, 0);
}

void selling_never_goes_short_by_accident() {
  Engine engine(no_costs());
  engine.on_tick({BTC, 100, 0, 0, 1});
  CHECK(engine.submit(make("a", Side::SELL, 1)).reject_reason == RejectReason::SHORT_NOT_ALLOWED);
  engine.submit(make("b", Side::BUY, 1));
  const Report report = engine.submit(make("c", Side::SELL, 5));
  CHECK(report.status == OrderStatus::FILLED);
  CHECK_NEAR(report.filled_quantity, 1);
}

void a_halt_only_lets_positions_close() {
  RiskConfig risk;
  risk.max_drawdown = 0.05;
  Engine engine(no_costs(1000), risk);
  engine.on_tick({BTC, 100, 0, 0, 1});
  engine.submit(make("a", Side::BUY, 9));
  engine.on_tick({BTC, 90, 0, 0, 2});
  CHECK(engine.snapshot().halted);
  CHECK(engine.submit(make("b", Side::BUY, 0.1)).reject_reason == RejectReason::HALTED);
  CHECK(engine.submit(make("c", Side::SELL, 9)).status == OrderStatus::FILLED);
  engine.resume();
  CHECK(engine.submit(make("d", Side::BUY, 1)).status == OrderStatus::FILLED);
}

void a_daily_loss_ends_at_midnight() {
  RiskConfig risk;
  risk.max_daily_loss = 0.05;
  Engine engine(no_costs(1000), risk);
  engine.on_tick({BTC, 100, 0, 0, DAY + 1});
  engine.submit(make("a", Side::BUY, 10));
  engine.on_tick({BTC, 90, 0, 0, DAY + 2});
  CHECK(engine.snapshot().halted);
  engine.on_tick({BTC, 90, 0, 0, 2 * DAY + 1});
  CHECK(!engine.snapshot().halted);
}

void each_limit_has_its_own_reason() {
  RiskConfig risk;
  risk.max_order_size = 5;
  risk.max_order_value = 400;
  risk.max_position_value = 500;
  risk.max_positions = 1;
  risk.max_orders_per_second = 3;
  Engine engine(no_costs(), risk);
  CHECK(engine.submit(make("0", Side::BUY, 1)).reject_reason == RejectReason::NO_PRICE);
  engine.on_tick({BTC, 100, 0, 0, 1});
  engine.on_tick({"ETH/USD", 10, 0, 0, 1});
  CHECK(engine.submit(make("1", Side::BUY, 6)).reject_reason == RejectReason::MAX_ORDER_SIZE);
  CHECK(engine.submit(make("2", Side::BUY, 4.5)).reject_reason == RejectReason::MAX_ORDER_VALUE);
  CHECK(engine.submit(make("3", Side::BUY, 3)).status == OrderStatus::FILLED);
  CHECK(engine.submit(make("4", Side::BUY, 3)).reject_reason == RejectReason::MAX_POSITION_VALUE);
  Order eth = make("5", Side::BUY, 1);
  eth.symbol = "ETH/USD";
  CHECK(engine.submit(eth).reject_reason == RejectReason::MAX_POSITIONS);
  engine.submit(make("6", Side::BUY, 0.1));
  engine.submit(make("7", Side::BUY, 0.1));
  CHECK(engine.submit(make("8", Side::BUY, 0.1)).reject_reason == RejectReason::RATE_LIMIT);
  CHECK(engine.submit(make("9", Side::BUY, -1)).reject_reason == RejectReason::INVALID_ORDER);
  CHECK(engine.submit(make("10", Side::BUY, NAN)).reject_reason == RejectReason::INVALID_ORDER);
}

void time_in_force() {
  Engine engine(no_costs());
  engine.on_tick({BTC, 100, 0, 0, 1});
  Order ioc = make("ioc", Side::BUY, 1, OrderType::LIMIT, 90);
  ioc.time_in_force = TimeInForce::IOC;
  CHECK(engine.submit(ioc).status == OrderStatus::CANCELLED);
  Order day = make("day", Side::BUY, 1, OrderType::LIMIT, 90);
  day.time_in_force = TimeInForce::DAY;
  engine.submit(day);
  CHECK(engine.on_tick({BTC, 80, 0, 0, DAY + 1})[0].status == OrderStatus::EXPIRED);
  CHECK(engine.open_orders().empty());
}

void cancelling() {
  Engine engine(no_costs());
  engine.on_tick({BTC, 100, 0, 0, 1});
  engine.submit(make("a", Side::BUY, 1, OrderType::LIMIT, 90));
  Report report;
  CHECK(engine.cancel("a", report) && report.status == OrderStatus::CANCELLED);
  CHECK(!engine.cancel("a", report));
}

void live_orders_follow_the_venue() {
  EngineConfig config = no_costs();
  config.live = true;
  Engine engine(config);
  engine.on_tick({BTC, 100, 0, 0, 1});
  Order order = make("a", Side::BUY, 2);
  order.exits = {90, 0, 0};
  CHECK(engine.submit(order).status == OrderStatus::SUBMITTED);
  CHECK(engine.on_tick({BTC, 101, 0, 0, 2}).empty());

  Report report;
  CHECK(engine.apply_venue_update("a", OrderStatus::PARTIAL_FILL, 0.5, 100, 0.1, 3, "", report));
  CHECK_NEAR(report.last_quantity, 0.5);
  CHECK(!engine.apply_venue_update("a", OrderStatus::PARTIAL_FILL, 0.5, 100, 0.1, 3, "", report));
  // An old update that arrives late
  CHECK(!engine.apply_venue_update("a", OrderStatus::PARTIAL_FILL, 0.2, 100, 0.1, 3, "", report));
  CHECK(engine.apply_venue_update("a", OrderStatus::FILLED, 2, 103, 0.4, 4, "", report));
  CHECK_NEAR(report.last_price, 104);
  CHECK_NEAR(report.commission, 0.3);
  CHECK(!engine.apply_venue_update("a", OrderStatus::FILLED, 2, 103, 0.4, 4, "", report));
  CHECK_NEAR(engine.position(BTC).quantity, 2);
  CHECK_NEAR(engine.position(BTC).average_price, 103);

  // The stop loss becomes one order for the venue, and only one
  const auto reports = engine.on_tick({BTC, 89, 0, 0, 5});
  CHECK(reports.size() == 1 && reports[0].is_exit);
  CHECK(reports[0].status == OrderStatus::SUBMITTED);
  CHECK(engine.on_tick({BTC, 88, 0, 0, 6}).empty());
  const std::string exit_id = reports[0].client_order_id;
  engine.apply_venue_update(exit_id, OrderStatus::REJECTED, 0, 0, 0, 7, "try again", report);
  CHECK(report.reject_reason == RejectReason::VENUE);
  CHECK(engine.on_tick({BTC, 88, 0, 0, 8}).size() == 1);
}

void restarting_keeps_everything() {
  EngineConfig config = no_costs();
  config.live = true;
  Engine first(config);
  first.on_tick({BTC, 100, 0, 0, 1});
  Order order = make("a", Side::BUY, 2);
  order.exits = {90, 120, 0};
  first.submit(order);
  Report report;
  first.apply_venue_update("a", OrderStatus::PARTIAL_FILL, 1, 100, 1, 2, "", report);

  Engine second(config);
  const Snapshot snap = first.snapshot();
  second.restore_account(snap.cash, snap.realized_pnl, snap.commission, snap.peak_equity);
  second.restore_position(first.position(BTC));
  second.restore_order(first.open_orders()[0]);
  CHECK_NEAR(second.equity(), first.equity());
  CHECK(second.apply_venue_update("a", OrderStatus::FILLED, 2, 101, 2, 3, "", report));
  CHECK_NEAR(second.position(BTC).quantity, 2);
  CHECK_NEAR(second.position(BTC).exits.take_profit, 120);
}

void coins_kept_as_a_fee_count_as_commission() {
  Engine engine(no_costs());
  engine.on_tick({BTC, 100, 0, 0, 1});
  engine.submit(make("a", Side::BUY, 10));
  engine.remove_from_position(BTC, 0.1);
  CHECK_NEAR(engine.position(BTC).quantity, 9.9);
  CHECK_NEAR(engine.snapshot().commission, 10);
  CHECK_NEAR(engine.equity(), 99990);
}

// Random orders and prices. Whatever happens, the books have to balance.
void the_books_always_balance() {
  std::mt19937 random(7);
  std::uniform_real_distribution<double> unit(0.0, 1.0);
  for (int run = 0; run < 200; ++run) {
    EngineConfig config;
    config.initial_cash = 10000;
    config.max_volume_share = run % 3 == 0 ? 0.05 : 0.0;
    RiskConfig risk;
    risk.allow_short = run % 2 == 0;
    risk.max_leverage = run % 5 == 0 ? 2.0 : 1.0;
    Engine engine(config, risk);
    double price = 100;
    for (int step = 1; step < 400; ++step) {
      const double open = price;
      price *= std::exp(0.02 * (unit(random) - 0.5));
      const double high = std::max(open, price) * (1 + 0.01 * unit(random));
      const double low = std::min(open, price) * (1 - 0.01 * unit(random));
      const int64_t ts = step * HOUR;
      if (run % 4 == 0) {
        engine.on_tick({BTC, price, price * 0.9995, price * 1.0005, ts});
      } else {
        engine.on_bars({bar(open, high, low, price, ts, 1000 * unit(random))});
      }
      if (unit(random) < 0.4) {
        Order order = make(std::to_string(step), unit(random) < 0.5 ? Side::BUY : Side::SELL,
                           60 * unit(random), static_cast<OrderType>(random() % 4),
                           price * (0.98 + 0.04 * unit(random)),
                           price * (0.98 + 0.04 * unit(random)));
        order.created_ms = ts;
        order.time_in_force = static_cast<TimeInForce>(random() % 4);
        if (unit(random) < 0.5) {
          order.exits.trailing_pct = 0.02;
        }
        engine.submit(order);
      }
      const Snapshot snap = engine.snapshot();
      CHECK_NEAR(snap.equity, snap.initial_cash + snap.realized_pnl + snap.unrealized_pnl - snap.commission);
      if (!risk.allow_short) {
        CHECK(engine.position(BTC).quantity >= 0.0);
        CHECK(risk.max_leverage > 1.0 || snap.cash >= -1e-6);
      }
    }
  }
}

void now_or_never_means_the_next_open() {
  Engine engine(no_costs());
  engine.on_bars({bar(100, 100, 100, 100, HOUR)});
  for (const auto tif : {TimeInForce::IOC, TimeInForce::FOK}) {
    Order order = make(tif == TimeInForce::IOC ? "ioc" : "fok", Side::BUY, 1, OrderType::LIMIT, 90);
    order.time_in_force = tif;
    engine.submit(order);
  }
  // The price gets there later in the bar, which is too late
  const auto reports = engine.on_bars({bar(100, 100, 80, 85, 2 * HOUR)});
  CHECK(reports.size() == 2);
  CHECK(reports[0].status == OrderStatus::CANCELLED && reports[1].status == OrderStatus::CANCELLED);
  CHECK(engine.open_orders().empty());
}

void day_orders_get_at_least_one_bar() {
  // Daily bars that don't end at midnight
  Engine engine(no_costs());
  engine.on_bars({bar(100, 100, 100, 100, 5 * HOUR)});
  Order order = make("a", Side::BUY, 1);
  order.time_in_force = TimeInForce::DAY;
  order.created_ms = 5 * HOUR;
  engine.submit(order);
  Order limit = make("b", Side::BUY, 1, OrderType::LIMIT, 50);
  limit.time_in_force = TimeInForce::DAY;
  limit.created_ms = 5 * HOUR;
  engine.submit(limit);
  auto reports = engine.on_bars({bar(101, 101, 101, 101, DAY + 5 * HOUR)});
  CHECK(reports.size() == 1 && reports[0].status == OrderStatus::FILLED);
  reports = engine.on_bars({bar(40, 40, 40, 40, 2 * DAY + 5 * HOUR)});
  CHECK(reports.size() == 1 && reports[0].status == OrderStatus::EXPIRED);
}

Engine halted_for_today(double loss = 0.05) {
  RiskConfig risk;
  risk.max_daily_loss = loss;
  Engine engine(no_costs(1000), risk);
  engine.on_tick({BTC, 100, 0, 0, 10 * DAY});
  engine.submit(make("a", Side::BUY, 10));
  engine.on_tick({BTC, 90, 0, 0, 10 * DAY + HOUR});
  CHECK(engine.risk().halted());
  return engine;
}

void a_restart_keeps_the_daily_halt() {
  const Engine before = halted_for_today();
  RiskConfig risk;
  risk.max_daily_loss = 0.05;
  Engine after(no_costs(1000), risk);
  const Snapshot snap = before.snapshot();
  CHECK(snap.halted_today);
  after.restore_account(snap.cash, snap.realized_pnl, snap.commission, snap.peak_equity);
  after.restore_limits(snap, before.risk().halt_reason());
  for (const Position &position : before.positions()) {
    after.restore_position(position);
  }
  after.on_tick({BTC, 90, 0, 0, 10 * DAY + 2 * HOUR});
  CHECK(after.risk().halted());
  CHECK(after.risk().halt_reason() == before.risk().halt_reason());
  after.on_tick({BTC, 90, 0, 0, 11 * DAY});
  CHECK(!after.risk().halted());
}

void late_prices_do_not_end_the_daily_halt() {
  Engine engine = halted_for_today();
  engine.on_tick({"ETH/USD", 5, 0, 0, 10 * DAY - 1});
  CHECK(engine.risk().halted());
}

void late_commission_is_booked() {
  EngineConfig config = no_costs(1000);
  config.live = true;
  Engine engine(config);
  engine.on_tick({BTC, 100, 0, 0, 1});
  engine.submit(make("a", Side::BUY, 1));
  Report report;
  CHECK(engine.apply_venue_update("a", OrderStatus::PARTIAL_FILL, 1, 100, 0, 2, "", report));
  CHECK(engine.apply_venue_update("a", OrderStatus::FILLED, 1, 100, 0.5, 3, "", report));
  CHECK_NEAR(report.commission, 0.5);
  CHECK_NEAR(engine.snapshot().commission, 0.5);
  CHECK_NEAR(engine.equity(), 999.5);
}

void exits_on_the_wrong_side_are_refused() {
  RiskConfig risk;
  risk.allow_short = true;
  Engine engine(no_costs(), risk);
  engine.on_tick({BTC, 100, 0, 0, 1});
  int id = 0;
  const auto status = [&](Side side, double stop, double target) {
    Order order = make("o" + std::to_string(++id), side, 1);
    order.exits = {stop, target, 0.0};
    const Report report = engine.submit(order);
    if (report.status == OrderStatus::FILLED) {
      engine.submit(make("c" + std::to_string(id), side == Side::BUY ? Side::SELL : Side::BUY, 1));
    }
    return report.status;
  };
  CHECK(status(Side::BUY, 101, 0) == OrderStatus::REJECTED);
  CHECK(status(Side::BUY, 0, 99) == OrderStatus::REJECTED);
  CHECK(status(Side::SELL, 99, 0) == OrderStatus::REJECTED);
  CHECK(status(Side::SELL, 0, 101) == OrderStatus::REJECTED);
  CHECK(status(Side::BUY, 99, 101) == OrderStatus::FILLED);
  CHECK(status(Side::SELL, 101, 99) == OrderStatus::FILLED);
}

void a_margin_call_comes_before_the_account_is_gone() {
  RiskConfig risk;
  risk.max_leverage = 5;
  Engine engine(no_costs(1000), risk);
  engine.on_bars({bar(100, 100, 100, 100, HOUR)});
  engine.submit(make("a", Side::BUY, 50));
  engine.on_bars({bar(100, 100, 100, 100, 2 * HOUR)});
  const auto reports = engine.on_bars({bar(100, 100, 85, 85, 3 * HOUR)});
  CHECK(reports.size() == 1 && reports[0].message == "margin call");
  CHECK_NEAR(engine.equity(), 250);
  CHECK(engine.risk().halted());
  engine.on_bars({bar(200, 200, 200, 200, 4 * HOUR)});
  CHECK_NEAR(engine.equity(), 250);
}

void borrowing_costs_money() {
  EngineConfig config = no_costs(1000);
  config.borrow_rate = 0.1;
  RiskConfig risk;
  risk.allow_short = true;
  Engine engine(config, risk);
  const int64_t year = static_cast<int64_t>(365.25 * DAY);
  engine.on_tick({BTC, 100, 0, 0, DAY});
  engine.submit(make("a", Side::SELL, 5));
  engine.on_tick({BTC, 100, 0, 0, DAY + year});
  CHECK_NEAR(engine.equity(), 950);
  CHECK_NEAR(engine.snapshot().commission, 50);
}

void late_orders_miss_the_next_open() {
  EngineConfig config = no_costs();
  config.latency_ms = 500;
  Engine engine(config);
  engine.on_bars({bar(100, 100, 100, 100, HOUR)});
  Order order = make("late", Side::BUY, 1);
  order.created_ms = HOUR;
  engine.submit(order);
  CHECK(engine.on_bars({bar(101, 101, 101, 101, 2 * HOUR)}).empty());
  const auto reports = engine.on_bars({bar(102, 102, 102, 102, 3 * HOUR)});
  CHECK(reports.size() == 1);
  CHECK_NEAR(reports[0].last_price, 102.0);

  engine.on_tick({BTC, 103.0, 0, 0, 4 * HOUR});
  order = make("tick", Side::BUY, 1);
  order.created_ms = 4 * HOUR;
  CHECK(engine.submit(order).status == OrderStatus::SUBMITTED);
  CHECK(engine.on_tick({BTC, 104.0, 0, 0, 4 * HOUR + 499}).empty());
  CHECK_NEAR(engine.on_tick({BTC, 105.0, 0, 0, 4 * HOUR + 500}).at(0).last_price, 105.0);
}

class OnlySmall : public RiskRule {
public:
  std::string check(const Order &order, double, const AccountView &) override {
    ++asked;
    return order.quantity > 1.0 ? "too large" : "";
  }
  int asked = 0;
};

class HalfFills : public ExecutionModel {
public:
  double commission(const Trade &trade) override { return trade.quantity * 3.0; }
  double fill_price(const Trade &trade) override {
    return trade.price + (trade.side == Side::BUY ? 1.0 : -1.0);
  }
  double fill_quantity(const Trade &trade) override { return trade.quantity / 2.0; }
};

void rules_refuse_entries_but_never_exits() {
  Engine engine(no_costs());
  const auto rule = std::make_shared<OnlySmall>();
  engine.add_risk_rule(rule);
  engine.on_tick({BTC, 100, 0, 0, 1});
  const auto refused = engine.submit(make("a", Side::BUY, 2));
  CHECK(refused.status == OrderStatus::REJECTED);
  CHECK(refused.message == "too large");
  engine.submit(make("b", Side::BUY, 1));
  engine.submit(make("c", Side::BUY, 1));
  CHECK(rule->asked == 3);
  CHECK(engine.submit(make("d", Side::SELL, 2)).status == OrderStatus::FILLED);
  CHECK(rule->asked == 3);
}

void execution_models_decide_price_fee_and_size() {
  Engine engine(no_costs());
  engine.set_execution_model(std::make_shared<HalfFills>());
  engine.on_bars({bar(100, 100, 100, 100, HOUR)});
  engine.submit(make("a", Side::BUY, 4));
  const auto reports = engine.on_bars({bar(100, 100, 100, 100, 2 * HOUR)});
  CHECK(reports.size() == 1);
  CHECK_NEAR(reports[0].last_quantity, 2.0);
  CHECK_NEAR(reports[0].last_price, 101.0);
  CHECK_NEAR(reports[0].commission, 6.0);
}

void sdk_indicators_and_data_events() {
  using namespace gammatrade::sdk;

  SMA sma(3);
  EMA ema(3);
  RSI rsi(3);
  BollingerBands bb(3, 2.0);
  MACD macd(2, 4, 2);
  ROC roc(2);
  for (double p : {10.0, 12.0, 14.0, 16.0, 18.0, 20.0}) {
    sma.update(p);
    ema.update(p);
    rsi.update(p);
    bb.update(p);
    macd.update(p);
    roc.update(p);
  }
  CHECK(sma.ready() && ema.ready() && rsi.ready() && bb.ready() && macd.ready() && roc.ready());
  CHECK_NEAR(*sma.value(), 18.0);
  CHECK_NEAR(*sma.previous(), 16.0);
  CHECK_NEAR(*rsi.value(), 100.0);
  CHECK_NEAR(*bb.middle(), 18.0);
  CHECK(*bb.upper() > *bb.middle() && *bb.lower() < *bb.middle());
  CHECK_NEAR(*roc.value(), 25.0);

  ATR atr(2);
  Donchian donchian(2);
  BarResampler resampler(2 * HOUR);
  GtBar b1{"BTC/USD", 100, 105, 95, 102, 10, HOUR};
  GtBar b2{"BTC/USD", 102, 110, 100, 108, 20, 2 * HOUR};
  GtBar b3{"BTC/USD", 108, 115, 106, 112, 15, 3 * HOUR};
  atr.update(b1);
  atr.update(b2);
  atr.update(b3);
  CHECK(atr.ready() && *atr.value() > 0.0);
  donchian.update(b1);
  donchian.update(b2);
  donchian.update(b3);
  CHECK(donchian.ready());
  CHECK_NEAR(*donchian.upper(), 110.0);
  CHECK_NEAR(*donchian.lower(), 95.0);

  CHECK(!resampler.update(b1).has_value());
  auto merged = resampler.update(b2);
  CHECK(merged.has_value());
  CHECK_NEAR(merged->open, 100.0);
  CHECK_NEAR(merged->high, 110.0);
  CHECK_NEAR(merged->low, 95.0);
  CHECK_NEAR(merged->close, 108.0);
  CHECK_NEAR(merged->volume, 30.0);

  GtDataField fields[2] = {{"temperature_celsius", 28.5, nullptr}, {"region", 0.0, "us-east"}};
  GtDataEvent raw{"open_meteo", 123456, fields, 2};
  DataEvent ev(raw);
  CHECK(ev.source() == "open_meteo");
  CHECK(ev.timestamp_ms() == 123456);
  CHECK(ev.has("temperature_celsius"));
  CHECK_NEAR(ev.get("temperature_celsius"), 28.5);
  CHECK(ev.text("region") == "us-east");
  CHECK_NEAR(ev.get("missing", -1.0), -1.0);
}

void lock_free_spsc_and_shm_ipc() {
  using namespace gammatrade::ipc;
  constexpr int COUNT = 20000;
  SpscRing<int, 1024> ring;
  LatencyRecorder rec(COUNT);
  int64_t sum = 0;

  std::thread consumer([&]() {
    int val = 0;
    for (int i = 0; i < COUNT;) {
      if (ring.try_pop(val)) {
        CHECK(val == i);
        sum += val;
        ++i;
      }
    }
  });
  for (int i = 0; i < COUNT; ++i) {
    const int64_t t0 = LatencyRecorder::now_ns();
    while (!ring.try_push(i)) {
    }
    rec.record(LatencyRecorder::now_ns() - t0);
  }
  consumer.join();
  CHECK(sum == static_cast<int64_t>(COUNT - 1) * COUNT / 2);
  const LatencySummary stats = rec.summarize();
  CHECK(stats.samples == COUNT && stats.p99_ns >= stats.p50_ns);

  // Cross-process shared-memory SPSC channel round-trip
  const std::string ch = "gammatrade_test_shm_" + std::to_string(LatencyRecorder::now_ns() & 0xFFFFF);
  ShmSpscChannel<int64_t, 64> writer(ch, true);
  ShmSpscChannel<int64_t, 64> reader(ch, false);
  for (int64_t k = 1; k <= 32; ++k) {
    CHECK(writer.try_push(k * 7));
  }
  for (int64_t k = 1; k <= 32; ++k) {
    int64_t out = 0;
    CHECK(reader.try_pop(out));
    CHECK(out == k * 7);
  }
}

void l2_order_book_and_depth_walking() {
  OrderBook ob;
  ob.symbol = BTC;
  ob.timestamp_ms = 1000;
  ob.bids = {{99.5, 2.0}, {100.0, 1.0}};  // unsorted intentionally to test normalize()
  ob.asks = {{102.0, 3.0}, {101.0, 2.0}};

  Engine engine(no_costs(100000.0));
  engine.on_book(ob);

  const OrderBook *stored = engine.order_book(BTC);
  CHECK(stored != nullptr);
  CHECK_NEAR(stored->best_bid(), 100.0);
  CHECK_NEAR(stored->best_ask(), 101.0);
  CHECK_NEAR(stored->mid_price(), 100.5);
  CHECK_NEAR(stored->imbalance(2), (3.0 - 5.0) / 8.0);

  // Buy 4 units: should walk 2 @ 101.0 + 2 @ 102.0 => VWAP = 101.5
  const Report rep = engine.submit(make("l2_buy", Side::BUY, 4.0));
  CHECK(rep.status == OrderStatus::FILLED);
  CHECK_NEAR(rep.average_price, 101.5);

  Report ignored;
  // Two levels hold 5 units, so the rest of a larger order waits
  const Report large = engine.submit(make("l2_large", Side::BUY, 8.0));
  CHECK(large.status == OrderStatus::PARTIAL_FILL);
  CHECK_NEAR(large.filled_quantity, 5.0);
  engine.cancel("l2_large", ignored);

  // A limit order pays what the levels cost, and takes nothing above its limit
  const Report limited = engine.submit(make("l2_limit", Side::BUY, 4.0, OrderType::LIMIT, 101.0));
  CHECK(limited.status == OrderStatus::PARTIAL_FILL);
  CHECK_NEAR(limited.filled_quantity, 2.0);
  CHECK_NEAR(limited.average_price, 101.0);
  engine.cancel("l2_limit", ignored);
  const Report crossing = engine.submit(make("l2_cross", Side::BUY, 4.0, OrderType::LIMIT, 110.0));
  CHECK(crossing.status == OrderStatus::FILLED);
  CHECK_NEAR(crossing.average_price, 101.5);
}

void fix44_codec_and_session() {
  using namespace gammatrade::fix;
  FixSession session({"CLIENT1", "BROKER1", 30});
  const FixMessage logon = session.make_logon(1700000000000LL, true);
  const std::string wire = logon.encode();

  FixMessage parsed;
  std::string err;
  CHECK(FixMessage::parse(wire, parsed, err));
  CHECK(parsed.msg_type() == "A");
  CHECK(parsed.get(49).value_or("") == "CLIENT1");

  std::string bad = wire;
  bad[bad.size() - 2] = (bad[bad.size() - 2] == '0') ? '1' : '0';
  CHECK(!FixMessage::parse(bad, parsed, err));

  Order o = make("cl_42", Side::BUY, 2.5, OrderType::LIMIT, 64250.5);
  const std::string nos_wire = session.make_new_order(o, 1700000001000LL).encode();
  CHECK(FixMessage::parse(nos_wire, parsed, err));
  CHECK(parsed.msg_type() == "D");
  CHECK(parsed.get(11).value_or("") == "cl_42");
  CHECK_NEAR(parsed.get_double(44).value_or(0.0), 64250.5);

  FixMessage ack;
  ack.set(35, "A");
  ack.set(49, "BROKER1");
  ack.set(56, "CLIENT1");
  ack.set_int(34, 1);
  auto act1 = session.on_message(ack, 1700000002000LL);
  CHECK(!act1.sequence_gap && session.logged_on());

  FixMessage spoof;
  spoof.set(35, "0");
  spoof.set(49, "WRONG_BROKER");
  spoof.set(56, "CLIENT1");
  spoof.set_int(34, 2);
  auto act_spoof = session.on_message(spoof, 1700000002500LL);
  CHECK(act_spoof.comp_id_mismatch && act_spoof.rejected);

  FixMessage exec;
  exec.set(35, "8");
  exec.set(49, "BROKER1");
  exec.set(56, "CLIENT1");
  exec.set_int(34, 2);
  exec.set(11, "cl_42");
  exec.set(37, "EX99");
  exec.set(55, BTC);
  exec.set(54, "1");
  exec.set(39, "2");
  exec.set(150, "2");
  exec.set_double(38, 2.5);
  exec.set_double(14, 2.5);
  exec.set_double(6, 64250.0);
  exec.set_double(32, 2.5);
  exec.set_double(31, 64250.0);
  auto act2 = session.on_message(exec, 1700000003000LL);
  CHECK(act2.report.has_value());
  CHECK(act2.report->status == OrderStatus::FILLED);
  CHECK_NEAR(act2.report->average_price, 64250.0);

  FixMessage gap_msg;
  gap_msg.set(35, "0");
  gap_msg.set(49, "BROKER1");
  gap_msg.set(56, "CLIENT1");
  gap_msg.set_int(34, 5);
  auto act3 = session.on_message(gap_msg, 1700000004000LL);
  CHECK(act3.sequence_gap && act3.reply.has_value());
  CHECK(act3.reply->msg_type() == "2");  // ResendRequest
  CHECK(act3.reply->get_int(7).value_or(0) == 3);
  CHECK(act3.reply->get_int(16).value_or(-1) == 0);  // EndSeqNo=0 (infinity per FIX 4.4)
}

void instrument_quantization_amend_and_post_only() {
  EngineConfig cfg = no_costs(100000.0);
  Engine engine(cfg);
  InstrumentSpec spec;
  spec.symbol = BTC;
  spec.tick_size = 0.5;
  spec.lot_size = 0.01;
  spec.min_notional = 50.0;
  spec.maker_fee_bps = 1.0;
  spec.taker_fee_bps = 10.0;
  engine.register_instrument(spec);

  OrderBook ob;
  ob.symbol = BTC;
  ob.timestamp_ms = 1000;
  ob.sequence = 1;
  ob.bids = {{100.0, 5.0}, {99.5, 10.0}};
  ob.asks = {{101.0, 5.0}, {101.5, 10.0}};
  engine.on_book(ob);

  Order tiny = make("tiny", Side::BUY, 0.1, OrderType::LIMIT, 100.0);
  tiny.created_ms = 1000;
  CHECK(engine.submit(tiny).reject_reason == RejectReason::MIN_NOTIONAL);

  Order cross = make("cross", Side::BUY, 1.0, OrderType::LIMIT, 101.0);
  cross.post_only = true;
  cross.created_ms = 1000;
  CHECK(engine.submit(cross).reject_reason == RejectReason::POST_ONLY);

  Order resting = make("rest1", Side::BUY, 1.007, OrderType::LIMIT, 100.24);
  resting.post_only = true;
  resting.created_ms = 1000;
  Report rep = engine.submit(resting);
  CHECK(rep.status == OrderStatus::SUBMITTED);
  CHECK_NEAR(rep.quantity, 1.00);
  CHECK_NEAR(engine.open_orders().at(0).limit_price, 100.0);

  Report am_rep;
  CHECK(engine.amend_order("rest1", 0.759, 0.0, 0.0, am_rep));
  CHECK_NEAR(am_rep.quantity, 0.75);
  CHECK(am_rep.message == "amended");

  Report bad_am;
  CHECK(!engine.amend_order("rest1", 0.0, 101.5, 0.0, bad_am));
  CHECK(bad_am.reject_reason == RejectReason::POST_ONLY);
}

void incremental_l2_deltas_gap_and_queue_priority() {
  Engine engine(no_costs(100000.0));
  OrderBook ob;
  ob.symbol = BTC;
  ob.timestamp_ms = 1000;
  ob.sequence = 10;
  ob.bids = {{100.0, 10.0}};
  ob.asks = {{101.0, 10.0}};
  engine.on_book(ob);

  Order o = make("q1", Side::BUY, 1.0, OrderType::LIMIT, 100.0);
  o.created_ms = 1000;
  CHECK(engine.submit(o).status == OrderStatus::SUBMITTED);

  bool gap = false;
  auto r1 = engine.apply_book_delta(BTC, Side::BUY, 100.0, 4.0, 11, 1100, gap);
  CHECK(!gap && r1.empty());

  auto r_dup = engine.apply_book_delta(BTC, Side::BUY, 100.0, 0.0, 11, 1150, gap);
  CHECK(!gap && r_dup.empty());

  auto r2 = engine.apply_book_delta(BTC, Side::BUY, 100.0, 0.0, 15, 1200, gap);
  CHECK(gap && r2.empty());
  auto r3 = engine.apply_book_delta(BTC, Side::SELL, 100.0, 2.0, 16, 1300, gap);
  CHECK(!gap && !r3.empty() && r3[0].status == OrderStatus::FILLED);
}

void risk_price_collar_and_stale_data_kill_switch() {
  RiskConfig risk;
  risk.max_price_deviation_pct = 0.05;
  risk.max_staleness_ms = 2000;
  Engine engine(no_costs(100000.0), risk);
  engine.on_tick({BTC, 100.0, 99.5, 100.5, 10000});

  Order fat = make("fat", Side::BUY, 1.0, OrderType::LIMIT, 120.0);
  fat.created_ms = 10500;
  CHECK(engine.submit(fat).reject_reason == RejectReason::PRICE_COLLAR);

  Order ok = make("ok", Side::BUY, 1.0, OrderType::MARKET);
  ok.created_ms = 10500;
  CHECK(engine.submit(ok).status == OrderStatus::FILLED);

  Order stale = make("stale", Side::BUY, 1.0, OrderType::MARKET);
  stale.created_ms = 15000;
  CHECK(engine.submit(stale).reject_reason == RejectReason::STALE_DATA);

  Order exit_ord = make("exit", Side::SELL, 1.0, OrderType::MARKET);
  exit_ord.reduce_only = true;
  exit_ord.created_ms = 15000;
  CHECK(engine.submit(exit_ord).status == OrderStatus::FILLED);
}

void fix44_full_session_and_fuzz_parser() {
  using namespace gammatrade::fix;
  FixSession session({"CLIENT", "EXCH", 30});
  (void)session.make_logon(1000, true);  // seq 1 (admin)
  Order ord = make("ord-1", Side::BUY, 2.0, OrderType::LIMIT, 50000.0);
  ord.post_only = true;
  FixMessage nos = session.make_new_order(ord, 1100);  // seq 2 (app)
  CHECK(nos.get(18).value_or("") == "6");              // post-only ExecInst
  FixMessage rep = session.make_replace(ord, "rep-1", 1200);  // seq 3 (app)
  CHECK(rep.msg_type() == "G" && rep.get(41).value_or("") == "ord-1");
  FixMessage st = session.make_status_request("ord-1", BTC, Side::BUY, 1300);  // seq 4
  CHECK(st.msg_type() == "H");

  FixMessage ack;
  ack.set(35, "A");
  ack.set(49, "EXCH");
  ack.set(56, "CLIENT");
  ack.set_int(34, 1);
  session.on_message(ack, 1400);

  FixMessage tr;
  tr.set(35, "1");
  tr.set(49, "EXCH");
  tr.set(56, "CLIENT");
  tr.set_int(34, 2);
  tr.set(112, "PING99");
  auto tr_act = session.on_message(tr, 1500);
  CHECK(tr_act.reply.has_value() && tr_act.reply->msg_type() == "0");
  CHECK(tr_act.reply->get(112).value_or("") == "PING99");

  FixMessage rr;
  rr.set(35, "2");
  rr.set(49, "EXCH");
  rr.set(56, "CLIENT");
  rr.set_int(34, 3);
  rr.set_int(7, 1);
  rr.set_int(16, 3);
  auto rr_act = session.on_message(rr, 1600);
  CHECK(rr_act.replies.size() == 3);
  CHECK(rr_act.replies[0].msg_type() == "4" && rr_act.replies[0].get(123).value_or("") == "Y");
  CHECK(rr_act.replies[1].msg_type() == "D" && rr_act.replies[1].get(43).value_or("") == "Y");
  const std::string replay_wire = rr_act.replies[1].encode();
  CHECK(replay_wire.find("\x01" "43=Y\x01") < replay_wire.find("\x01" "11="));
  CHECK(replay_wire.find("\x01" "122=") < replay_wire.find("\x01" "11="));
  CHECK(rr_act.replies[2].msg_type() == "G" && rr_act.replies[2].get(43).value_or("") == "Y");

  // Binary-safe RawData (95/96) containing embedded SOH bytes
  FixMessage raw_msg;
  raw_msg.set(35, "B");
  const std::string bin_payload = std::string("AB") + '\x01' + "CD" + '\x01' + "E";
  raw_msg.set_int(95, static_cast<int64_t>(bin_payload.size()));
  raw_msg.set(96, bin_payload);
  const std::string wire = raw_msg.encode();
  FixMessage parsed;
  std::string err;
  CHECK(FixMessage::parse(wire, parsed, err));
  CHECK(parsed.get(96).value_or("") == bin_payload);

  // 500 random byte inputs must never crash parse()
  std::mt19937 rng(2026);
  for (int i = 0; i < 500; ++i) {
    std::string garbage;
    const size_t len = rng() % 128;
    garbage.resize(len);
    for (size_t j = 0; j < len; ++j) {
      garbage[j] = static_cast<char>(rng() % 256);
    }
    FixMessage tmp;
    std::string ferr;
    (void)FixMessage::parse(garbage, tmp, ferr);
  }
}

void check_amend_does_not_use_rate_limit() {
  RiskConfig risk;
  risk.max_orders_per_second = 3;
  Engine engine(no_costs(), risk);
  auto rule = std::make_shared<OnlySmall>();
  engine.add_risk_rule(rule);
  engine.on_bars({bar(100, 100, 100, 100, HOUR)});
  Order o1 = make("a", Side::BUY, 1, OrderType::LIMIT, 100);
  o1.post_only = true;
  o1.created_ms = HOUR;
  CHECK(engine.submit(o1).status == OrderStatus::SUBMITTED);
  Report too_big;
  CHECK(!engine.check_amend("a", 5.0, 100, 0, too_big));
  CHECK(too_big.reject_reason == RejectReason::RULE);
  CHECK(!engine.amend_order("a", 5.0, 100, 0, too_big));
  CHECK(too_big.reject_reason == RejectReason::RULE);
  for (int i = 0; i < 5; ++i) {
    Report r;
    CHECK(engine.check_amend("a", 0.5, 100, 0, r));
  }
  Report ar;
  CHECK(engine.amend_order("a", 0.5, 100, 0, ar));
  CHECK(ar.reject_reason == RejectReason::NONE);
  Order o2 = make("b", Side::BUY, 1, OrderType::LIMIT, 88);
  o2.created_ms = HOUR;
  CHECK(engine.submit(o2).status == OrderStatus::SUBMITTED);

  // Stale FIX 4.4 amends (35=G > 15s old) are gap-filled rather than resent after an outage.
  gammatrade::fix::FixSession fs({"CLI", "EXCH", 30});
  fs.make_logon(1000, false);
  fs.make_replace(o1, "a_v2", 2000);
  gammatrade::fix::FixMessage rr;
  rr.set(35, "2");
  rr.set(49, "EXCH");
  rr.set(56, "CLI");
  rr.set_int(34, 1);
  rr.set_int(7, 2);
  rr.set_int(16, 2);
  const auto act = fs.on_message(rr, 70'000);  // 68s later
  CHECK(!act.replies.empty());
  CHECK(act.replies.front().msg_type() == "4");  // SequenceReset-GapFill, not 35=G
}

void resampler_gap_fix_precision_and_window_drift() {
  using namespace gammatrade::sdk;
  // BarResampler must not drop bucket 0 when a gap lands on bucket 1's boundary.
  BarResampler r1(2 * HOUR);
  GtBar b1{"AAA", 100, 105, 95, 102, 10, HOUR};
  GtBar b2{"AAA", 102, 110, 100, 108, 20, 4 * HOUR};  // skipped 2h and 3h; lands on boundary
  auto all1 = r1.update_all(b1);
  CHECK(all1.empty());
  auto all2 = r1.update_all(b2);
  CHECK(all2.size() == 2);
  CHECK(all2[0].timestamp_ms == 2 * HOUR);
  CHECK(all2[1].timestamp_ms == 4 * HOUR);

  BarResampler r2(2 * HOUR);
  CHECK(!r2.update(b1).has_value());
  auto first = r2.update(b2);
  CHECK(first.has_value() && first->timestamp_ms == 2 * HOUR);
  auto second = r2.flush();
  CHECK(second.has_value() && second->timestamp_ms == 4 * HOUR);

  // FIX set_double preserves tiny sub-cent prices beyond 8 decimals
  gammatrade::fix::FixMessage msg;
  msg.set_double(44, 0.0000012345);
  CHECK(msg.get(44).has_value() && *msg.get(44) == "0.0000012345");
  msg.set_double(38, 100.1);
  CHECK(msg.get(38).has_value() && *msg.get(38) == "100.1");

  // Window::mean() matches exact cent sum without floating-point drift on cent-rounded prices
  SMA sma(20);
  int cents[200];
  for (int i = 0; i < 200; ++i) {
    cents[i] = 10000 + 7 * (i % 13) - 3 * (i % 7);
    sma.update(static_cast<double>(cents[i]) / 100.0);
  }
  int exact_cents = 0;
  for (int i = 180; i < 200; ++i) exact_cents += cents[i];
  const double exact = static_cast<double>(exact_cents) / 2000.0;
  CHECK(*sma.value() == exact);
}

}  // namespace

int main() {
#define TEST(name) {#name, name}
  const std::vector<std::pair<std::string, std::function<void()>>> tests = {
      TEST(market_orders_wait_for_the_next_open),
      TEST(market_orders_fill_at_once_on_ticks),
      TEST(paper_orders_wait_for_the_next_price),
      TEST(costs_are_charged),
      TEST(limits_use_the_bar_range),
      TEST(stops_fill_at_the_open_after_a_gap),
      TEST(stop_limits_rest_when_the_limit_is_missed),
      TEST(a_stop_loss_beats_a_take_profit_in_the_same_bar),
      TEST(a_take_profit_closes_a_short),
      TEST(a_trailing_stop_follows_the_high),
      TEST(a_target_before_the_entry_does_not_count),
      TEST(volume_limits_split_an_order),
      TEST(orders_cannot_spend_more_than_the_account_has),
      TEST(an_order_shrinks_if_the_open_is_too_expensive),
      TEST(money_moves_between_symbols_in_one_bar),
      TEST(selling_never_goes_short_by_accident),
      TEST(a_halt_only_lets_positions_close),
      TEST(a_daily_loss_ends_at_midnight),
      TEST(each_limit_has_its_own_reason),
      TEST(time_in_force),
      TEST(cancelling),
      TEST(live_orders_follow_the_venue),
      TEST(restarting_keeps_everything),
      TEST(coins_kept_as_a_fee_count_as_commission),
      TEST(the_books_always_balance),
      TEST(now_or_never_means_the_next_open),
      TEST(day_orders_get_at_least_one_bar),
      TEST(a_restart_keeps_the_daily_halt),
      TEST(late_prices_do_not_end_the_daily_halt),
      TEST(late_commission_is_booked),
      TEST(exits_on_the_wrong_side_are_refused),
      TEST(a_margin_call_comes_before_the_account_is_gone),
      TEST(borrowing_costs_money),
      TEST(late_orders_miss_the_next_open),
      TEST(rules_refuse_entries_but_never_exits),
      TEST(execution_models_decide_price_fee_and_size),
      TEST(sdk_indicators_and_data_events),
      TEST(lock_free_spsc_and_shm_ipc),
      TEST(l2_order_book_and_depth_walking),
      TEST(fix44_codec_and_session),
      TEST(instrument_quantization_amend_and_post_only),
      TEST(incremental_l2_deltas_gap_and_queue_priority),
      TEST(risk_price_collar_and_stale_data_kill_switch),
      TEST(fix44_full_session_and_fuzz_parser),
      TEST(check_amend_does_not_use_rate_limit),
      TEST(resampler_gap_fix_precision_and_window_drift),
  };
  int failed = 0;
  for (const auto &[name, test] : tests) {
    try {
      test();
      std::cout << "ok    " << name << '\n';
    } catch (const std::exception &error) {
      ++failed;
      std::cout << "FAIL  " << name << ": " << error.what() << '\n';
    }
  }
  std::cout << tests.size() - static_cast<size_t>(failed) << " of " << tests.size() << " passed\n";
  return failed;
}
