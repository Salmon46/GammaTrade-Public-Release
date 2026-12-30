#include "gammatrade/plugins.hpp"

#include "gammatrade/risk_manager.hpp"

#include <algorithm>
#include <cmath>
#include <cstring>
#include <sstream>
#include <stdexcept>
#include <utility>

#if defined(_WIN32)
#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#include <windows.h>
#else
#include <dlfcn.h>
#endif

namespace gammatrade::core {

namespace {
template <size_t N>
void copy_text(char (&out)[N], const std::string &text) {
  const size_t size = std::min(text.size(), N - 1);
  std::memcpy(out, text.data(), size);
  out[size] = '\0';
}

template <typename Part>
class Owned {
public:
  explicit Owned(const Part &part) : part_(part) {}
  Owned(const Owned &) = delete;
  Owned &operator=(const Owned &) = delete;
  ~Owned() {
    if (part_.destroy != nullptr) {
      part_.destroy(part_.self);
    }
  }
  const Part *operator->() const { return &part_; }

private:
  Part part_;
};

class PluginRule : public RiskRule {
public:
  explicit PluginRule(const GtRiskRule &rule) : rule_(rule) {}

  std::string check(const Order &order, double price, const AccountView &account) override {
    if (rule_->check == nullptr) {
      return "";
    }
    GtOrder c_order{};
    to_c(order, c_order);
    const GtAccount c_account{account.position, account.gross_exposure, account.equity,
                              account.open_positions};
    char reason[GT_MESSAGE_SIZE] = "";
    if (rule_->check(rule_->self, &c_order, price, &c_account, reason, GT_MESSAGE_SIZE) != 0) {
      return "";
    }
    reason[GT_MESSAGE_SIZE - 1] = '\0';
    return reason[0] != '\0' ? reason : "refused by a risk rule";
  }

  void on_approved(const Order &order, double price, const AccountView &account) override {
    if (rule_->on_approved == nullptr) {
      return;
    }
    GtOrder c_order{};
    to_c(order, c_order);
    const GtAccount c_account{account.position, account.gross_exposure, account.equity,
                              account.open_positions};
    rule_->on_approved(rule_->self, &c_order, price, &c_account);
  }

private:
  Owned<GtRiskRule> rule_;
};

class PluginModel : public ExecutionModel {
public:
  PluginModel(const GtExecutionModel &model, const EngineConfig &config)
      : model_(model), config_(config) {}

  double commission(const Trade &trade) override {
    const double usual = trade.quantity * trade.price * config_.commission_bps / 10000.0;
    return call(model_->commission, trade, usual);
  }

  double fill_price(const Trade &trade) override {
    const double way = trade.side == Side::BUY ? 1.0 : -1.0;
    const double price =
        call(model_->fill_price, trade, trade.price * (1.0 + way * config_.slippage_bps / 10000.0));
    return price > 0.0 ? price : trade.price;
  }

  double fill_quantity(const Trade &trade) override {
    return std::clamp(call(model_->fill_quantity, trade, trade.quantity), 0.0, trade.quantity);
  }

private:
  double call(double (*function)(void *, const GtTrade *), const Trade &trade, double usual) {
    if (function == nullptr) {
      return usual;
    }
    GtBar bar{};
    if (trade.bar != nullptr) {
      copy_text(bar.symbol, trade.bar->symbol);
      bar.open = trade.bar->open;
      bar.high = trade.bar->high;
      bar.low = trade.bar->low;
      bar.close = trade.bar->close;
      bar.volume = trade.bar->volume;
      bar.timestamp_ms = trade.bar->timestamp_ms;
    }
    const GtTrade c_trade{trade.symbol.c_str(),  static_cast<int32_t>(trade.side), trade.is_maker,
                          trade.quantity,        trade.price,
                          trade.timestamp_ms,    trade.bar != nullptr ? &bar : nullptr};
    const double value = function(model_->self, &c_trade);
    return std::isfinite(value) ? value : usual;
  }

