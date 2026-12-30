// Standalone C++ market data adapter publishing gammatrade::Tick Protobuf messages to gt:ticks:<source>.
//
// Build against hiredis + libprotobuf (same dependencies used by services/router/CMakeLists.txt):
//   protoc --cpp_out=. proto/gammatrade.proto
//   g++ -std=c++17 -O2 examples/cpp/market_adapter_redis.cpp gammatrade.pb.cc -lhiredis -lprotobuf -o m_adapter

#include "gammatrade.pb.h"
#include <hiredis/hiredis.h>

#include <chrono>
#include <cstdlib>
#include <iostream>
#include <string>

namespace {

int64_t now_ms() {
  return std::chrono::duration_cast<std::chrono::milliseconds>(
             std::chrono::system_clock::now().time_since_epoch())
      .count();
}

void publish_tick(redisContext *ctx, const std::string &channel, const std::string &symbol,
                  double price, double bid, double ask, double volume) {
  gammatrade::Tick tick;
  tick.set_symbol(symbol);
  tick.set_price(price);
  tick.set_bid(bid);
  tick.set_ask(ask);
  tick.set_volume(volume);
  tick.set_timestamp_ms(now_ms());

  std::string payload;
  tick.SerializeToString(&payload);

  auto *reply = static_cast<redisReply *>(
      redisCommand(ctx, "PUBLISH %s %b", channel.c_str(), payload.data(), payload.size()));
  if (reply != nullptr) {
    freeReplyObject(reply);
  }
}

}  // namespace

int main() {
  const char *host = std::getenv("REDIS_HOST") ? std::getenv("REDIS_HOST") : "127.0.0.1";
  const int port = std::getenv("REDIS_PORT") ? std::atoi(std::getenv("REDIS_PORT")) : 6379;
  const std::string source =
      std::getenv("ADAPTER_SOURCE") ? std::getenv("ADAPTER_SOURCE") : "cpp_feed";
  const std::string channel = "gt:ticks:" + source;

  redisContext *ctx = redisConnect(host, port);
  if (ctx == nullptr || ctx->err) {
    std::cerr << "Redis connection failed: " << (ctx ? ctx->errstr : "allocation error") << "\n";
    return 1;
  }

  // Replace this sample tick with your exchange WebSocket/FIX feed callback.
  publish_tick(ctx, channel, "BTC/USD", 65000.0, 64999.5, 65000.5, 0.25);
  std::cout << "Published normalized Tick protobuf to " << channel << "\n";

  redisFree(ctx);
  return 0;
}
