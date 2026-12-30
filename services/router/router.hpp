#pragma once

#include "gammatrade.pb.h"
#include "gammatrade/risk_manager.hpp"

#include <cstdint>
#include <functional>
#include <map>
#include <optional>
#include <memory>
#include <string>
#include <vector>

namespace gammatrade::router {

// Creates rules for one account. Rules can remember things, so each account gets its own.
using RuleFactory = std::function<std::vector<std::shared_ptr<core::RiskRule>>()>;

// From "rules.so:daily_entries:most=3;other.so:name". Throws std::runtime_error if one can't be used.
RuleFactory read_rules(const std::string &specs);

// Checks the orders of all strategies against the limits of the whole account. Each strategy
// also has limits of its own, but only the router sees what they add up to.
//
// It knows nothing about Redis, so that it can be tested without one.
class Router {
public:
  explicit Router(const core::RiskConfig &limits, RuleFactory rules = nullptr)
      : limits_(limits), rules_(std::move(rules)) {}

  // Why an order can't be sent, or an empty string if it can. `account` is the latest state
  // of the order's venue, if there is one.
  std::string check(const OrderRequest &order, const std::optional<Account> &account,
                    const std::string &manual_halt, int64_t now_ms);

  // Orders that were approved count towards the limits until they are done
  void add_in_flight(const OrderRequest &order);
  void on_update(const OrderUpdate &update);

  void restore_peak(const std::string &venue, double peak_equity);
  double peak_equity(const std::string &venue) { return venue_state(venue).risk.peak_equity(); }
  // Trade again after a limit was hit, with the current equity as the new starting point. Also
  // counts for venues whose first order since a restart is still to come.
  void resume(int64_t now_ms);

private:
  struct VenueState {
    core::RiskManager risk;
    double last_equity = 0.0;
    double resumed_equity = 0.0;  // replaces the equity at the start of the day...
    int64_t resumed_day = -1;     // ...on this day
    int64_t day = -1;
  };
  struct InFlight {
    std::string venue;
    std::string symbol;
    double signed_quantity = 0.0;
    double price = 0.0;
    double open_part = 1.0;
    int32_t order_type = 0;
    double limit_price = 0.0;
  };

  VenueState &venue_state(const std::string &venue);

  core::RiskConfig limits_;
  RuleFactory rules_;
  int64_t resumed_day_ = -1;
  std::map<std::string, VenueState> venues_;
  std::map<std::string, InFlight> in_flight_;
};

}  // namespace gammatrade::router
