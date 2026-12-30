#pragma once

/* What a compiled plugin and the engine agree on. Plain C, so that a plugin can come from another
 * compiler than the engine. In C++, use sdk.hpp instead of these structs. */

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Raised whenever something in this file changes. A plugin for another version is refused. */
#define GT_PLUGIN_VERSION 6

#define GT_SYMBOL_SIZE 32
#define GT_ORDER_ID_SIZE 64
#define GT_MESSAGE_SIZE 160
#define GT_BOOK_DEPTH 20

typedef struct GtBar {
  char symbol[GT_SYMBOL_SIZE];
  double open;
  double high;
  double low;
  double close;
  double volume;
  int64_t timestamp_ms;
} GtBar;

/* Single key/value entry inside an external data event (O-Adapter payload). */
typedef struct GtDataField {
  const char *key;
  double value;
  const char *text; /* non-null for string-valued fields, null for numeric fields */
} GtDataField;

/* Normalized external / alternative data observation delivered to Strategy::on_data. */
typedef struct GtDataEvent {
  const char *source;
  int64_t timestamp_ms;
  const GtDataField *fields;
  int32_t field_count;
} GtDataEvent;

typedef struct GtBookLevel {
  double price;
  double quantity;
} GtBookLevel;

/* Level-2 aggregated order book snapshot (up to GT_BOOK_DEPTH levels per side). */
typedef struct GtOrderBook {
  char symbol[GT_SYMBOL_SIZE];
  int64_t timestamp_ms;
  uint64_t sequence;
  int32_t bid_count;
  int32_t ask_count;
  GtBookLevel bids[GT_BOOK_DEPTH];
  GtBookLevel asks[GT_BOOK_DEPTH];
} GtOrderBook;

typedef struct GtOrder {
  uint64_t order_id;
  char client_order_id[GT_ORDER_ID_SIZE];
  char symbol[GT_SYMBOL_SIZE];
  int32_t side;
  int32_t type;
  int32_t time_in_force;
  int32_t status;
  int32_t reduce_only;
  int32_t post_only;
  int32_t triggered;
  int32_t is_exit;
  double quantity;
  double filled_quantity;
  double limit_price;
  double stop_price;
  double average_price;
  double commission;
  int64_t created_ms;
  double exit_stop_loss;
  double exit_take_profit;
  double exit_trailing_pct;
} GtOrder;

typedef struct GtReport {
  uint64_t order_id;
  char client_order_id[GT_ORDER_ID_SIZE];
  char symbol[GT_SYMBOL_SIZE];
  int32_t side;
  int32_t status;
  int32_t reject_reason;
  int32_t is_exit;
  double quantity;
  double filled_quantity;
  double average_price;
  double last_quantity;
  double last_price;
  double commission;
  double realized_pnl;
  int64_t timestamp_ms;
  char message[GT_MESSAGE_SIZE];
} GtReport;

typedef struct GtPosition {
  char symbol[GT_SYMBOL_SIZE];
  double quantity;
  double average_price;
  double realized_pnl;
  double last_price;
  double stop_loss;
  double take_profit;
  double trailing_pct;
  double best_price;
} GtPosition;

typedef struct GtSnapshot {
  double initial_cash;
  double cash;
  double equity;
  double peak_equity;
  double realized_pnl;
  double unrealized_pnl;
  double commission;
  double drawdown;
  double max_drawdown;
  uint64_t orders;
  uint64_t fills;
  uint64_t rejects;
  int32_t halted;
  int32_t halted_today;
  int64_t day;
  double day_start_equity;
  double committed;
} GtSnapshot;

/* What the account holds when an order is checked */
typedef struct GtAccount {
  double position;       /* in the order's symbol, negative when short */
  double gross_exposure; /* value of all positions and opening orders */
  double equity;
  int32_t open_positions;
} GtAccount;

/* In GtRiskRule and GtExecutionModel, any function pointer may be null to keep the engine default. */

