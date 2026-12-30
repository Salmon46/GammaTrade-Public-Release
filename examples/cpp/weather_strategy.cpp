// C++ strategy combining market data (M-Adapter bars) with external data (O-Adapter events).
//
// Compile and backtest with a CSV external data stream:
//   gammatrade build examples/cpp/weather_strategy.cpp
//   gammatrade backtest examples/cpp/weather_strategy.dll --external csv_events:path=weather.csv

#include <gammatrade/sdk.hpp>

#include <map>
#include <optional>

using namespace gammatrade::sdk;

class WeatherMomentum : public Strategy {
public:
  static Params defaults() {
    return {{"period", 20}, {"min_temp", 25.0}, {"allocation", 0.5}};
  }

  explicit WeatherMomentum(const Params &params)
      : period_(params.whole("period")),
        min_temp_(params.get("min_temp")),
        allocation_(params.get("allocation")) {}

  void on_data(const DataEvent &event) override {
    if (event.has("temperature_celsius")) {
      latest_temp_ = event.get("temperature_celsius");
    }
  }

  void update(const GtBar &bar) override {
    auto [it, _] = averages_.try_emplace(bar.symbol, EMA(period_));
    it->second.update(bar.close);
  }

  void on_bar(const GtBar &bar) override {
    const auto &ema = averages_.at(bar.symbol);
    if (!ema.ready() || !latest_temp_) {
      return;
    }
    const bool warm = *latest_temp_ >= min_temp_;
    const bool uptrend = bar.close > *ema.value();
    const bool holding = position(bar.symbol).quantity > 0.0;

    if (warm && uptrend && !holding) {
      buy(bar.symbol, size(bar.symbol, allocation_), {bar.close * 0.95});
    } else if ((!warm || !uptrend) && holding) {
      close(bar.symbol);
    }
  }

private:
  int period_;
  double min_temp_;
  double allocation_;
  std::optional<double> latest_temp_;
  std::map<std::string, EMA> averages_;
};

GAMMATRADE_PLUGINS(strategy<WeatherMomentum>("weather_momentum"))
