#include "gammatrade/engine.hpp"

#include <algorithm>
#include <cmath>
#include <limits>
#include <random>
#include <set>
#include <sstream>
#include <utility>

namespace gammatrade::core {

namespace {
constexpr double EPSILON = 1e-12;
constexpr int64_t DAY_MS = 86400000;
constexpr double YEAR_MS = 365.25 * 86400000.0;
constexpr int64_t MAX_BOOK_AGE_MS = 10000;  // an older book says nothing about the price now

double sign(Side side) { return side == Side::BUY ? 1.0 : -1.0; }

bool is_done(OrderStatus status) {
  return status == OrderStatus::FILLED || status == OrderStatus::CANCELLED ||
         status == OrderStatus::REJECTED || status == OrderStatus::EXPIRED;
}

// Immediate-or-cancel and fill-or-kill, once the stop price of the order is reached if it has one
bool fills_now_or_never(const Order &order) {
  const bool waits = order.type == OrderType::STOP ||
                     (order.type == OrderType::STOP_LIMIT && !order.triggered);
  return !waits && (order.time_in_force == TimeInForce::IOC || order.time_in_force == TimeInForce::FOK);
}

// Orders that wait in the book. A market or stop order takes what is there.
bool is_maker(const Order &order) {
  return order.type == OrderType::LIMIT || order.type == OrderType::STOP_LIMIT;
}

bool is_flat(double quantity) { return std::abs(quantity) < EPSILON; }

// The stop loss or the trailing stop, whichever is closer to the price
double effective_stop(const Position &position) {
  const Exits &exits = position.exits;
  if (exits.trailing_pct <= 0.0 || position.best_price <= 0.0) {
    return exits.stop_loss;
  }
  if (position.quantity > 0.0) {
    return std::max(exits.stop_loss, position.best_price * (1.0 - exits.trailing_pct));
  }
  const double trailing = position.best_price * (1.0 + exits.trailing_pct);
  return exits.stop_loss > 0.0 ? std::min(exits.stop_loss, trailing) : trailing;
}

const char *stop_reason(const Position &position, double stop) {
  return stop == position.exits.stop_loss ? "stop loss" : "trailing stop";
}
}  // namespace

// How much of the bar's volume is still free to trade
struct Engine::BarFills {
  double volume_left = std::numeric_limits<double>::infinity();
  bool entered_inside_bar = false;