/* Asked about each order that opens or adds to a position, after the limits of GtRiskConfig.
 * Orders that only close one always pass, so a rule can't trap anyone in a position. */
typedef struct GtRiskRule {
  void *self;
  /* Returns 1 to allow the order. Otherwise writes the reason, ending with a zero. */
  int32_t (*check)(void *self, const GtOrder *order, double price, const GtAccount *account,
                   char *reason, int32_t capacity);
  /* Optional: called only after every limit and rule approves the order. */
  void (*on_approved)(void *self, const GtOrder *order, double price, const GtAccount *account);
  void (*destroy)(void *self);
} GtRiskRule;

/* A trade that is about to happen in a backtest or paper run */
typedef struct GtTrade {
  const char *symbol;
  int32_t side;
  int32_t is_maker; /* 1 if the order was waiting in the book */
  double quantity;
  double price;
  int64_t timestamp_ms;
  const GtBar *bar; /* the bar it happens in, or null at live prices */
} GtTrade;

/* Decides what trading costs and how much of an order fills */
typedef struct GtExecutionModel {
  void *self;
  double (*commission)(void *self, const GtTrade *trade);
  /* For market and stop orders: the price after spread and slippage */
  double (*fill_price)(void *self, const GtTrade *trade);
  /* How much of trade->quantity fills now */
  double (*fill_quantity)(void *self, const GtTrade *trade);
  void (*destroy)(void *self);
} GtExecutionModel;

/* What a strategy can do. It gets this with every call, and must not keep the pointer. */
typedef struct GtHost {
  void *context;
  /* The engine picks an id if client_order_id is empty. The answer is in the report. */
  void (*submit)(void *context, const GtOrder *order, GtReport *report);
  int32_t (*cancel)(void *context, const char *client_order_id);
  int32_t (*amend)(void *context, const char *client_order_id, double new_quantity,
                   double new_limit_price, double new_stop_price, GtReport *report);
  int32_t (*set_exits)(void *context, const char *symbol, double stop_loss, double take_profit,
                       double trailing_pct);
  void (*position)(void *context, const char *symbol, GtPosition *out);
  void (*account)(void *context, GtSnapshot *out);
  double (*last_price)(void *context, const char *symbol);
  /* Returns 1 if a market close order for symbol is already open. */
  int32_t (*is_closing)(void *context, const char *symbol);
  /* Ends the run with this message */
  void (*fail)(void *context, const char *message);
} GtHost;

typedef struct GtStrategy {
  void *self;
  void (*on_start)(void *self, const GtHost *host);
  /* Called on historical warm-up bars and before each on_bar; must not trade. */
  void (*warm_up)(void *self, const GtBar *bar);
  void (*on_bar)(void *self, const GtHost *host, const GtBar *bar);
  void (*on_tick)(void *self, const GtHost *host, const char *symbol, double price, double bid,
                  double ask, int64_t timestamp_ms);
  void (*on_order)(void *self, const GtHost *host, const GtReport *report);
  void (*on_data)(void *self, const GtHost *host, const GtDataEvent *event);
  void (*on_book)(void *self, const GtHost *host, const GtOrderBook *book);
  void (*destroy)(void *self);
} GtStrategy;

typedef struct GtParam {
  const char *name;
  double value;
} GtParam;

enum { GT_STRATEGY = 1, GT_RISK_RULE = 2, GT_EXECUTION_MODEL = 3 };

typedef struct GtPluginInfo {
  int32_t kind;
  const char *name;
  const GtParam *defaults;
  int32_t default_count;
  /* Fills the struct that belongs to the kind. Returns 0 and writes the error if a value is bad. */
  int32_t (*create)(const GtParam *params, int32_t count, void *out, char *error, int32_t capacity);
} GtPluginInfo;

/* A plugin library exports these two:
 *   int32_t gt_plugin_version(void);
 *   int32_t gt_plugin_list(const GtPluginInfo **out);   returns how many there are */

#ifdef __cplusplus
}
#endif
