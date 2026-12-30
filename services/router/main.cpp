// Order router: reads orders from Redis, checks them against the account's limits, and passes
// them on to the execution service of their venue.

#include "redis.hpp"
#include "router.hpp"

#include <prometheus/counter.h>
#include <prometheus/exposer.h>
#include <prometheus/histogram.h>
#include <prometheus/registry.h>
#include <spdlog/spdlog.h>

#include <chrono>
#include <csignal>
#include <cstdlib>
#include <thread>

using namespace gammatrade;
using router::Redis;

namespace {

const std::string ORDERS = "gt:orders";
const std::string UPDATES = "gt:updates";
const std::string IN_FLIGHT = "gt:in_flight";
const std::string PEAKS = "gt:peaks";
const std::string GROUP = "router";

volatile std::sig_atomic_t stopping = 0;

int64_t now_ms() {
  using namespace std::chrono;
  return duration_cast<milliseconds>(system_clock::now().time_since_epoch()).count();
}

std::string env(const char *name, const std::string &fallback) {
  const char *value = std::getenv(name);
  return value && *value ? value : fallback;
}

double env_number(const char *name, double fallback) {
  const std::string text = env(name, "");
  if (text.empty()) {
    return fallback;
  }
  size_t used = 0;
  double value = 0.0;
  try {
    value = std::stod(text, &used);
  } catch (const std::exception &) {
  }
  if (used != text.size()) {
    throw std::invalid_argument(std::string(name) + " must be a number, not " + text);
  }
  return value;
}

core::RiskConfig read_limits() {
  core::RiskConfig limits;
  limits.max_order_size = env_number("ACCOUNT_MAX_ORDER_SIZE", 0);
  limits.max_order_value = env_number("ACCOUNT_MAX_ORDER_VALUE", 0);
  limits.max_position_value = env_number("ACCOUNT_MAX_POSITION_VALUE", 0);
  limits.max_drawdown = env_number("ACCOUNT_MAX_DRAWDOWN", 0.2);
  limits.max_daily_loss = env_number("ACCOUNT_MAX_DAILY_LOSS", 0.05);
  limits.max_leverage = env_number("ACCOUNT_MAX_LEVERAGE", 1);
  limits.max_positions = static_cast<int32_t>(env_number("ACCOUNT_MAX_POSITIONS", 0));
  limits.max_orders_per_second = static_cast<int32_t>(env_number("ACCOUNT_MAX_ORDERS_PER_SECOND", 50));
  limits.allow_short = env("ACCOUNT_ALLOW_SHORT", "false") == "true";
  return limits;
}

struct Metrics {
  std::shared_ptr<prometheus::Registry> registry = std::make_shared<prometheus::Registry>();
  prometheus::Family<prometheus::Counter> &orders = prometheus::BuildCounter()
                                                        .Name("gammatrade_router_orders_total")
                                                        .Help("Orders by result of the risk checks")
                                                        .Register(*registry);
  prometheus::Counter &approved = orders.Add({{"result", "approved"}});
  prometheus::Counter &rejected = orders.Add({{"result", "rejected"}});
  prometheus::Histogram &latency = prometheus::BuildHistogram()
                                       .Name("gammatrade_router_seconds")
                                       .Help("Time from reading an order to passing it on")
                                       .Register(*registry)
                                       .Add({}, prometheus::Histogram::BucketBoundaries{
                                                    1e-4, 2.5e-4, 5e-4, 1e-3, 2.5e-3, 5e-3, 1e-2, 1e-1});
};

class Service {
public:
  Service(router::Router &router, Metrics &metrics, const std::string &host, int port)
      : router_(router), metrics_(metrics), redis_(host, port) {
    redis_.create_group(ORDERS, GROUP);
    redis_.create_group(UPDATES, GROUP);
  }

