#pragma once

// Aggregated L2 order book with incremental deltas, sequence checks, and depth walks.

#include "gammatrade/types.hpp"

#include <algorithm>
#include <cmath>
#include <cstdint>
#include <string>
#include <vector>

namespace gammatrade::core {

struct BookLevel {
  double price = 0.0;
  double quantity = 0.0;
};

struct WalkResult {
  double filled = 0.0;
  double vwap = 0.0;
  double worst_price = 0.0;
  int levels_consumed = 0;
};

enum class DeltaStatus : int32_t {
  APPLIED = 0,
  DUPLICATE_OR_OLD = 1,
  SEQUENCE_GAP = 2,
};

struct OrderBook {
  std::string symbol;
  int64_t timestamp_ms = 0;
  uint64_t sequence = 0;
  std::vector<BookLevel> bids;  // sorted descending by price
  std::vector<BookLevel> asks;  // sorted ascending by price

  void normalize() {
    auto prune = [](std::vector<BookLevel> &levels) {
      levels.erase(std::remove_if(levels.begin(), levels.end(),
                                  [](const BookLevel &l) { return l.price <= 0.0 || l.quantity <= 0.0; }),
                   levels.end());
    };
    prune(bids);
    prune(asks);
    std::sort(bids.begin(), bids.end(),
              [](const BookLevel &a, const BookLevel &b) { return a.price > b.price; });
    std::sort(asks.begin(), asks.end(),
              [](const BookLevel &a, const BookLevel &b) { return a.price < b.price; });
  }

  // Apply an incremental L2 price-level delta in O(log N) lookup without re-sorting.
  // quantity <= 0 removes the level. Detects sequence gaps when sequence numbers are monotonic (> 0).
  DeltaStatus apply_delta(Side side, double price, double quantity, uint64_t seq, int64_t ts_ms) {
    DeltaStatus status = DeltaStatus::APPLIED;
    if (seq > 0) {
      if (sequence > 0) {
        if (seq <= sequence) {
          return DeltaStatus::DUPLICATE_OR_OLD;
        }
        if (seq > sequence + 1) {
          status = DeltaStatus::SEQUENCE_GAP;
        }
      }
      sequence = seq;
    }
    if (ts_ms > 0) {
      timestamp_ms = ts_ms;
    }
    if (!(price > 0.0) || !std::isfinite(price)) {
      return status;
    }

    static constexpr double PRICE_EPS = 1e-12;
    if (side == Side::BUY) {
      auto it = std::lower_bound(bids.begin(), bids.end(), price,
                                 [](const BookLevel &lvl, double p) { return lvl.price > p + PRICE_EPS; });
      const bool match = (it != bids.end() && std::abs(it->price - price) <= PRICE_EPS);
      if (quantity <= 0.0 || !std::isfinite(quantity)) {
        if (match) {
          bids.erase(it);
        }
      } else if (match) {
        it->quantity = quantity;
      } else {
        bids.insert(it, {price, quantity});
      }
    } else {
      auto it = std::lower_bound(asks.begin(), asks.end(), price,
                                 [](const BookLevel &lvl, double p) { return lvl.price + PRICE_EPS < p; });
      const bool match = (it != asks.end() && std::abs(it->price - price) <= PRICE_EPS);
      if (quantity <= 0.0 || !std::isfinite(quantity)) {
        if (match) {
          asks.erase(it);
        }
      } else if (match) {
        it->quantity = quantity;
      } else {
        asks.insert(it, {price, quantity});
      }
    }
    return status;
  }

  // Resting book depth at an exact price level on the same side (for limit queue initialization).
  double depth_at(Side side, double price) const {
    static constexpr double PRICE_EPS = 1e-12;
    if (side == Side::BUY) {
      auto it = std::lower_bound(bids.begin(), bids.end(), price,
                                 [](const BookLevel &lvl, double p) { return lvl.price > p + PRICE_EPS; });
      if (it != bids.end() && std::abs(it->price - price) <= PRICE_EPS) {
        return it->quantity;
      }
      return 0.0;
    }
    auto it = std::lower_bound(asks.begin(), asks.end(), price,
                               [](const BookLevel &lvl, double p) { return lvl.price + PRICE_EPS < p; });
    if (it != asks.end() && std::abs(it->price - price) <= PRICE_EPS) {
      return it->quantity;
    }
    return 0.0;
  }

  double best_bid() const { return bids.empty() ? 0.0 : bids.front().price; }
  double best_ask() const { return asks.empty() ? 0.0 : asks.front().price; }

  double mid_price() const {
    if (!bids.empty() && !asks.empty()) {
      return 0.5 * (bids.front().price + asks.front().price);
    }
    return !bids.empty() ? bids.front().price : (!asks.empty() ? asks.front().price : 0.0);
  }

  double spread() const {
    return (!bids.empty() && !asks.empty()) ? (asks.front().price - bids.front().price) : 0.0;
  }

  double spread_bps() const {
    const double mid = mid_price();
    return mid > 0.0 ? 10000.0 * spread() / mid : 0.0;
  }

  // Order book imbalance across top `depth` levels in [-1.0, +1.0].
  double imbalance(size_t depth = 5) const {
    double bid_vol = 0.0;
    double ask_vol = 0.0;
    for (size_t i = 0; i < std::min(depth, bids.size()); ++i) {
      bid_vol += bids[i].quantity;
    }
    for (size_t i = 0; i < std::min(depth, asks.size()); ++i) {
      ask_vol += asks[i].quantity;
    }
    const double total = bid_vol + ask_vol;
    return total > 0.0 ? (bid_vol - ask_vol) / total : 0.0;
  }

  double total_depth(Side side) const {
    const auto &levels = (side == Side::BUY) ? asks : bids;
    double sum = 0.0;
    for (const auto &l : levels) {
      sum += l.quantity;
    }
    return sum;
  }

  // Walk opposite-side book depth for a market order of `quantity`, returning VWAP and fill depth.
  WalkResult walk(Side side, double quantity) const {
    WalkResult out;
    if (quantity <= 0.0) {
      return out;
    }
    const auto &levels = (side == Side::BUY) ? asks : bids;
    double remaining = quantity;
    double notional = 0.0;
    for (const auto &level : levels) {
      if (remaining <= 1e-12) {
        break;
      }
      const double take = std::min(remaining, level.quantity);
      if (take <= 0.0) {
        continue;
      }
      notional += take * level.price;
      out.filled += take;
      out.worst_price = level.price;
      ++out.levels_consumed;
      remaining -= take;
    }
    if (out.filled > 0.0) {
      out.vwap = notional / out.filled;
    }
    return out;
  }
};

}  // namespace gammatrade::core
