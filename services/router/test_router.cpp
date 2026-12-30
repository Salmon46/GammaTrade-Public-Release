#include "router.hpp"

#include <functional>
#include <iostream>
#include <stdexcept>
#include <vector>

using namespace gammatrade;
using router::Router;

namespace {

#define CHECK(condition)                                                              \
  do {                                                                                \
    if (!(condition)) {                                                               \
      throw std::runtime_error("line " + std::to_string(__LINE__) + ": " #condition); \
    }                                                                                 \
  } while (false)

constexpr int64_t NOW = 1'800'000'000'000;

core::RiskConfig no_limits() { return {}; }

OrderRequest order(const std::string &id, int side, double quantity, const std::string &symbol = "BTC/USD") {
  OrderRequest o;
  o.set_client_order_id(id);
  o.set_venue("paper");
  o.set_symbol(symbol);
  o.set_side(side);
  o.set_quantity(quantity);
  o.set_reference_price(100);
  o.set_sent_ms(NOW);
  return o;
}

Account account(double equity, double held = 0.0) {
  Account a;
  a.set_venue("paper");
  a.set_equity(equity);
  a.set_timestamp_ms(NOW);
  a.set_day_start_equity(equity);
  if (held != 0.0) {
    (*a.mutable_positions())["BTC/USD"] = held;
    a.set_exposure(held * 100);
  }
  return a;
}

bool contains(const std::string &text, const std::string &part) { return text.find(part) != std::string::npos; }

void approves_a_normal_order() {
  Router r(no_limits());
  CHECK(r.check(order("a", 1, 5), account(1000), "", NOW).empty());
}

void refuses_old_orders_and_missing_venues() {
  Router r(no_limits());
  CHECK(contains(r.check(order("a", 1, 1), account(1000), "", NOW + 20'000), "too old"));
  CHECK(contains(r.check(order("a", 1, 1), std::nullopt, "", NOW), "no execution service"));
  Account stale = account(1000);
  stale.set_timestamp_ms(NOW - 120'000);
  CHECK(contains(r.check(order("a", 1, 1), stale, "", NOW), "no execution service"));
}

void strategies_cannot_spend_the_same_money_twice() {
  Router r(no_limits());
  CHECK(r.check(order("a", 1, 6), account(1000), "", NOW).empty());
  r.add_in_flight(order("a", 1, 6));
  CHECK(contains(r.check(order("b", 1, 6, "ETH/USD"), account(1000), "", NOW), "available"));

  // Once it is done, only the account counts
  OrderUpdate update;
  update.set_client_order_id("a");
  update.set_status(static_cast<int>(core::OrderStatus::CANCELLED));
  r.on_update(update);
  CHECK(r.check(order("b", 1, 6, "ETH/USD"), account(1000), "", NOW).empty());
}

void partly_filled_orders_count_with_the_rest() {
  Router r(no_limits());
  r.add_in_flight(order("a", 1, 8));
  OrderUpdate update;
  update.set_client_order_id("a");
  update.set_status(static_cast<int>(core::OrderStatus::PARTIAL_FILL));
  update.set_quantity(8);
  update.set_filled_quantity(4);
  r.on_update(update);
  // 4 held, 4 on their way, so 2 are left
  CHECK(r.check(order("b", 1, 2, "ETH/USD"), account(1000, 4), "", NOW).empty());
  CHECK(!r.check(order("c", 1, 3, "ETH/USD"), account(1000, 4), "", NOW).empty());
}

void limits_the_number_of_positions() {
  core::RiskConfig limits;
  limits.max_positions = 1;
  Router r(limits);
  CHECK(r.check(order("a", 1, 1), account(1000, 1), "", NOW).empty());
  CHECK(!r.check(order("a", 1, 1, "ETH/USD"), account(1000, 1), "", NOW).empty());
}

void daily_loss_stops_new_positions_but_not_closing() {
  core::RiskConfig limits;
  limits.max_daily_loss = 0.05;
  Router r(limits);
  Account down = account(940, 5);
  down.set_day_start_equity(1000);
  CHECK(contains(r.check(order("a", 1, 1), down, "", NOW), "halted"));
  CHECK(r.check(order("b", 2, 5), down, "", NOW).empty());

  r.resume(NOW);
  CHECK(r.check(order("c", 1, 1), down, "", NOW).empty());
}

void drawdown_survives_a_restart() {
  core::RiskConfig limits;
  limits.max_drawdown = 0.2;
  Router r(limits);
  r.restore_peak("paper", 2000);
  CHECK(contains(r.check(order("a", 1, 1), account(1000), "", NOW), "from the peak"));
}

void manual_halt() {
  Router r(no_limits());
  CHECK(contains(r.check(order("a", 1, 1), account(1000, 5), "maintenance", NOW), "maintenance"));
  CHECK(r.check(order("b", 2, 5), account(1000, 5), "maintenance", NOW).empty());
}

void selling_twice_is_not_closing() {
  Router r(no_limits());
  CHECK(r.check(order("a", 2, 5), account(1000, 5), "", NOW).empty());
  r.add_in_flight(order("a", 2, 5));
  CHECK(!r.check(order("b", 2, 5), account(1000, 5), "", NOW).empty());
  // Exits always get through
  OrderRequest exit = order("c", 2, 5);
  exit.set_reduce_only(true);
  CHECK(r.check(exit, account(1000, 5), "", NOW).empty());
}

void rounded_fees_do_not_block_an_exit() {
  Router r(no_limits());
  OrderRequest exit = order("a", 2, 0.012314813805);
  exit.set_reduce_only(true);
  CHECK(r.check(exit, account(1000, 0.012314813), "", NOW).empty());
  CHECK(r.check(exit, account(1000, 0.012314813), "maintenance", NOW).empty());
  exit.set_quantity(0.02);
  CHECK(!r.check(exit, account(1000, 0.012314813), "", NOW).empty());
}

void resuming_counts_before_the_first_order() {
  core::RiskConfig limits;
  limits.max_daily_loss = 0.05;
  Router r(limits);
  r.resume(NOW);
  Account down = account(940);
  down.set_day_start_equity(1000);
  CHECK(r.check(order("a", 1, 1), down, "", NOW).empty());
}

class CountsOrders : public core::RiskRule {
public:
  std::string check(const core::Order &, double, const core::AccountView &) override {
    return ++count_ > 1 ? "one is enough" : "";
  }

private:
  int count_ = 0;
};

void rules_apply_to_each_account() {
  Router r(no_limits(), [] {
    return std::vector<std::shared_ptr<core::RiskRule>>{std::make_shared<CountsOrders>()};
  });
  CHECK(r.check(order("a", 1, 1), account(1000), "", NOW).empty());
  CHECK(contains(r.check(order("b", 1, 1), account(1000), "", NOW), "one is enough"));
  OrderRequest other = order("c", 1, 1);
  other.set_venue("other");
  CHECK(r.check(other, account(1000), "", NOW).empty());
  CHECK(r.check(order("d", 2, 1), account(1000, 1), "", NOW).empty());  // closing always works
}

void wrong_rules_stop_the_start() {
  router::read_rules("");
  for (const char *wrong : {"rules.so", "/nowhere/rules.so:name"}) {
    bool refused = false;
    try {
      router::read_rules(wrong);
    } catch (const std::runtime_error &) {
      refused = true;
    }
    CHECK(refused);
  }
}

void self_trade_prevention_only_blocks_crossing_orders() {
  Router r(no_limits());

  // Resting stop-loss sell from strategy A does not block a market buy from strategy B.
  OrderRequest stop_loss = order("sl-a", 2, 1);
  stop_loss.set_type(static_cast<int>(core::OrderType::STOP));
  stop_loss.set_stop_price(90);
  stop_loss.set_reduce_only(true);
  r.add_in_flight(stop_loss);
  CHECK(r.check(order("buy-b", 1, 1), account(1000, 1), "", NOW).empty());

  OrderRequest high_sell = order("sell-150", 2, 1);
  high_sell.set_type(static_cast<int>(core::OrderType::LIMIT));
  high_sell.set_limit_price(150);
  r.add_in_flight(high_sell);
  CHECK(r.check(order("mkt-buy-100", 1, 1), account(1000, 1), "", NOW).empty());
  OrderRequest buy_105 = order("buy-105", 1, 1);
  buy_105.set_type(static_cast<int>(core::OrderType::LIMIT));
  buy_105.set_limit_price(105);
  CHECK(r.check(buy_105, account(1000, 1), "", NOW).empty());

  OrderRequest buy_150 = order("buy-150", 1, 1);
  buy_150.set_type(static_cast<int>(core::OrderType::LIMIT));
  buy_150.set_limit_price(150);
  CHECK(contains(r.check(buy_150, account(1000, 1), "", NOW), "self-trade prevention"));

  OrderRequest mkt_buy_150 = order("mkt-buy-150", 1, 1);
  mkt_buy_150.set_reference_price(150);
  CHECK(contains(r.check(mkt_buy_150, account(1000, 1), "", NOW), "self-trade prevention"));

  // A resting sell just above last price (100.01 vs last 100.00) blocks a market buy too.
  OrderRequest near_sell = order("sell-100-01", 2, 1, "ETH/USD");
  near_sell.set_type(static_cast<int>(core::OrderType::LIMIT));
  near_sell.set_limit_price(100.01);
  r.add_in_flight(near_sell);
  OrderRequest mkt_buy_eth = order("mkt-buy-eth", 1, 1, "ETH/USD");
  mkt_buy_eth.set_reference_price(100.00);
  CHECK(contains(r.check(mkt_buy_eth, account(1000, 1), "", NOW), "self-trade prevention"));

  OrderRequest close_buy = order("close-buy", 1, 1);
  close_buy.set_reference_price(150);
  close_buy.set_reduce_only(true);
  CHECK(r.check(close_buy, account(1000, -1), "", NOW).empty());
}

}  // namespace

int main() {
#define TEST(name) {#name, name}
  const std::vector<std::pair<std::string, std::function<void()>>> tests = {
      TEST(approves_a_normal_order),
      TEST(refuses_old_orders_and_missing_venues),
      TEST(strategies_cannot_spend_the_same_money_twice),
      TEST(partly_filled_orders_count_with_the_rest),
      TEST(limits_the_number_of_positions),
      TEST(daily_loss_stops_new_positions_but_not_closing),
      TEST(drawdown_survives_a_restart),
      TEST(manual_halt),
      TEST(selling_twice_is_not_closing),
      TEST(rounded_fees_do_not_block_an_exit),
      TEST(resuming_counts_before_the_first_order),
      TEST(rules_apply_to_each_account),
      TEST(wrong_rules_stop_the_start),
      TEST(self_trade_prevention_only_blocks_crossing_orders),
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
  return failed;
}
