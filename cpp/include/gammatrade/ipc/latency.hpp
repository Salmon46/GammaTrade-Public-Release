#pragma once

// Nanosecond latency summary (p50, p95, p99, p99.9) over steady_clock samples.

#include <algorithm>
#include <chrono>
#include <cstdint>
#include <numeric>
#include <vector>

namespace gammatrade::ipc {

struct LatencySummary {
  double min_ns = 0.0;
  double p50_ns = 0.0;
  double p95_ns = 0.0;
  double p99_ns = 0.0;
  double p999_ns = 0.0;
  double max_ns = 0.0;
  double mean_ns = 0.0;
  uint64_t samples = 0;
};

class LatencyRecorder {
public:
  explicit LatencyRecorder(size_t reserve_count = 0) {
    if (reserve_count > 0) {
      samples_.reserve(reserve_count);
    }
  }

  static int64_t now_ns() noexcept {
    return std::chrono::duration_cast<std::chrono::nanoseconds>(
               std::chrono::steady_clock::now().time_since_epoch())
        .count();
  }

  void record(int64_t elapsed_ns) {
    if (elapsed_ns >= 0) {
      samples_.push_back(elapsed_ns);
    }
  }

  LatencySummary summarize() const {
    LatencySummary out;
    if (samples_.empty()) {
      return out;
    }
    std::vector<int64_t> sorted = samples_;
    std::sort(sorted.begin(), sorted.end());
    const size_t n = sorted.size();
    auto pct = [&](double q) -> double {
      const size_t idx = std::min(n - 1, static_cast<size_t>(q * static_cast<double>(n - 1)));
      return static_cast<double>(sorted[idx]);
    };
    const double sum = std::accumulate(sorted.begin(), sorted.end(), 0.0);
    out.min_ns = static_cast<double>(sorted.front());
    out.p50_ns = pct(0.50);
    out.p95_ns = pct(0.95);
    out.p99_ns = pct(0.99);
    out.p999_ns = pct(0.999);
    out.max_ns = static_cast<double>(sorted.back());
    out.mean_ns = sum / static_cast<double>(n);
    out.samples = static_cast<uint64_t>(n);
    return out;
  }

private:
  std::vector<int64_t> samples_;
};

}  // namespace gammatrade::ipc
