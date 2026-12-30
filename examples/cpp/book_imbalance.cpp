// Level-2 order-book imbalance strategy.
//
// Buys when top-depth bid/ask volume imbalance exceeds +threshold and spread is tight,
// and flattens when imbalance reverses below -threshold.

#include <gammatrade/sdk.hpp>

using namespace gammatrade::sdk;

class BookImbalance : public Strategy {
public:
  static Params defaults() {
    return {{"threshold", 0.35}, {"max_spread_bps", 15.0}, {"depth", 5}, {"allocation", 0.25}};
  }

  explicit BookImbalance(const Params &params)
      : threshold_(params.get("threshold")),
        max_spread_bps_(params.get("max_spread_bps")),
        depth_(params.whole("depth")),
        allocation_(params.get("allocation")) {}

  void on_bar(const GtBar &) override {}

  void on_book(const OrderBookView &book) override {
    if (book.spread_bps() > max_spread_bps_) {
      return;
    }
    const double imb = book.imbalance(depth_);
    const std::string sym(book.symbol());
    const double held = position(sym).quantity;

    if (imb >= threshold_ && held <= 0.0) {
      buy(sym, size(sym, allocation_));
    } else if (imb <= -threshold_ && held > 0.0) {
      close(sym);
    }
  }

private:
  double threshold_;
  double max_spread_bps_;
  int depth_;
  double allocation_;
};

GAMMATRADE_PLUGINS(strategy<BookImbalance>("book_imbalance"))
