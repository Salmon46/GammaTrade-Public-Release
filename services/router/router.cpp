#include "router.hpp"

#include "gammatrade/plugins.hpp"

#include <algorithm>
#include <cmath>
#include <set>
#include <sstream>
#include <stdexcept>

namespace gammatrade::router {
namespace {

// Better no trade than one at a price from minutes ago, after a service was down
constexpr int64_t MAX_ORDER_AGE_MS = 15'000;
constexpr int64_t MAX_ACCOUNT_AGE_MS = 60'000;
constexpr int64_t DAY_MS = 86'400'000;

}  // namespace

Router::VenueState &Router::venue_state(const std::string &venue) {
  const auto [found, is_new] = venues_.try_emplace(venue, VenueState{core::RiskManager(limits_)});
  if (is_new && rules_) {
    for (auto &rule : rules_()) {
      found->second.risk.add_rule(std::move(rule));
    }
  }
  return found->second;
}

RuleFactory read_rules(const std::string &specs) {
  std::vector<std::pair<std::vector<GtPluginInfo>, std::string>> found;
  std::istringstream all(specs);
  for (std::string spec; std::getline(all, spec, ';');) {
    spec.erase(0, spec.find_first_not_of(' '));
    if (spec.empty()) {
      continue;
    }
    const size_t colon = spec.find(':');
    if (colon == std::string::npos) {
      throw std::runtime_error("write a rule as library.so:name or library.so:name:limit=3, not " + spec);
    }
    found.emplace_back(core::load_library(spec.substr(0, colon)), spec.substr(colon + 1));
  }
  RuleFactory create = [found] {
    std::vector<std::shared_ptr<core::RiskRule>> rules;
    for (const auto &[plugins, spec] : found) {
      rules.push_back(core::create_risk_rule(plugins, spec));
    }
    return rules;
  };
  create();  // fails now, and not at the first order
  return create;
}

std::string Router::check(const OrderRequest &order, const std::optional<Account> &account,
                          const std::string &manual_halt, int64_t now_ms) {
  if (now_ms - order.sent_ms() > MAX_ORDER_AGE_MS) {
    return "the order is too old";
  }
  if (!account || now_ms - account->timestamp_ms() > MAX_ACCOUNT_AGE_MS) {
    return "no execution service is running for " + order.venue();
  }

  const bool is_new = venues_.count(order.venue()) == 0;
  VenueState &state = venue_state(order.venue());
  state.day = now_ms / DAY_MS;
  if (is_new && resumed_day_ == state.day) {
    state.resumed_equity = account->equity();
    state.resumed_day = state.day;
  }
  state.last_equity = account->equity();
  state.risk.update_equity(account->equity(), now_ms);
  state.risk.update_daily_loss(account->equity(), state.resumed_day == state.day ? state.resumed_equity
                                                                                 : account->day_start_equity());

  core::Order checked;
  checked.client_order_id = order.client_order_id();
  checked.symbol = order.symbol();
  checked.side = static_cast<core::Side>(order.side());
  checked.type = static_cast<core::OrderType>(order.type());
  checked.limit_price = order.limit_price();
  checked.stop_price = order.stop_price();
  checked.quantity = order.quantity();
  checked.post_only = order.post_only();
  checked.created_ms = now_ms;

  // Self-trade prevention: block opening orders that would cross an opposing resting limit
  // or simultaneous market order on the same account, venue, and symbol. Untriggered stop
  // orders are not resting on the book and do not block opposing entries.
  const bool incoming_is_stop =
      checked.type == core::OrderType::STOP || checked.type == core::OrderType::STOP_LIMIT;
  if (!order.reduce_only() && !incoming_is_stop) {
    const double incoming_sign = checked.side == core::Side::BUY ? 1.0 : -1.0;
    const double ref_price = order.reference_price();
    for (const auto &[id, other] : in_flight_) {
      if (other.venue != order.venue() || other.symbol != order.symbol() || other.open_part <= 0.0) {
        continue;
      }
      const auto other_type = static_cast<core::OrderType>(other.order_type);
      if (other_type == core::OrderType::STOP || other_type == core::OrderType::STOP_LIMIT) {
        continue;
      }
      if (other.signed_quantity * incoming_sign < 0.0) {
        constexpr double STP_MARKET_BUFFER = 0.005;  // 0.5% spread/slippage buffer for market orders
        const bool incoming_mkt = checked.type == core::OrderType::MARKET;
        const bool other_mkt = other_type == core::OrderType::MARKET;
        bool prices_cross = false;
        if (incoming_mkt && other_mkt) {
          prices_cross = true;
        } else if (incoming_mkt) {
          prices_cross =
              ref_price > 0.0 &&
              (incoming_sign > 0.0 ? ref_price * (1.0 + STP_MARKET_BUFFER) >= other.limit_price
                                   : ref_price * (1.0 - STP_MARKET_BUFFER) <= other.limit_price);
        } else if (other_mkt) {
          prices_cross =
              other.price > 0.0 &&
              (incoming_sign > 0.0 ? checked.limit_price >= other.price * (1.0 - STP_MARKET_BUFFER)
                                   : checked.limit_price <= other.price * (1.0 + STP_MARKET_BUFFER));
        } else {
          prices_cross = incoming_sign > 0.0 ? checked.limit_price >= other.limit_price
                                             : checked.limit_price <= other.limit_price;
        }
        if (prices_cross) {
          return "self-trade prevention: order would cross opposing in-flight order " + id;
        }
      }
    }
  }

  core::AccountView view;
  view.equity = account->equity();
  view.gross_exposure = account->exposure();
  view.reference_price = order.reference_price();
  view.last_price_ms = order.sent_ms();
  std::set<std::string> held;
  for (const auto &[symbol, quantity] : account->positions()) {
    if (quantity != 0.0) {
      held.insert(symbol);
    }
  }
  const auto position = account->positions().find(order.symbol());
  view.position = position == account->positions().end() ? 0.0 : position->second;
  // A closing order is judged by what the account holds now, so that it always gets through
  if (!order.reduce_only()) {
    for (const auto &[id, other] : in_flight_) {
      if (other.venue != order.venue()) {
        continue;
      }
      const double quantity = other.signed_quantity * other.open_part;
      const auto found = account->positions().find(other.symbol);
      const double before = found == account->positions().end() ? 0.0 : found->second;
      const double opening = core::opening_quantity(before, quantity);
      if (opening > 0.0) {
        view.gross_exposure += opening * other.price;
        held.insert(other.symbol);
      }
      if (other.symbol == order.symbol()) {
        view.position += quantity;
      }
    }
  }
  view.open_positions = static_cast<int32_t>(held.size());

  // What a venue keeps as its fee is rounded, so the account can hold a little less than the
  // strategy believes. That must not turn a closing order into a short sale.
  if (order.reduce_only()) {
    const double closable = std::max(0.0, checked.side == core::Side::SELL ? view.position : -view.position);
    if (checked.quantity > closable && checked.quantity <= 1.01 * closable) {
      checked.quantity = closable;
    }
  }

  // A limit order can cost up to its limit
  const double price = std::max({order.reference_price(), order.limit_price(), 0.0});
  if (!manual_halt.empty()) {
    const double signed_quantity = checked.quantity * (checked.side == core::Side::BUY ? 1.0 : -1.0);
    if (core::opening_quantity(view.position, signed_quantity) > 1e-9 * checked.quantity) {
      return "trading is halted: " + manual_halt;
    }
  }
  return state.risk.check(checked, price, view).detail;
}

void Router::add_in_flight(const OrderRequest &order) {
  const double sign = static_cast<core::Side>(order.side()) == core::Side::BUY ? 1.0 : -1.0;
  in_flight_[order.client_order_id()] = {
      order.venue(),
      order.symbol(),
      sign * order.quantity(),
      std::max(order.reference_price(), order.limit_price()),
      1.0,
      order.type(),
      order.limit_price(),
  };
}

void Router::on_update(const OrderUpdate &update) {
  const auto found = in_flight_.find(update.client_order_id());
  if (found == in_flight_.end()) {
    return;
  }
  if (update.status() >= static_cast<int>(core::OrderStatus::FILLED)) {
    in_flight_.erase(found);
  } else if (update.quantity() > 0.0) {
    found->second.open_part = std::clamp(1.0 - update.filled_quantity() / update.quantity(), 0.0, 1.0);
  }
}

void Router::restore_peak(const std::string &venue, double peak_equity) {
  venue_state(venue).risk.restore_peak(peak_equity);
}

void Router::resume(int64_t now_ms) {
  resumed_day_ = now_ms / DAY_MS;
  for (auto &[name, state] : venues_) {
    state.risk.resume();
    state.resumed_equity = state.last_equity;
    state.resumed_day = state.day;
  }
}

}  // namespace gammatrade::router