  void run() {
    spdlog::info("Ready");
    // First what an earlier run read but didn't finish
    for (bool unfinished = true; !stopping;) {
      const auto entries = redis_.read_group({ORDERS, UPDATES}, GROUP, unfinished);
      for (const auto &entry : entries) {
        entry.stream == ORDERS ? on_order(entry) : on_update(entry);
      }
      unfinished = unfinished && !entries.empty();
    }
  }

private:
  void on_order(const router::StreamEntry &entry) {
    const auto started = std::chrono::steady_clock::now();
    OrderRequest order;
    if (!order.ParseFromString(entry.data)) {
      spdlog::error("Skipping an order that can't be read: {}", entry.id);
      redis_.run({"XACK", ORDERS, GROUP, entry.id});
      return;
    }
    const Redis::Command done{"XACK", ORDERS, GROUP, entry.id};
    const Redis::Command pass_on{"XADD",  "gt:orders:" + order.venue(), "MAXLEN", "~", "10000", "*",
                                 "data", entry.data};
    if (order.action() == OrderRequest::CANCEL) {
      redis_.transaction({pass_on, done});
      return;
    }

    if (redis_.get({"GETDEL", "gt:resume"})) {
      router_.resume(now_ms());
      redis_.run({"DEL", PEAKS});  // or the old peak would stop trading again
      spdlog::warn("Trading was resumed by hand");
    }
    std::optional<Account> account;
    if (const auto data = redis_.get({"GET", "gt:account:" + order.venue()})) {
      account.emplace();
      if (!account->ParseFromString(*data)) {
        account.reset();
      }
    }
    if (const auto peak = redis_.get({"HGET", PEAKS, order.venue()})) {
      router_.restore_peak(order.venue(), std::stod(*peak));
    }
    const std::string manual_halt = redis_.get({"GET", "gt:halt"}).value_or("");
    const std::string problem = router_.check(order, account, manual_halt, now_ms());
    const std::string side = order.side() == 1 ? "BUY" : "SELL";

    if (problem.empty()) {
      router_.add_in_flight(order);
      redis_.transaction({pass_on,
                          {"HSET", IN_FLIGHT, order.client_order_id(), entry.data},
                          {"HSET", PEAKS, order.venue(), std::to_string(router_.peak_equity(order.venue()))},
                          done});
      metrics_.approved.Increment();
      spdlog::info("{} {} {} for {} goes to {}", side, order.quantity(), order.symbol(), order.strategy(),
                   order.venue());
    } else {
      OrderUpdate update;
      update.set_client_order_id(order.client_order_id());
      update.set_strategy(order.strategy());
      update.set_venue(order.venue());
      update.set_symbol(order.symbol());
      update.set_side(order.side());
      update.set_status(static_cast<int>(core::OrderStatus::REJECTED));
      update.set_quantity(order.quantity());
      update.set_message("account limits: " + problem);
      update.set_timestamp_ms(now_ms());
      const std::string data = update.SerializeAsString();
      redis_.transaction({{"SET", "gt:order:" + order.client_order_id(), data, "EX", "604800"},
                          {"XADD", UPDATES, "MAXLEN", "~", "100000", "*", "data", data},
                          done});
      metrics_.rejected.Increment();
      spdlog::warn("{} {} {} for {} was refused: {}", side, order.quantity(), order.symbol(), order.strategy(),
                   problem);
    }
    metrics_.latency.Observe(
        std::chrono::duration<double>(std::chrono::steady_clock::now() - started).count());
  }

  void on_update(const router::StreamEntry &entry) {
    OrderUpdate update;
    if (update.ParseFromString(entry.data)) {
      router_.on_update(update);
      if (update.status() >= static_cast<int>(core::OrderStatus::FILLED)) {
        redis_.run({"HDEL", IN_FLIGHT, update.client_order_id()});
      }
    }
    redis_.run({"XACK", UPDATES, GROUP, entry.id});
  }

  router::Router &router_;
  Metrics &metrics_;
  Redis redis_;
};

void load_in_flight(router::Router &router, const std::string &host, int port) {
  Redis redis(host, port);
  for (const std::string &data : redis.list({"HVALS", IN_FLIGHT})) {
    OrderRequest order;
    if (order.ParseFromString(data)) {
      router.add_in_flight(order);
    }
  }
}

}  // namespace

int main() {
  std::signal(SIGINT, [](int) { stopping = 1; });
  std::signal(SIGTERM, [](int) { stopping = 1; });
  spdlog::flush_on(spdlog::level::info);
  try {
    const std::string rules = env("ACCOUNT_RULES", "");
    router::Router router(read_limits(), router::read_rules(rules));
    if (!rules.empty()) {
      spdlog::info("Rules for each account: {}", rules);
    }
    Metrics metrics;
    prometheus::Exposer exposer("0.0.0.0:" + env("METRICS_PORT", "8000"));
    exposer.RegisterCollectable(metrics.registry);

    const std::string host = env("REDIS_HOST", "localhost");
    const int port = static_cast<int>(env_number("REDIS_PORT", 6379));
    while (!stopping) {
      try {
        load_in_flight(router, host, port);
        Service(router, metrics, host, port).run();
      } catch (const router::RedisError &error) {
        if (!stopping) {
          spdlog::error("Redis: {}. Trying again", error.what());
          std::this_thread::sleep_for(std::chrono::seconds(2));
        }
      }
    }
  } catch (const std::exception &error) {
    spdlog::critical("{}", error.what());
    return 1;
  }
  spdlog::info("Stopped");
  return 0;
}
