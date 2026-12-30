#pragma once

#include "gammatrade/types.hpp"

#include <string>

namespace gammatrade::core {

struct AccountView;

// Parts of the engine that can be replaced. plugin.h has the same for other compilers and
// languages, and plugins.hpp turns one into the other.

class RiskRule {
public:
  virtual ~RiskRule() = default;
  // Why the order is refused, or an empty string
  virtual std::string check(const Order &order, double price, const AccountView &account) = 0;
  // Called only after every limit and rule has approved the order (when record is true).
  virtual void on_approved(const Order &, double, const AccountView &) {}
};

struct Trade {
  const std::string &symbol;
  Side side;
  bool is_maker;
  double quantity;
  double price;
  int64_t timestamp_ms;
  const Bar *bar;  // null at live prices
};

class ExecutionModel {
public:
  virtual ~ExecutionModel() = default;
  virtual double commission(const Trade &trade) = 0;
  virtual double fill_price(const Trade &trade) = 0;
  virtual double fill_quantity(const Trade &trade) = 0;
};

}  // namespace gammatrade::core