  double take(double wanted) {
    const double quantity = std::min(wanted, volume_left);
    volume_left -= quantity;
    return quantity;
  }
};

Engine::Engine(const EngineConfig &config, const RiskConfig &risk)
    : config_(config), risk_(risk), cash_(config.initial_cash), equity_(config.initial_cash) {
  risk_.restore_peak(config.initial_cash);
  // Order ids have to be unique on the venue, also when several engines trade there. Letters
  // and digits only, because some venues refuse anything else.
  std::ostringstream prefix;
  prefix << "x" << std::hex << (config.live ? std::random_device{}() : 0u) << "t";
  exit_prefix_ = prefix.str();
}

/* Prices */

std::vector<Report> Engine::on_bars(std::vector<Bar> bars) {
  std::vector<Report> out;
  if (bars.empty()) {
    return out;
  }
  // Positions being closed come first, so that their money is there for the orders opening
  // other ones
  std::stable_partition(bars.begin(), bars.end(), [this](const Bar &bar) {
    const double held = position(bar.symbol).quantity;
    return std::any_of(orders_.begin(), orders_.end(), [&](const auto &entry) {
      return entry.second.symbol == bar.symbol && held * sign(entry.second.side) < 0.0;
    });
  });
  int64_t newest = 0;
  for (const Bar &bar : bars) {
    process_bar(bar, out);
    newest = std::max(newest, bar.timestamp_ms);
  }
  drop_finished();
  charge_interest(newest);
  refresh_equity(newest);
  check_margin(newest, out);
  return out;
}

void Engine::process_bar(const Bar &bar, std::vector<Report> &out) {
  now_ms_ = bar.timestamp_ms;
  if (!config_.live) {
    bar_ = &bar;
    fill_from_bar(bar, out);
    bar_ = nullptr;
  }
  markets_[bar.symbol] = {bar.close, 0.0, 0.0, bar.timestamp_ms, true};

  auto it = positions_.find(bar.symbol);
  if (it != positions_.end()) {
    it->second.last_price = bar.close;
    if (config_.live) {
      check_exits_at_price(bar.symbol, bar.close, bar.timestamp_ms, out);
    }
    follow_best_price(it->second, bar.high, bar.low);
  }
}

std::vector<Report> Engine::on_tick(const Tick &tick) {
  std::vector<Report> out;
  now_ms_ = tick.timestamp_ms;
  const Market market{tick.price, tick.bid, tick.ask, tick.timestamp_ms, false};
  markets_[tick.symbol] = market;
  auto it = positions_.find(tick.symbol);
  if (it != positions_.end()) {
    it->second.last_price = tick.price;
    follow_best_price(it->second, tick.price, tick.price);
    check_exits_at_price(tick.symbol, tick.price, tick.timestamp_ms, out);
  }
  if (!config_.live) {
    for (auto &[id, order] : orders_) {
      if (order.symbol != tick.symbol || is_done(order.status) ||
          !has_arrived(order, tick.timestamp_ms)) {
        continue;
      }
      if (order.time_in_force == TimeInForce::DAY &&
          tick.timestamp_ms / DAY_MS > order.created_ms / DAY_MS) {
        out.push_back(finish(order, OrderStatus::EXPIRED, tick.timestamp_ms, "day order expired"));
        continue;
      }
      double price = 0.0;
      if (match_at_price(order, market, price)) {
        if (config_.fill_on_next_tick && waits_for_a_sale(order, price)) {
          continue;
        }
        BarFills fills;
        const double shown = shown_in_book(order, market, price);
        const double quantity =
            available(fills, order.symbol, order.side, is_maker(order), shown, price);
        if (quantity > EPSILON) {
          out.push_back(fill(order, quantity, price, tick.timestamp_ms));
        }
        if (!is_done(order.status) && fills_now_or_never(order)) {
          out.push_back(
              finish(order, OrderStatus::CANCELLED, tick.timestamp_ms, "could not fill at once"));
        }
      } else if (fills_now_or_never(order)) {
        out.push_back(finish(order, OrderStatus::CANCELLED, tick.timestamp_ms, "could not fill at once"));
      }
    }
  }
  drop_finished();
  charge_interest(tick.timestamp_ms);
  refresh_equity(tick.timestamp_ms);
  check_margin(tick.timestamp_ms, out);
  return out;
}

void Engine::fill_from_bar(const Bar &bar, std::vector<Report> &out) {
  BarFills fills;
  if (config_.max_volume_share > 0.0) {
    fills.volume_left = bar.volume * config_.max_volume_share;
  }

  // The bar opened when the one before it closed. An order that arrives inside a bar waits for the
  // next one, since nobody knows the price at that moment.
  const auto before = markets_.find(bar.symbol);
  const int64_t opened = before == markets_.end() ? 0 : before->second.timestamp_ms;

  // At the open: market orders, and orders whose price was passed while the market was closed
  for (auto &[id, order] : orders_) {
    if (order.symbol != bar.symbol || is_done(order.status) || !has_arrived(order, opened)) {
      continue;
    }
    if (order.time_in_force == TimeInForce::DAY && order.had_a_bar &&
        (bar.timestamp_ms - 1) / DAY_MS > order.created_ms / DAY_MS) {
      out.push_back(finish(order, OrderStatus::EXPIRED, bar.timestamp_ms, "day order expired"));
      continue;
    }
    order.had_a_bar = true;
    double price = 0.0;
    if (match_at_price(order, {bar.open, 0.0, 0.0, bar.timestamp_ms, true}, price)) {
      const double quantity = available(fills, order.symbol, order.side, is_maker(order),
                                        order.remaining(), price);
      if (quantity > EPSILON) {
        out.push_back(fill(order, quantity, price, bar.timestamp_ms));
      }
    }
    if (!is_done(order.status) && fills_now_or_never(order)) {
      out.push_back(finish(order, OrderStatus::CANCELLED, bar.timestamp_ms, "could not fill at once"));
    }
  }

  // A bar doesn't say whether its high or its low came first. Exits are checked before other
  // orders, and the stop before the target, so the result is never better than reality.
  check_exits_in_bar(bar, false, fills, out);

  for (auto &[id, order] : orders_) {
    if (order.symbol != bar.symbol || is_done(order.status) || order.type == OrderType::MARKET ||
        !has_arrived(order, opened)) {
      continue;
    }
    const bool buy = order.side == Side::BUY;
    double price = 0.0;
    if (order.type == OrderType::LIMIT || order.triggered) {
      if (buy ? bar.low <= order.limit_price : bar.high >= order.limit_price) {
        price = order.limit_price;
      }
    } else if (buy ? bar.high >= order.stop_price : bar.low <= order.stop_price) {
      if (order.type == OrderType::STOP) {
        price = with_slippage(order.stop_price, order.side, order.symbol, order.remaining());
      } else {
        order.triggered = true;
        // The limit can only be reached for certain if the stop itself is inside it
        if (buy ? order.stop_price <= order.limit_price : order.stop_price >= order.limit_price) {
          price = order.stop_price;
        }
      }
    }
    if (price > 0.0) {
      const double quantity = available(fills, order.symbol, order.side, is_maker(order),
                                        order.remaining(), price);
      if (quantity > EPSILON) {
        out.push_back(fill(order, quantity, price, bar.timestamp_ms));
        fills.entered_inside_bar = true;
      }
    }
  }
  if (fills.entered_inside_bar) {
    // The target may have been reached before the entry, so only the stop counts here
    check_exits_in_bar(bar, true, fills, out);
  }
}

void Engine::check_exits_in_bar(const Bar &bar, bool stop_only, BarFills &fills,
                                std::vector<Report> &out) {
  auto it = positions_.find(bar.symbol);
  if (it == positions_.end() || is_flat(it->second.quantity) || !it->second.exits.any()) {
    return;
  }
  Position &position = it->second;
  const bool is_long = position.quantity > 0.0;
  const Side side = is_long ? Side::SELL : Side::BUY;
  const double stop = effective_stop(position);
  const double target = position.exits.take_profit;

  double price = 0.0;
  bool is_target = false;
  const char *why = "";
  if (stop > 0.0 && (is_long ? bar.low <= stop : bar.high >= stop)) {
    // If the bar opened past the stop, the open is the best price there was
    const double reached = is_long ? std::min(stop, bar.open) : std::max(stop, bar.open);
    price = with_slippage(stop_only ? stop : reached, side, bar.symbol, std::abs(position.quantity));
    why = stop_reason(position, stop);
  } else if (!stop_only && target > 0.0 && (is_long ? bar.high >= target : bar.low <= target)) {
    price = is_long ? std::max(target, bar.open) : std::min(target, bar.open);
    is_target = true;
    why = "take profit";
  }
  if (price > 0.0) {
    const double quantity =
        available(fills, bar.symbol, side, is_target, std::abs(position.quantity), price);
    if (quantity > EPSILON) {
      trigger_exit(position, price, bar.timestamp_ms, why, quantity, out);
    }
  }
}

void Engine::check_exits_at_price(const std::string &symbol, double price, int64_t ts,
                                  std::vector<Report> &out) {
  auto it = positions_.find(symbol);
  if (it == positions_.end() || is_flat(it->second.quantity) || it->second.exit_pending) {
    return;
  }
  Position &position = it->second;
  const bool is_long = position.quantity > 0.0;
  const double stop = effective_stop(position);
  const double target = position.exits.take_profit;
  const char *why = nullptr;
  if (stop > 0.0 && (is_long ? price <= stop : price >= stop)) {
    why = stop_reason(position, stop);
  } else if (target > 0.0 && (is_long ? price >= target : price <= target)) {
    why = "take profit";
  }
  if (why != nullptr) {
    const double fill_price =
        taker_price(markets_[symbol], is_long ? Side::SELL : Side::BUY, symbol,
                    std::abs(position.quantity));
    trigger_exit(position, fill_price, ts, why, std::abs(position.quantity), out);
  }
}

void Engine::trigger_exit(Position &position, double price, int64_t ts, const char *why,
                          double quantity, std::vector<Report> &out) {
  Order order;
  order.order_id = next_id_++;
  order.client_order_id = exit_prefix_ + std::to_string(ts) + "n" + std::to_string(order.order_id);
  order.symbol = position.symbol;
  order.side = position.quantity > 0.0 ? Side::SELL : Side::BUY;
  order.quantity = quantity;
  order.reduce_only = true;
  order.is_exit = true;
  order.created_ms = ts;
  order.status = OrderStatus::SUBMITTED;
  ++order_count_;

  if (config_.live) {
    position.exit_pending = true;
    ids_[order.client_order_id] = order.order_id;
    orders_[order.order_id] = order;
    out.push_back(report_for(order, ts, why));
    return;
  }
  Report report = fill(order, quantity, price, ts);
  report.message = why;
  out.push_back(report);
}

void Engine::follow_best_price(Position &position, double high, double low) {
  if (position.quantity > 0.0) {
    position.best_price = std::max(position.best_price, high);
  } else if (position.quantity < 0.0) {
    position.best_price = position.best_price > 0.0 ? std::min(position.best_price, low) : low;
  }
}

// Whether an order can fill when the market trades at one known price
bool Engine::match_at_price(Order &order, const Market &market, double &price) const {
  const bool buy = order.side == Side::BUY;
  const double quote = buy ? (market.ask > 0.0 ? market.ask : market.price)
                           : (market.bid > 0.0 ? market.bid : market.price);
  switch (order.type) {
    case OrderType::MARKET:
      price = taker_price(market, order.side, order.symbol, order.remaining());
      return true;
    case OrderType::STOP:
      price = taker_price(market, order.side, order.symbol, order.remaining());
      return buy ? market.price >= order.stop_price : market.price <= order.stop_price;
    case OrderType::STOP_LIMIT:
      if (!order.triggered) {
        order.triggered =
            buy ? market.price >= order.stop_price : market.price <= order.stop_price;
      }
      if (!order.triggered) {
        return false;
      }
      break;
    case OrderType::LIMIT:
      break;
  }
  price = quote;
  const bool touched = buy ? quote <= order.limit_price : quote >= order.limit_price;
  if (!touched) {
    return false;
  }
  const bool strictly_crossed = buy ? quote < order.limit_price - EPSILON
                                    : quote > order.limit_price + EPSILON;
  if (!strictly_crossed && order.queue_ahead > EPSILON) {
    return false;
  }
  return true;
}

/* Orders */

const InstrumentSpec *Engine::instrument(const std::string &symbol) const {
  const auto it = instruments_.find(symbol);
  return it != instruments_.end() ? &it->second : nullptr;
}

Report Engine::submit(const Order &request) {
  Order order = request;
  order.order_id = next_id_++;
  order.status = OrderStatus::SUBMITTED;
  order.filled_quantity = order.average_price = order.commission = 0.0;
  order.queue_ahead = 0.0;
  ++order_count_;

  auto reject = [&](RejectReason reason, const std::string &detail) {
    ++reject_count_;
    order.status = OrderStatus::REJECTED;
    Report report = report_for(order, order.created_ms, detail);
    report.reject_reason = reason;
    return report;
  };

  if (ids_.count(order.client_order_id) != 0) {
    return reject(RejectReason::INVALID_ORDER, "client order id is already in use");
  }
  const bool has_limit = order.type == OrderType::LIMIT || order.type == OrderType::STOP_LIMIT;
  const bool has_stop = order.type == OrderType::STOP || order.type == OrderType::STOP_LIMIT;
  if (order.post_only && order.type != OrderType::LIMIT) {
    return reject(RejectReason::INVALID_ORDER, "post_only is only valid for LIMIT orders");
  }
  if (has_limit && !(order.limit_price > 0.0)) {
    return reject(RejectReason::INVALID_ORDER, "limit price must be positive");
  }
  if (has_stop && !(order.stop_price > 0.0)) {
    return reject(RejectReason::INVALID_ORDER, "stop price must be positive");
  }

  const InstrumentSpec *spec = instrument(order.symbol);
  if (spec != nullptr) {
    order.quantity = spec->quantize_quantity(order.quantity);
    if (has_limit) {
      order.limit_price = spec->quantize_price(order.limit_price);
    }
    if (has_stop) {
      order.stop_price = spec->quantize_price(order.stop_price);
    }
    if (!(order.quantity > EPSILON)) {
      return reject(RejectReason::INVALID_ORDER,
                    "quantity rounds to zero under instrument lot_size");
    }
  }

  const auto market_it = markets_.find(order.symbol);
  const Market market = market_it == markets_.end() ? Market{} : market_it->second;
  const double price = has_limit ? order.limit_price : has_stop ? order.stop_price : market.price;

  // A sell can't be larger than the position, unless short selling is on
  const double held = position(order.symbol).quantity;
  const double closable = std::max(0.0, -held * sign(order.side));
  const bool long_only = order.side == Side::SELL && !risk_.config().allow_short;
  if (order.reduce_only && closable <= EPSILON) {
    return reject(RejectReason::NOTHING_TO_REDUCE, "no position to close");
  }
  if ((order.reduce_only || (long_only && closable > EPSILON)) && order.quantity > closable) {
    order.quantity = spec != nullptr ? spec->quantize_quantity(closable) : closable;
    if (!(order.quantity > EPSILON)) {
      return reject(RejectReason::NOTHING_TO_REDUCE, "closable position below instrument lot_size");
    }
  }

  const double opening = opening_quantity(held, order.quantity * sign(order.side));
  if (spec != nullptr && spec->min_notional > 0.0 && price > 0.0 && opening > EPSILON &&
      order.quantity * price < spec->min_notional - 1e-9) {
    return reject(RejectReason::MIN_NOTIONAL, "order notional is below instrument min_notional");
  }

  if (order.post_only) {
    const OrderBook *book = current_book(order.symbol, market);
    double opp = 0.0;
    if (book != nullptr) {
      opp = order.side == Side::BUY ? book->best_ask() : book->best_bid();
    } else {
      opp = order.side == Side::BUY ? (market.ask > 0.0 ? market.ask : (market.from_bar ? 0.0 : market.price))
                                    : (market.bid > 0.0 ? market.bid : (market.from_bar ? 0.0 : market.price));
    }
    if (opp > 0.0 &&
        (order.side == Side::BUY ? order.limit_price >= opp - EPSILON
                                 : order.limit_price <= opp + EPSILON)) {
      return reject(RejectReason::POST_ONLY, "post_only limit order would cross the book");
    }
  }

  if (price > 0.0 && opening > EPSILON) {
    // On the wrong side these would close the position right after it was opened
    const double way = sign(order.side);
    if (order.exits.stop_loss > 0.0 && (price - order.exits.stop_loss) * way <= 0.0) {
      return reject(RejectReason::INVALID_ORDER, way > 0 ? "the stop loss has to be below the price"
                                                         : "the stop loss has to be above the price");
    }
    if (order.exits.take_profit > 0.0 && (order.exits.take_profit - price) * way <= 0.0) {
      return reject(RejectReason::INVALID_ORDER, way > 0 ? "the take profit has to be above the price"
                                                         : "the take profit has to be below the price");
    }
  }

  const RiskDecision decision = risk_.check(order, price, account_for(order, price));
  if (!decision.approved()) {
    return reject(decision.reason, decision.detail);
  }

  if (const OrderBook *book = current_book(order.symbol, market);
      book != nullptr && order.type == OrderType::LIMIT) {
    order.queue_ahead = book->depth_at(order.side, order.limit_price);
  }

  if (!config_.live && !config_.fill_on_next_tick && config_.latency_ms <= 0 && !market.from_bar && market.price > 0.0) {
    double fill_price = 0.0;
    BarFills fills;
    now_ms_ = order.created_ms;
    double quantity = 0.0;
    if (match_at_price(order, market, fill_price)) {
      const double shown = shown_in_book(order, market, fill_price);
      quantity = available(fills, order.symbol, order.side, false, shown, fill_price);
    }
    if (quantity > EPSILON) {
      Report report = fill(order, quantity, fill_price, order.created_ms);
      refresh_equity(order.created_ms);
      if (!is_done(order.status)) {  // the rest waits
        ids_[order.client_order_id] = order.order_id;
        orders_[order.order_id] = order;
      }
      return report;
    }
    if (order.time_in_force == TimeInForce::IOC || order.time_in_force == TimeInForce::FOK) {
      return finish(order, OrderStatus::CANCELLED, order.created_ms, "could not fill at once");
    }
  }
  ids_[order.client_order_id] = order.order_id;
  orders_[order.order_id] = order;
  return report_for(order, order.created_ms);
}

bool Engine::cancel(const std::string &client_order_id, Report &report) {
  const auto id = ids_.find(client_order_id);
  if (id == ids_.end() || config_.live) {
    return false;
  }
  Order &order = orders_.at(id->second);
  report = finish(order, OrderStatus::CANCELLED, markets_[order.symbol].timestamp_ms, "cancelled");
  drop_finished();
  return true;
}

RiskDecision Engine::check_change(const Order &order, const Order &changed, double price,
                                  bool record) {
  // Making an order smaller at the same price is always allowed, like closing a position
  if (std::abs(changed.limit_price - order.limit_price) <= EPSILON &&
      std::abs(changed.stop_price - order.stop_price) <= EPSILON &&
      changed.quantity <= order.quantity + EPSILON) {
    return risk_.check_rate(changed.created_ms, record);
  }
  AccountView view = account_for(changed, price);
  return risk_.check(changed, price, view, record);
}

bool Engine::check_amend(const std::string &client_order_id, double new_quantity,
                         double new_limit_price, double new_stop_price, Report &report,
                         int64_t now_ms, bool record) {
  const auto id = ids_.find(client_order_id);
  if (id == ids_.end()) {
    return false;
  }
  const Order &order = orders_.at(id->second);
  if (is_done(order.status)) {
    return false;
  }
  const auto m_it = markets_.find(order.symbol);
  const Market market = m_it != markets_.end() ? m_it->second : Market{};
  const int64_t ts = market.timestamp_ms;
  if (!std::isfinite(new_quantity) || new_quantity < 0.0 ||
      !std::isfinite(new_limit_price) || new_limit_price < 0.0 ||
      !std::isfinite(new_stop_price) || new_stop_price < 0.0) {
    report = report_for(order, ts, "amend rejected: quantity and prices must be finite and non-negative");
    report.status = OrderStatus::REJECTED;
    report.reject_reason = RejectReason::INVALID_ORDER;
    return false;
  }
  const InstrumentSpec *spec = instrument(order.symbol);
  double target_qty = new_quantity > 0.0 ? new_quantity : order.quantity;
  double target_limit = new_limit_price > 0.0 ? new_limit_price : order.limit_price;
  double target_stop = new_stop_price > 0.0 ? new_stop_price : order.stop_price;
  if (spec != nullptr) {
    target_qty = spec->quantize_quantity(target_qty);
    if (target_limit > 0.0) target_limit = spec->quantize_price(target_limit);
    if (target_stop > 0.0) target_stop = spec->quantize_price(target_stop);
  }
  if (target_qty <= order.filled_quantity + EPSILON) {
    report = report_for(order, ts, "amended quantity must exceed filled quantity");
    report.status = OrderStatus::REJECTED;
    report.reject_reason = RejectReason::INVALID_ORDER;
    return false;
  }
  Order candidate = order;
  candidate.quantity = target_qty;
  candidate.limit_price = target_limit;
  candidate.stop_price = target_stop;
  candidate.created_ms = std::max({order.created_ms, ts, now_ms});
  const double ref_price = target_limit > 0.0 ? target_limit
                           : target_stop > 0.0 ? target_stop
                                               : market.price;
  if (candidate.post_only && candidate.type == OrderType::LIMIT &&
      std::abs(target_limit - order.limit_price) > EPSILON) {
    const OrderBook *book = current_book(order.symbol, market);
    double opp = 0.0;
    if (book != nullptr) {
      opp = candidate.side == Side::BUY ? book->best_ask() : book->best_bid();
    } else {
      opp = candidate.side == Side::BUY
                ? (market.ask > 0.0 ? market.ask : (market.from_bar ? 0.0 : market.price))
                : (market.bid > 0.0 ? market.bid : (market.from_bar ? 0.0 : market.price));
    }
    if (opp > 0.0 && (candidate.side == Side::BUY ? target_limit >= opp - EPSILON
                                                  : target_limit <= opp + EPSILON)) {
      report = report_for(order, ts, "amend rejected: post_only would cross");
      report.status = OrderStatus::REJECTED;
      report.reject_reason = RejectReason::POST_ONLY;
      return false;
    }
  }
  const RiskDecision decision = check_change(order, candidate, ref_price, record);
  if (!decision.approved()) {
    report = report_for(order, ts, "amend rejected: " + decision.detail);
    report.status = OrderStatus::REJECTED;
    report.reject_reason = decision.reason;
    return false;
  }
  report = report_for(candidate, ts, "ok");
  return true;
}

bool Engine::amend_order(const std::string &client_order_id, double new_quantity,
                         double new_limit_price, double new_stop_price, Report &report,
                         int64_t now_ms) {
  const auto id = ids_.find(client_order_id);
  if (id == ids_.end()) {
    return false;
  }
  Order &order = orders_.at(id->second);
  if (is_done(order.status)) {
    return false;
  }
  const int64_t ts = markets_[order.symbol].timestamp_ms;
  if (!std::isfinite(new_quantity) || new_quantity < 0.0 ||
      !std::isfinite(new_limit_price) || new_limit_price < 0.0 ||
      !std::isfinite(new_stop_price) || new_stop_price < 0.0) {
    report = report_for(order, ts, "amend rejected: quantity and prices must be finite and non-negative");
    report.status = OrderStatus::REJECTED;
    report.reject_reason = RejectReason::INVALID_ORDER;
    return false;
  }
  const InstrumentSpec *spec = instrument(order.symbol);
  double target_qty = new_quantity > 0.0 ? new_quantity : order.quantity;
  double target_limit = new_limit_price > 0.0 ? new_limit_price : order.limit_price;
  double target_stop = new_stop_price > 0.0 ? new_stop_price : order.stop_price;
  if (spec != nullptr) {
    target_qty = spec->quantize_quantity(target_qty);
    if (target_limit > 0.0) {
      target_limit = spec->quantize_price(target_limit);
    }
    if (target_stop > 0.0) {
      target_stop = spec->quantize_price(target_stop);
    }
  }
  if (config_.live) {
    order.quantity = target_qty;
    order.limit_price = target_limit;
    order.stop_price = target_stop;
    report = report_for(order, ts, "amended");
    return true;
  }
  if (target_qty <= order.filled_quantity + EPSILON) {
    report = finish(order, OrderStatus::CANCELLED, ts, "amended to filled quantity");
    drop_finished();
    return true;
  }

  const bool price_changed =
      std::abs(target_limit - order.limit_price) > EPSILON ||
      std::abs(target_stop - order.stop_price) > EPSILON;
  const bool qty_increased = target_qty > order.quantity + EPSILON;

  Order candidate = order;
  candidate.quantity = target_qty;
  candidate.limit_price = target_limit;
  candidate.stop_price = target_stop;
  candidate.created_ms = std::max({order.created_ms, ts, now_ms});
  const Market market = markets_[order.symbol];
  const double ref_price = target_limit > 0.0 ? target_limit
                           : target_stop > 0.0 ? target_stop
                                               : market.price;
  if (candidate.post_only && candidate.type == OrderType::LIMIT &&
      std::abs(target_limit - order.limit_price) > EPSILON) {
    const OrderBook *book = current_book(order.symbol, market);
    double opp = 0.0;
    if (book != nullptr) {
      opp = candidate.side == Side::BUY ? book->best_ask() : book->best_bid();
    } else {
      opp = candidate.side == Side::BUY
                ? (market.ask > 0.0 ? market.ask : (market.from_bar ? 0.0 : market.price))
                : (market.bid > 0.0 ? market.bid : (market.from_bar ? 0.0 : market.price));
    }
    if (opp > 0.0 && (candidate.side == Side::BUY ? target_limit >= opp - EPSILON
                                                  : target_limit <= opp + EPSILON)) {
      report = report_for(order, ts, "amend rejected: post_only would cross");
      report.status = OrderStatus::REJECTED;
      report.reject_reason = RejectReason::POST_ONLY;
      return false;
    }
  }
  const RiskDecision decision = check_change(order, candidate, ref_price, true);
  if (!decision.approved()) {
    report = report_for(order, ts, "amend rejected: " + decision.detail);
    report.status = OrderStatus::REJECTED;
    report.reject_reason = decision.reason;
    return false;
  }

  order.quantity = target_qty;
  order.limit_price = target_limit;
  order.stop_price = target_stop;
  if (price_changed || qty_increased) {
    if (const OrderBook *book = current_book(order.symbol, market);
        book != nullptr && order.type == OrderType::LIMIT) {
      order.queue_ahead = book->depth_at(order.side, order.limit_price);
    }
  }
  report = report_for(order, ts, "amended");
  return true;
}

bool Engine::set_exits(const std::string &symbol, const Exits &exits) {
  auto it = positions_.find(symbol);
  if (it == positions_.end() || is_flat(it->second.quantity)) {
    return false;
  }
  it->second.exits = exits;
  return true;
}

bool Engine::apply_venue_update(const std::string &client_order_id, OrderStatus status,
                                double filled_quantity, double average_price, double commission,
                                int64_t timestamp_ms, const std::string &message,
                                Report &report) {
  const auto id = ids_.find(client_order_id);
  if (id == ids_.end()) {
    return false;
  }
  Order &order = orders_.at(id->second);
  const double fresh = filled_quantity - order.filled_quantity;
  // Handle explicit trade cancel / bust (e.g. FIX ExecType 150=H) without breaking out-of-order idempotency.
  if (fresh < -EPSILON && message.rfind("trade bust", 0) == 0) {
    const double busted = -fresh;
    const double bust_price = average_price > 0.0 ? average_price
                              : order.average_price > 0.0 ? order.average_price
                                                          : last_price(order.symbol);
    const double signed_bust = -busted * sign(order.side);
    Position &pos = positions_[order.symbol];
    pos.symbol = order.symbol;
    const double prev_qty = pos.quantity;
    const double busted_closed = std::min(busted, order.closed_quantity);
    double pnl_rev = 0.0;
    double entry_avg = 0.0;
    if (busted_closed > EPSILON) {
      entry_avg = order.closed_cost_basis / order.closed_quantity;
      if (busted >= order.filled_quantity - EPSILON &&
          busted_closed >= order.closed_quantity - EPSILON) {
        pnl_rev = order.realized_pnl;
      } else {
        pnl_rev = (bust_price - entry_avg) * busted_closed * (-sign(order.side));
      }
      pos.realized_pnl -= pnl_rev;
      realized_pnl_ -= pnl_rev;
      order.realized_pnl -= pnl_rev;
      order.closed_quantity -= busted_closed;
      order.closed_cost_basis = std::max(0.0, order.closed_cost_basis - busted_closed * entry_avg);
    }
    pos.quantity += signed_bust;
    if (is_flat(pos.quantity)) {
      pos.quantity = 0.0;
      pos.average_price = 0.0;
      pos.exits = {};
    } else if (busted_closed > EPSILON && prev_qty * signed_bust >= -EPSILON) {
      const double kept = std::abs(prev_qty);
      pos.average_price = (kept * pos.average_price + busted_closed * entry_avg) / (kept + busted_closed);
    }
    cash_ -= signed_bust * bust_price;
    const double comm_diff = commission - order.commission;
    if (std::abs(comm_diff) > EPSILON) {
      order.commission = commission;
      commission_ += comm_diff;
      cash_ -= comm_diff;
    }
    order.filled_quantity = std::max(0.0, filled_quantity);
    order.average_price = order.filled_quantity > EPSILON ? average_price : 0.0;
    if (is_done(status)) {
      order.status = status;
    } else {
      order.status = order.filled_quantity > EPSILON ? OrderStatus::PARTIAL_FILL : OrderStatus::SUBMITTED;
    }
    Report bust_rep = report_for(order, timestamp_ms, message.empty() ? "trade bust" : message);
    bust_rep.last_quantity = -busted;
    bust_rep.last_price = bust_price;
    bust_rep.realized_pnl = -pnl_rev;
    report = bust_rep;
    drop_finished();
    refresh_equity(timestamp_ms);
    return true;
  }
  // Some venues report the commission after the last fill
  const double late_commission = fresh <= EPSILON ? commission - order.commission : 0.0;
  if (late_commission > EPSILON) {
    order.commission += late_commission;
    commission_ += late_commission;
    cash_ -= late_commission;
    refresh_equity(timestamp_ms);
  }
  if (fresh <= EPSILON && status == order.status) {
    return false;
  }

  Report update = report_for(order, timestamp_ms, message);
  if (fresh > EPSILON) {
    const double value = filled_quantity * average_price;
    const double price = (value - order.filled_quantity * order.average_price) / fresh;
    apply_fill(order, fresh, price, std::max(0.0, commission - order.commission), timestamp_ms,
               update);
  }
  if (late_commission > EPSILON) {
    update.commission = late_commission;
  }
  // A late "submitted" must not reopen the order or hide a partial fill
  if (is_done(status)) {
    order.status = status;
    if (status == OrderStatus::REJECTED) {
      ++reject_count_;
      update.reject_reason = RejectReason::VENUE;
    }
    if (order.is_exit) {
      // If the exit didn't close the position, it may trigger again
      auto it = positions_.find(order.symbol);
      if (it != positions_.end()) {
        it->second.exit_pending = false;
      }
    }
  } else if (order.filled_quantity > EPSILON) {
    order.status = OrderStatus::PARTIAL_FILL;
  }
  update.status = order.status;
  report = update;
  drop_finished();
  refresh_equity(timestamp_ms);
  return true;
}

Report Engine::fill(Order &order, double quantity, double price, int64_t ts) {
  const char *why = "";
  bool reduced = false;
  const double held = position(order.symbol).quantity;
  const double closable = std::max(0.0, -held * sign(order.side));
  const bool long_only = order.side == Side::SELL && !risk_.config().allow_short;
  if ((order.reduce_only || long_only) && quantity > closable) {
    quantity = closable;
    why = "the position is smaller";
    reduced = true;
  }
  const double funds = affordable(order, price);
  if (quantity > funds) {
    quantity = funds;
    why = "not enough funds";
    reduced = true;
  }
  if (const InstrumentSpec *spec = instrument(order.symbol);
      spec != nullptr && spec->lot_size > 0.0) {
    quantity = spec->quantize_quantity(quantity);
    if (quantity <= EPSILON && *why == '\0') {
      why = "quantity below instrument lot_size";
    }
  }
  if (order.time_in_force == TimeInForce::FOK && quantity < order.remaining() - EPSILON) {
    return finish(order, OrderStatus::CANCELLED, ts, "could not fill completely");
  }
  if (quantity <= EPSILON) {
    return finish(order, OrderStatus::CANCELLED, ts, why);
  }

  Report report = report_for(order, ts);
  apply_fill(order, quantity, price, commission_for(order, quantity, price), ts,
             report);
  if (reduced) {
    report.message = std::string("reduced: ") + why;
    order.quantity = order.filled_quantity;
    report.quantity = order.quantity;
  }
  if (order.remaining() <= 1e-9 * order.quantity) {
    order.status = OrderStatus::FILLED;
  } else if (order.time_in_force == TimeInForce::IOC) {
    order.status = OrderStatus::CANCELLED;
    report.message = "rest could not fill at once";
  } else {
    order.status = OrderStatus::PARTIAL_FILL;
  }
  report.status = order.status;
  return report;
}

void Engine::apply_fill(Order &order, double quantity, double price, double commission,
                        int64_t ts, Report &report) {
  const double signed_quantity = quantity * sign(order.side);
  cash_ -= signed_quantity * price + commission;
  commission_ += commission;
  ++fill_count_;

  order.average_price = (order.filled_quantity * order.average_price + quantity * price) /
                        (order.filled_quantity + quantity);
  order.filled_quantity += quantity;
  order.commission += commission;

  Position &position = positions_[order.symbol];
  position.symbol = order.symbol;
  const double before = position.quantity;
  const double after = before + signed_quantity;
  const double opening = opening_quantity(before, signed_quantity);
  const double closed = quantity - opening;

  double realized = 0.0;
  if (closed > 0.0) {
    realized = (price - position.average_price) * closed * (before > 0.0 ? 1.0 : -1.0);
    position.realized_pnl += realized;
    realized_pnl_ += realized;
    order.closed_quantity += closed;
    order.closed_cost_basis += closed * position.average_price;
    order.realized_pnl += realized;
  }
  // Rounding leaves tiny amounts behind when a position is closed in parts
  position.quantity = std::abs(after) < 1e-9 * std::max(1.0, quantity) && closed > 0.0 ? 0.0 : after;
  if (position.quantity == 0.0) {
    position.average_price = 0.0;
    position.exits = {};
    position.best_price = 0.0;
    position.exit_pending = false;
  } else if (opening > 0.0) {
    const double kept = std::abs(before) - closed;
    position.average_price = (kept * position.average_price + opening * price) / (kept + opening);
    if (kept <= EPSILON) {
      position.best_price = price;
      position.exits = {};
    }
    if (order.exits.any()) {
      position.exits = order.exits;
    }
  }
  const auto market = markets_.find(order.symbol);
  position.last_price = market != markets_.end() && market->second.price > 0.0
                            ? market->second.price
                            : price;

  report.filled_quantity = order.filled_quantity;
  report.average_price = order.average_price;
  report.last_quantity = quantity;
  report.last_price = price;
  report.commission = commission;
  report.realized_pnl = realized;
  report.timestamp_ms = ts;
}

Report Engine::report_for(const Order &order, int64_t ts, const std::string &message) const {
  Report report;
  report.order_id = order.order_id;
  report.client_order_id = order.client_order_id;
  report.symbol = order.symbol;
  report.side = order.side;
  report.status = order.status;
  report.is_exit = order.is_exit;
  report.quantity = order.quantity;
  report.filled_quantity = order.filled_quantity;
  report.average_price = order.average_price;
  report.timestamp_ms = ts;
  report.message = message;
  return report;
}

Report Engine::finish(Order &order, OrderStatus status, int64_t ts, const std::string &message) {
  order.status = status;
  return report_for(order, ts, message);
}

void Engine::drop_finished() {
  for (auto it = orders_.begin(); it != orders_.end();) {
    if (is_done(it->second.status)) {
      ids_.erase(it->second.client_order_id);
      it = orders_.erase(it);
    } else {
      ++it;
    }
  }
}

/* Account */

AccountView Engine::account_for(const Order &order, double price) const {
  AccountView view;
  view.equity = equity_;
  const auto m_it = markets_.find(order.symbol);
  if (m_it != markets_.end()) {
    view.reference_price = m_it->second.price;
    view.last_price_ms = m_it->second.timestamp_ms;
  }
  std::set<std::string> held_symbols;
  for (const auto &[symbol, position] : positions_) {
    if (is_flat(position.quantity)) {
      continue;
    }
    held_symbols.insert(symbol);
    const double at = symbol == order.symbol ? price : position.last_price;
    view.gross_exposure += std::abs(position.quantity) * at;
    if (symbol == order.symbol) {
      view.position = position.quantity;
    }
  }
  // Orders that are still open count toward exposure, open symbols, and same-side position size
  const double order_sign = sign(order.side);
  for (const auto &[id, open] : orders_) {
    if (is_done(open.status) || open.client_order_id == order.client_order_id) {
      continue;
    }
    const double held = position(open.symbol).quantity;
    const double at = open.limit_price > 0.0  ? open.limit_price
                      : open.stop_price > 0.0 ? open.stop_price
                                              : last_price(open.symbol);
    const double open_sign = sign(open.side);
    const double opening = opening_quantity(held, open.remaining() * open_sign);
    view.gross_exposure += opening * at;
    if (open.type == OrderType::MARKET) {
      view.gross_exposure -= (open.remaining() - opening) * at;
    }
    if (order.reduce_only) {
      continue;
    }
    const bool open_is_exit =
        open.reduce_only || open.is_exit || open.client_order_id.rfind("guard", 0) == 0;
    if (!open_is_exit && opening > EPSILON) {
      held_symbols.insert(open.symbol);
      if (open.symbol == order.symbol && open_sign == order_sign) {
        view.position += open.remaining() * open_sign;
      }
    }
  }
  view.open_positions = static_cast<int32_t>(held_symbols.size());
  if (is_flat(view.position) && held_symbols.count(order.symbol) != 0) {
    --view.open_positions;
  }
  return view;
}

double Engine::affordable(const Order &order, double price) const {
  double exposure = 0.0;
  double held = 0.0;
  double equity = cash_;
  for (const auto &[symbol, position] : positions_) {
    const double at = symbol == order.symbol ? price : position.last_price;
    equity += position.quantity * at;
    exposure += std::abs(position.quantity) * at;
    if (symbol == order.symbol) {
      held = position.quantity;
    }
  }
  const double closable = std::max(0.0, -held * sign(order.side));
  const double leverage = risk_.config().max_leverage;
  const double after_closing = exposure - closable * price;
  // Commission is paid out of the equity that backs the position
  if (!model_) {
    const double rate = fee_bps_for(order) * config_.cost_factor / 10000.0;
    const double closing_fee = closable * price * rate;
    const double cost = price * (1.0 + leverage * rate);
    return closable +
           std::max(0.0, (equity * leverage - after_closing - leverage * closing_fee) / cost);
  }
  // The commission can be any function of the quantity, so get there in steps. Each step uses the
  // commission of a larger quantity than the result, which errs on the safe side.
  const double budget = equity * leverage - after_closing;
  double opening = std::min(std::max(0.0, budget / price), std::max(0.0, order.remaining() - closable));
  for (int step = 0; step < 4 && opening > 0.0; ++step) {
    const double commission = commission_for(order, closable + opening, price);
    const double most = std::max(0.0, (budget - leverage * commission) / price);
    if (opening <= most) {
      break;
    }
    opening = most;
  }
  return closable + opening;
}

bool Engine::waits_for_a_sale(const Order &order, double price) const {
  if (order.remaining() <= affordable(order, price)) {
    return false;
  }
  return std::any_of(orders_.begin(), orders_.end(), [&](const auto &entry) {
    const Order &other = entry.second;
    return other.symbol != order.symbol && other.type == OrderType::MARKET &&
           !is_done(other.status) && other.created_ms <= order.created_ms &&
           position(other.symbol).quantity * sign(other.side) < 0.0;
  });
}

Trade Engine::trade_for(const std::string &symbol, Side side, bool is_maker, double quantity,
                        double price) const {
  return {symbol, side, is_maker, quantity, price, now_ms_, bar_};
}

double Engine::fee_bps_for(const Order &order) const {
  double bps = config_.commission_bps;
  if (const InstrumentSpec *spec = instrument(order.symbol); spec != nullptr) {
    if (is_maker(order) && spec->maker_fee_bps >= 0.0) {
      bps = spec->maker_fee_bps;
    } else if (!is_maker(order) && spec->taker_fee_bps >= 0.0) {
      bps = spec->taker_fee_bps;
    }
  }
  return bps;
}

double Engine::commission_for(const Order &order, double quantity, double price) const {
  if (!model_) {
    return quantity * price * fee_bps_for(order) * config_.cost_factor / 10000.0;
  }
  return config_.cost_factor *
         model_->commission(trade_for(order.symbol, order.side, is_maker(order), quantity, price));
}

double Engine::available(BarFills &fills, const std::string &symbol, Side side, bool is_maker,
                         double wanted, double price) const {
  if (model_) {
    wanted = model_->fill_quantity(trade_for(symbol, side, is_maker, wanted, price));
  }
  double qty = std::min(wanted, fills.volume_left);
  if (const InstrumentSpec *spec = instrument(symbol); spec != nullptr && spec->lot_size > 0.0) {
    qty = spec->quantize_quantity(qty);
  }
  return fills.take(qty);
}

// With an order book, an order gets no more than what is shown at prices it accepts
double Engine::shown_in_book(const Order &order, const Market &market, double &price) const {
  const OrderBook *book = current_book(order.symbol, market);
  if (model_ || market.from_bar || book == nullptr) {
    return order.remaining();
  }
  const bool buy = order.side == Side::BUY;
  const bool any_price = order.type == OrderType::MARKET || order.type == OrderType::STOP;
  double shown = 0.0;
  for (const BookLevel &level : buy ? book->asks : book->bids) {
    if (!any_price && (buy ? level.price > order.limit_price : level.price < order.limit_price)) {
      break;
    }
    shown += level.quantity;
  }
  if (shown <= EPSILON) {
    return order.remaining();  // a trade reached the price, though the book doesn't show it
  }
  const double quantity = std::min(order.remaining(), shown);
  if (!any_price) {
    price = book->walk(order.side, quantity).vwap;
  }
  return quantity;
}

std::vector<Report> Engine::on_book(OrderBook book) {
  book.normalize();
  const std::string sym = book.symbol;
  // Advance resting limit-order queue priority based on changes in book depth at their price level
  const auto prev_it = books_.find(sym);
  for (auto &[id, order] : orders_) {
    if (order.symbol != sym || is_done(order.status) || order.type != OrderType::LIMIT) {
      continue;
    }
    const double cur_depth = book.depth_at(order.side, order.limit_price);
    const double prev_depth =
        prev_it != books_.end() ? prev_it->second.depth_at(order.side, order.limit_price) : cur_depth;
    if (cur_depth < prev_depth) {
      order.queue_ahead = std::max(0.0, order.queue_ahead - (prev_depth - cur_depth));
    }
    order.queue_ahead = std::min(order.queue_ahead, cur_depth);
  }
  const double mid = book.mid_price();
  const double bid = book.best_bid();
  const double ask = book.best_ask();
  const int64_t ts = book.timestamp_ms;
  books_[sym] = std::move(book);
  if (mid <= 0.0) {
    return {};
  }
  return on_tick({sym, mid, bid, ask, ts});
}

std::vector<Report> Engine::apply_book_delta(const std::string &symbol, Side side, double price,
                                             double quantity, uint64_t sequence,
                                             int64_t timestamp_ms, bool &gap_detected) {
  gap_detected = false;
  OrderBook &book = books_[symbol];
  if (book.symbol.empty()) {
    book.symbol = symbol;
  }
  const double prev_depth = book.depth_at(side, price);
  const DeltaStatus status = book.apply_delta(side, price, quantity, sequence, timestamp_ms);
  if (status == DeltaStatus::DUPLICATE_OR_OLD) {
    return {};
  }
  if (status == DeltaStatus::SEQUENCE_GAP) {
    gap_detected = true;
  }
  const double cur_depth = book.depth_at(side, price);
  for (auto &[id, order] : orders_) {
    if (order.symbol != symbol || is_done(order.status) || order.type != OrderType::LIMIT ||
        order.side != side || std::abs(order.limit_price - price) > EPSILON) {
      continue;
    }
    if (cur_depth < prev_depth) {
      order.queue_ahead = std::max(0.0, order.queue_ahead - (prev_depth - cur_depth));
    }
    order.queue_ahead = std::min(order.queue_ahead, cur_depth);
  }
  const double mid = book.mid_price();
  if (mid <= 0.0) {
    return {};
  }
  return on_tick({symbol, mid, book.best_bid(), book.best_ask(), book.timestamp_ms});
}

const OrderBook *Engine::order_book(const std::string &symbol) const {
  const auto it = books_.find(symbol);
  return it != books_.end() ? &it->second : nullptr;
}

// The book, unless prices have come in long after its last update
const OrderBook *Engine::current_book(const std::string &symbol, const Market &market) const {
  const OrderBook *book = order_book(symbol);
  const bool old = book != nullptr && market.timestamp_ms - book->timestamp_ms > MAX_BOOK_AGE_MS;
  return old ? nullptr : book;
}

double Engine::taker_price(const Market &market, Side side, const std::string &symbol,
                           double quantity) const {
  if (!model_) {
    const OrderBook *book = current_book(symbol, market);
    if (book != nullptr && !market.from_bar) {
      const double top = side == Side::BUY ? book->best_ask() : book->best_bid();
      const WalkResult walk = book->walk(side, quantity);
      if (walk.filled > EPSILON && top > 0.0) {
        return top + config_.cost_factor * (walk.vwap - top);
      }
    }
  }
  const double quote = side == Side::BUY ? market.ask : market.bid;
  return with_slippage(quote > 0.0 ? quote : market.price, side, symbol, quantity);
}

double Engine::with_slippage(double price, Side side, const std::string &symbol,
                             double quantity) const {
  if (model_) {
    if (!(price > 0.0)) {
      return price;
    }
    const double filled = model_->fill_price(trade_for(symbol, side, false, quantity, price));
    return price + config_.cost_factor * (filled - price);
  }
  return price * (1.0 + sign(side) * config_.slippage_bps * config_.cost_factor / 10000.0);
}

void Engine::refresh_equity(int64_t ts) {
  equity_ = cash_;
  for (const auto &[symbol, position] : positions_) {
    equity_ += position.quantity * position.last_price;
  }
  risk_.update_equity(equity_, ts);
}

void Engine::charge_interest(int64_t ts) {
  const int64_t since = std::exchange(interest_until_ms_, std::max(ts, interest_until_ms_));
  if (config_.live || config_.borrow_rate <= 0.0 || since == 0 || ts <= since) {
    return;
  }
  double borrowed = std::max(0.0, -cash_);
  for (const auto &[symbol, position] : positions_) {
    borrowed += std::max(0.0, -position.quantity * position.last_price);
  }
  const double cost = borrowed * config_.borrow_rate * static_cast<double>(ts - since) / YEAR_MS;
  cash_ -= cost;
  commission_ += cost;
}

// Closes everything before the losses can exceed the account, as a broker would
void Engine::check_margin(int64_t ts, std::vector<Report> &out) {
  const RiskConfig &limits = risk_.config();
  if (config_.live || (limits.max_leverage <= 1.0 && !limits.allow_short)) {
    return;
  }
  double exposure = 0.0;
  for (const auto &[symbol, position] : positions_) {
    exposure += std::abs(position.quantity) * position.last_price;
  }
  const double needed = exposure * std::min(0.25, 0.5 / limits.max_leverage);
  if (exposure <= EPSILON || equity_ >= needed) {
    return;
  }
  for (auto &[id, order] : orders_) {
    out.push_back(finish(order, OrderStatus::CANCELLED, ts, "margin call"));
  }
  for (auto &[symbol, position] : positions_) {
    if (!is_flat(position.quantity)) {
      const Side side = position.quantity > 0.0 ? Side::SELL : Side::BUY;
      const double price = taker_price(markets_[symbol], side, symbol, std::abs(position.quantity));
      trigger_exit(position, price > 0.0 ? price : position.last_price, ts, "margin call",
                   std::abs(position.quantity), out);
    }
  }
  drop_finished();
  refresh_equity(ts);
  risk_.halt("margin call, the losses came too close to the size of the account");
}

void Engine::remove_from_position(const std::string &symbol, double quantity) {
  auto it = positions_.find(symbol);
  if (it == positions_.end() || is_flat(it->second.quantity)) {
    return;
  }
  Position &position = it->second;
  const double removed = std::min(quantity, std::abs(position.quantity));
  const double value = removed * position.average_price;
  position.quantity -= position.quantity > 0.0 ? removed : -removed;
  commission_ += value;
  if (std::abs(position.quantity) < 1e-9) {
    position.quantity = position.average_price = position.best_price = 0.0;
    position.exits = {};
    position.exit_pending = false;
  }
  refresh_equity(markets_[symbol].timestamp_ms);
}

void Engine::restore_account(double cash, double realized_pnl, double commission,
                             double peak_equity) {
  cash_ = cash;
  realized_pnl_ = realized_pnl;
  commission_ = commission;
  risk_.restore_peak(peak_equity);
  equity_ = cash_;
  for (const auto &[symbol, position] : positions_) {
    equity_ += position.quantity * position.last_price;
  }
}

void Engine::restore_limits(const Snapshot &before, const std::string &halt_reason) {
  if (before.day >= 0) {
    risk_.restore_day(before.day, before.day_start_equity, before.halted_today, halt_reason);
  }
  if (before.halted && !before.halted_today) {
    risk_.halt(halt_reason);
  }
}

void Engine::restore_position(const Position &position) {
  auto it = positions_.find(position.symbol);
  if (it != positions_.end()) {
    equity_ -= it->second.quantity * it->second.last_price;
  }
  positions_[position.symbol] = position;
  equity_ += position.quantity * position.last_price;
}

void Engine::restore_order(const Order &order) {
  Order copy = order;
  copy.order_id = next_id_++;
  ids_[copy.client_order_id] = copy.order_id;
  if (copy.is_exit) {
    auto it = positions_.find(copy.symbol);
    if (it != positions_.end()) {
      it->second.exit_pending = true;
    }
  }
  orders_[copy.order_id] = copy;
}

double Engine::last_price(const std::string &symbol) const {
  const auto it = markets_.find(symbol);
  return it == markets_.end() ? 0.0 : it->second.price;
}

Position Engine::position(const std::string &symbol) const {
  const auto it = positions_.find(symbol);
  if (it != positions_.end()) {
    return it->second;
  }
  Position flat;
  flat.symbol = symbol;
  return flat;
}

std::vector<Position> Engine::positions() const {
  std::vector<Position> out;
  for (const auto &[symbol, position] : positions_) {
    if (!is_flat(position.quantity) || position.realized_pnl != 0.0) {
      out.push_back(position);
    }
  }
  return out;
}

std::vector<Order> Engine::open_orders() const {
  std::vector<Order> out;
  for (const auto &[id, order] : orders_) {
    out.push_back(order);
  }
  return out;
}

bool Engine::is_closing(const std::string &symbol) const {
  for (const auto &[id, order] : orders_) {
    if (order.symbol == symbol && !is_done(order.status) && order.reduce_only &&
        order.type == OrderType::MARKET && order.client_order_id.rfind("guard", 0) != 0) {
      return true;
    }
  }
  return false;
}

Snapshot Engine::snapshot() const {
  Snapshot snap;
  snap.initial_cash = config_.initial_cash;
  snap.cash = cash_;
  snap.equity = equity_;
  snap.peak_equity = risk_.peak_equity();
  snap.realized_pnl = realized_pnl_;
  double invested = 0.0;
  for (const auto &[symbol, position] : positions_) {
    snap.unrealized_pnl += position.unrealized_pnl();
    invested += std::abs(position.quantity * position.last_price);
  }
  double waiting = 0.0;
  for (const auto &[id, order] : orders_) {
    if (order.reduce_only || order.is_exit) {
      continue;
    }
    if (order.client_order_id.rfind("guard", 0) == 0) {
      continue;
    }
    const double order_price =
        order.limit_price > 0.0
            ? order.limit_price
            : (order.stop_price > 0.0 ? order.stop_price : last_price(order.symbol));
    waiting += order.remaining() * order_price;
  }
  snap.committed = invested + waiting;
  snap.commission = commission_;
  snap.drawdown = risk_.drawdown();
  snap.max_drawdown = risk_.max_drawdown();
  snap.orders = order_count_;
  snap.fills = fill_count_;
  snap.rejects = reject_count_;
  snap.halted = risk_.halted();
  snap.halted_today = risk_.halted_today();
  snap.day = risk_.day();
  snap.day_start_equity = risk_.day_start_equity();
  return snap;
}

}  // namespace gammatrade::core
