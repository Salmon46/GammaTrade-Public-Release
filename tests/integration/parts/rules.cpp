// A rule for the router, compiled and loaded by the integration test
#include <gammatrade/sdk.hpp>

using namespace gammatrade::sdk;

class Largest : public RiskRule {
public:
  static Params defaults() { return {{"most", 10}}; }
  explicit Largest(const Params &params) : most_(params.get("most")) {}

  std::string check(const GtOrder &order, double, const GtAccount &) override {
    return order.quantity > most_ ? "more pieces than allowed" : "";
  }

private:
  double most_;
};

GAMMATRADE_PLUGINS(risk_rule<Largest>("largest"))
