#pragma once

// Plain-data message structs passed across shared-memory SPSC rings.

#include <cstdint>
#include <type_traits>

namespace gammatrade::ipc {

enum class MarketEventKind : int32_t {
  BAR = 1,
  TICK = 2,
  SHUTDOWN = 99,
};

struct alignas(64) ShmMarketEvent {
  int32_t kind = 0;
  int32_t reserved = 0;
  int64_t send_ns = 0;
  int64_t timestamp_ms = 0;
  char symbol[32] = {};
  double open = 0.0;
  double high = 0.0;
  double low = 0.0;
  double close = 0.0;
  double volume = 0.0;
  double bid = 0.0;
  double ask = 0.0;
};

struct alignas(64) ShmOrderSignal {
  int32_t kind = 1;  // 1 = order/report, 99 = shutdown
  int32_t side = 0;
  int32_t order_type = 0;
  int32_t status = 0;
  int64_t ingest_ns = 0;
  int64_t emit_ns = 0;
  uint64_t order_id = 0;
  char client_order_id[64] = {};
  char symbol[32] = {};
  double quantity = 0.0;
  double limit_price = 0.0;
  double fill_price = 0.0;
};

static_assert(std::is_trivially_copyable_v<ShmMarketEvent>, "ShmMarketEvent must be POD");
static_assert(std::is_trivially_copyable_v<ShmOrderSignal>, "ShmOrderSignal must be POD");

}  // namespace gammatrade::ipc