  Owned<GtExecutionModel> model_;
  EngineConfig config_;
};

void *open_library(const std::string &path, std::string &error) {
#if defined(_WIN32)
  const int size = MultiByteToWideChar(CP_UTF8, 0, path.c_str(), -1, nullptr, 0);
  std::wstring wide(static_cast<size_t>(size), L'\0');
  MultiByteToWideChar(CP_UTF8, 0, path.c_str(), -1, wide.data(), size);
  HMODULE module = LoadLibraryW(wide.c_str());
  if (module == nullptr) {
    error = "Windows error " + std::to_string(GetLastError());
  }
  return reinterpret_cast<void *>(module);
#else
  void *library = dlopen(path.c_str(), RTLD_NOW | RTLD_LOCAL);
  if (library == nullptr) {
    error = dlerror();
  }
  return library;
#endif
}

template <typename Function>
Function find(void *library, const char *name) {
#if defined(_WIN32)
  return reinterpret_cast<Function>(
      reinterpret_cast<void *>(GetProcAddress(reinterpret_cast<HMODULE>(library), name)));
#else
  return reinterpret_cast<Function>(dlsym(library, name));
#endif
}
}  // namespace

void to_c(const Order &order, GtOrder &out) {
  out.order_id = order.order_id;
  copy_text(out.client_order_id, order.client_order_id);
  copy_text(out.symbol, order.symbol);
  out.side = static_cast<int32_t>(order.side);
  out.type = static_cast<int32_t>(order.type);
  out.time_in_force = static_cast<int32_t>(order.time_in_force);
  out.status = static_cast<int32_t>(order.status);
  out.reduce_only = order.reduce_only;
  out.post_only = order.post_only;
  out.triggered = order.triggered;
  out.is_exit = order.is_exit;
  out.quantity = order.quantity;
  out.filled_quantity = order.filled_quantity;
  out.limit_price = order.limit_price;
  out.stop_price = order.stop_price;
  out.average_price = order.average_price;
  out.commission = order.commission;
  out.created_ms = order.created_ms;
  out.exit_stop_loss = order.exits.stop_loss;
  out.exit_take_profit = order.exits.take_profit;
  out.exit_trailing_pct = order.exits.trailing_pct;
}

std::unique_ptr<RiskRule> wrap(const GtRiskRule &rule) { return std::make_unique<PluginRule>(rule); }

std::unique_ptr<ExecutionModel> wrap(const GtExecutionModel &model, const EngineConfig &config) {
  return std::make_unique<PluginModel>(model, config);
}

std::vector<GtPluginInfo> load_library(const std::string &path) {
  std::string error;
  void *library = open_library(path, error);
  if (library == nullptr) {
    throw std::runtime_error("cannot load " + path + ": " + error);
  }
  const auto version = find<int32_t (*)()>(library, "gt_plugin_version");
  const auto list = find<int32_t (*)(const GtPluginInfo **)>(library, "gt_plugin_list");
  if (version == nullptr || list == nullptr) {
    throw std::runtime_error(path + " is not a GammaTrade plugin");
  }
  if (version() != GT_PLUGIN_VERSION) {
    throw std::runtime_error(path + " was built for another version of GammaTrade. Build it again");
  }
  const GtPluginInfo *plugins = nullptr;
  const int32_t count = list(&plugins);
  return {plugins, plugins + count};
}

std::unique_ptr<RiskRule> create_risk_rule(const std::vector<GtPluginInfo> &plugins,
                                           const std::string &spec) {
  const size_t colon = spec.find(':');
  const std::string name = spec.substr(0, colon);
  std::vector<std::pair<std::string, double>> values;
  std::istringstream rest(colon == std::string::npos ? "" : spec.substr(colon + 1));
  for (std::string item; std::getline(rest, item, ',');) {
    const size_t equals = item.find('=');
    size_t used = 0;
    double value = 0.0;
    try {
      value = equals == std::string::npos ? 0.0 : std::stod(item.substr(equals + 1), &used);
    } catch (const std::exception &) {
    }
    if (used == 0 || used != item.size() - equals - 1) {
      throw std::runtime_error("risk rule " + spec + ": write name:parameter=number");
    }
    values.emplace_back(item.substr(0, equals), value);
  }
  std::vector<GtParam> params;
  for (const auto &[key, value] : values) {
    params.push_back({key.c_str(), value});
  }
  for (const GtPluginInfo &info : plugins) {
    if (info.kind == GT_RISK_RULE && name == info.name) {
      GtRiskRule rule{};
      char error[GT_MESSAGE_SIZE] = "";
      if (info.create(params.data(), static_cast<int32_t>(params.size()), &rule, error,
                      GT_MESSAGE_SIZE) == 0) {
        throw std::runtime_error("risk rule " + name + ": " + error);
      }
      return wrap(rule);
    }
  }
  throw std::runtime_error("no risk rule called " + name);
}

}  // namespace gammatrade::core
