#pragma once

/* C interface to the engine. Python loads it with ctypes, so the wheel does not depend on a
 * Python version. gammatrade/core/_native.py mirrors the structs here and in plugin.h. */

#include "gammatrade/plugin.h"

#if defined(_WIN32)
#if defined(GAMMATRADE_CORE_EXPORTS)
#define GT_API __declspec(dllexport)
#else
#define GT_API __declspec(dllimport)
#endif
#else
#define GT_API __attribute__((visibility("default")))
#endif

#ifdef __cplusplus
extern "C" {
#endif

/* Raised whenever a struct or function changes */
#define GT_ABI_VERSION 11

typedef struct GtEngine GtEngine;

typedef struct GtEngineConfig {
  double initial_cash;
  double slippage_bps;
  double commission_bps;
  double max_volume_share;
  double borrow_rate;
  double cost_factor;
  int64_t latency_ms;
  int32_t live;
  int32_t fill_on_next_tick;
} GtEngineConfig;

typedef struct GtRiskConfig {
  double max_order_size;
  double max_order_value;
  double max_position_value;
  double max_drawdown;
  double max_daily_loss;
  double max_leverage;
  int32_t max_positions;
  int32_t max_orders_per_second;
  int32_t allow_short;
  double max_price_deviation_pct;
  int64_t max_staleness_ms;
} GtRiskConfig;

typedef struct GtInstrumentSpec {
  char symbol[GT_SYMBOL_SIZE];
  double tick_size;
  double lot_size;
  double min_notional;
  double maker_fee_bps;
  double taker_fee_bps;
} GtInstrumentSpec;

GT_API int32_t gt_abi_version(void);

GT_API GtEngine *gt_engine_create(const GtEngineConfig *config, const GtRiskConfig *risk);
GT_API void gt_engine_destroy(GtEngine *engine);

/* Parts that take over a decision of the engine. It calls destroy() on them when it is done.
 * Without them, GtRiskConfig and GtEngineConfig decide alone. */
GT_API void gt_engine_add_risk_rule(GtEngine *engine, const GtRiskRule *rule);
GT_API void gt_engine_set_execution_model(GtEngine *engine, const GtExecutionModel *model);
GT_API void gt_engine_register_instrument(GtEngine *engine, const GtInstrumentSpec *spec);

/* Compiled plugins. A library stays loaded until the process ends. */
typedef struct GtLibrary GtLibrary;
GT_API const GtLibrary *gt_library_open(const char *path, char *error, int32_t capacity);
GT_API int32_t gt_library_size(const GtLibrary *library);
GT_API const GtPluginInfo *gt_library_plugin(const GtLibrary *library, int32_t index);

/* Runs a compiled strategy over bars (and optional O-Adapter events) sorted by time, entirely in
 * C++. The first old_bars warm up indicators without invoking on_bar. equity and exposed receive
 * one entry per distinct bar timestamp and require capacity >= count. Returns step count, or -1
 * with error populated on failure. All order reports remain queued in the engine. */
GT_API int32_t gt_backtest(GtEngine *engine, const GtStrategy *strategy, const GtBar *bars,
                           int32_t count, int32_t old_bars, const GtDataEvent *events,
                           int32_t event_count, double *equity, uint8_t *exposed, char *error,
                           int32_t capacity);

/* Return how many reports are waiting. Read them with gt_engine_take_reports(). */
GT_API int32_t gt_engine_on_bars(GtEngine *engine, const GtBar *bars, int32_t count);
GT_API int32_t gt_engine_on_tick(GtEngine *engine, const char *symbol, double price, double bid,
                                 double ask, int64_t timestamp_ms);
GT_API int32_t gt_engine_on_book(GtEngine *engine, const GtOrderBook *book);
/* Apply an incremental L2 delta; writes 1 to gap_detected on sequence gap. */
GT_API int32_t gt_engine_on_book_delta(GtEngine *engine, const char *symbol, int32_t side,
                                       double price, double quantity, uint64_t sequence,
                                       int64_t timestamp_ms, int32_t *gap_detected);
GT_API int32_t gt_engine_waiting(const GtEngine *engine);
GT_API int32_t gt_engine_take_reports(GtEngine *engine, GtReport *out, int32_t capacity);

GT_API void gt_engine_submit(GtEngine *engine, const GtOrder *order, GtReport *out);
/* These return 1 if something changed */
GT_API int32_t gt_engine_cancel(GtEngine *engine, const char *client_order_id, GtReport *out);
GT_API int32_t gt_engine_amend(GtEngine *engine, const char *client_order_id, double new_quantity,
                               double new_limit_price, double new_stop_price, int64_t now_ms,
                               GtReport *out);
/* Returns 1 if the change is allowed. record counts it towards the rate limit. */
GT_API int32_t gt_engine_check_amend(GtEngine *engine, const char *client_order_id,
                                     double new_quantity, double new_limit_price,
                                     double new_stop_price, int64_t now_ms, int32_t record,
                                     GtReport *out);
GT_API int32_t gt_engine_set_exits(GtEngine *engine, const char *symbol, double stop_loss,
                                   double take_profit, double trailing_pct);
GT_API int32_t gt_engine_venue_update(GtEngine *engine, const char *client_order_id,
                                      int32_t status, double filled_quantity,
                                      double average_price, double commission,
                                      int64_t timestamp_ms, const char *message, GtReport *out);

GT_API void gt_engine_remove_from_position(GtEngine *engine, const char *symbol, double quantity);
GT_API void gt_engine_restore_account(GtEngine *engine, double cash, double realized_pnl,
                                      double commission, double peak_equity);
/* Only halted, halted_today, day, and day_start_equity are read from before */
GT_API void gt_engine_restore_limits(GtEngine *engine, const GtSnapshot *before, const char *reason);
GT_API void gt_engine_restore_position(GtEngine *engine, const GtPosition *position);
GT_API void gt_engine_restore_order(GtEngine *engine, const GtOrder *order);

GT_API void gt_engine_halt(GtEngine *engine, const char *reason);
GT_API void gt_engine_resume(GtEngine *engine);
/* Copies the reason for the halt and returns 1, or returns 0 if trading is on */
GT_API int32_t gt_engine_halt_reason(const GtEngine *engine, char *out, int32_t capacity);

GT_API double gt_engine_equity(const GtEngine *engine);
GT_API double gt_engine_last_price(const GtEngine *engine, const char *symbol);
GT_API void gt_engine_snapshot(const GtEngine *engine, GtSnapshot *out);
GT_API void gt_engine_position(const GtEngine *engine, const char *symbol, GtPosition *out);
/* Return the full count, which can be more than the capacity. out may be null. */
GT_API int32_t gt_engine_positions(const GtEngine *engine, GtPosition *out, int32_t capacity);
GT_API int32_t gt_engine_open_orders(const GtEngine *engine, GtOrder *out, int32_t capacity);
GT_API int32_t gt_engine_is_closing(const GtEngine *engine, const char *symbol);

/* Times market orders. Returns nanoseconds. */
GT_API int64_t gt_benchmark(int32_t orders);

typedef struct GtLatencyStats {
  double min_ns;
  double p50_ns;
  double p95_ns;
  double p99_ns;
  double p999_ns;
  double max_ns;
  double mean_ns;
  uint64_t samples;
} GtLatencyStats;

/* Times a direct call and the ring buffer between two threads */
GT_API void gt_benchmark_ipc(int32_t messages, GtLatencyStats *in_process,
                             GtLatencyStats *lock_free_spsc);

/* One backtest of a batch, and what is different in it */
typedef struct GtBatchScenario {
  const GtParam *params;
  int32_t param_count;
  int64_t shuffle_seed; /* >= 0 enables Masters OHLC bar permutation */
  int64_t noise_seed;   /* >= 0 enables Gaussian OHLC perturbation */
  double noise_size;
  int64_t start_ms;
  int64_t end_ms;
  double cost_factor;
  int64_t latency_ms;
} GtBatchScenario;

typedef struct GtBatchOutcome {
  int32_t return_count;
  int32_t trades;
  int32_t pnl_count;
  int32_t refused;
} GtBatchOutcome;

/* Runs all backtests of a batch on several threads */
GT_API int32_t gt_batch_backtest(const GtPluginInfo *plugin, const GtEngineConfig *config,
                                 const GtRiskConfig *risk, const GtBar *bars, int32_t bar_count,
                                 const GtDataEvent *events, int32_t event_count,
                                 const GtBatchScenario *scenarios, int32_t scenario_count,
                                 int32_t workers, GtBatchOutcome *outcomes, double *returns_buffer,
                                 int32_t max_returns_per_run, double *pnl_buffer,
                                 int32_t max_pnls_per_run);

/* FIX 4.4 frame encoding, decoding, and validation. */
GT_API int32_t gt_fix_encode_new_order(const char *sender_id, const char *target_id, int64_t seq_num,
                                       const GtOrder *order, int64_t now_ms, char *out,
                                       int32_t capacity);
GT_API int32_t gt_fix_encode_cancel(const char *sender_id, const char *target_id, int64_t seq_num,
                                    const GtOrder *order, const char *cancel_id, int64_t now_ms,
                                    char *out, int32_t capacity);
GT_API int32_t gt_fix_encode_replace(const char *sender_id, const char *target_id, int64_t seq_num,
                                     const GtOrder *order, const char *replace_id, int64_t now_ms,
                                     char *out, int32_t capacity);
GT_API int32_t gt_fix_encode_status_request(const char *sender_id, const char *target_id,
                                            int64_t seq_num, const char *client_order_id,
                                            const char *symbol, int32_t side, int64_t now_ms,
                                            char *out, int32_t capacity);
GT_API int32_t gt_fix_decode_exec_report(const char *raw, int32_t raw_len, GtReport *out,
                                         char *venue_order_id, int32_t venue_id_capacity,
                                         char *error, int32_t error_capacity);
GT_API int32_t gt_fix_verify_frame(const char *raw, int32_t raw_len, char *msg_type,
                                   int32_t msg_type_capacity, char *error, int32_t error_capacity);

/* Stateful FIX 4.4 session handle. */
typedef struct GtFixSession GtFixSession;

typedef struct GtFixAction {
  char msg_type[16];
  int32_t sequence_gap;
  int32_t poss_dup;
  int32_t rejected;
  int32_t comp_id_mismatch;
  int32_t session_logon;
  int32_t session_logout;
  int32_t is_status_reply;
  int32_t is_pending_replace;
  int32_t is_trade_cancel;
  int32_t is_unknown_order;
  int32_t has_report;
  int32_t reply_count;
  int64_t expected_seq;
  int64_t received_seq;
  int64_t ref_seq_num;
  char ref_id[GT_ORDER_ID_SIZE];
  char orig_cl_ord_id[GT_ORDER_ID_SIZE];
  char venue_order_id[GT_ORDER_ID_SIZE];
  char exec_id[GT_ORDER_ID_SIZE];
  char exec_type[16];
  char reject_text[160];
} GtFixAction;

GT_API GtFixSession *gt_fix_session_create(const char *sender_id, const char *target_id,
                                           int32_t heart_bt_int, const char *username,
                                           const char *password, const char *account,
                                           int32_t short_sell_side);
GT_API void gt_fix_session_destroy(GtFixSession *session);
GT_API void gt_fix_session_set_custom_tag(GtFixSession *session, int32_t tag, const char *value);
GT_API void gt_fix_session_restore_sequences(GtFixSession *session, int64_t next_out_seq,
                                             int64_t expected_in_seq);
GT_API void gt_fix_session_get_sequences(const GtFixSession *session, int64_t *next_out_seq,
                                         int64_t *expected_in_seq);
GT_API void gt_fix_session_clear_resend(GtFixSession *session);
GT_API int32_t gt_fix_session_make_logon(GtFixSession *session, int64_t now_ms, int32_t reset_seq,
                                         int64_t *out_seq, char *out, int32_t capacity);
GT_API int32_t gt_fix_session_make_logout(GtFixSession *session, int64_t now_ms, const char *text,
                                          int64_t *out_seq, char *out, int32_t capacity);
GT_API int32_t gt_fix_session_make_heartbeat(GtFixSession *session, int64_t now_ms,
                                             const char *test_req_id, int64_t *out_seq, char *out,
                                             int32_t capacity);
GT_API int32_t gt_fix_session_make_test_request(GtFixSession *session, int64_t now_ms,
                                                const char *test_req_id, int64_t *out_seq,
                                                char *out, int32_t capacity);
GT_API int32_t gt_fix_session_make_reject(GtFixSession *session, int64_t now_ms,
                                          int64_t ref_seq_num, const char *text, int64_t *out_seq,
                                          char *out, int32_t capacity);
GT_API int32_t gt_fix_session_make_new_order(GtFixSession *session, const GtOrder *order,
                                             int64_t now_ms, int64_t *out_seq, char *out,
                                             int32_t capacity);
GT_API int32_t gt_fix_session_make_cancel(GtFixSession *session, const GtOrder *order,
                                          const char *cancel_id, int64_t now_ms, int64_t *out_seq,
                                          char *out, int32_t capacity);
GT_API int32_t gt_fix_session_make_replace(GtFixSession *session, const GtOrder *order,
                                           const char *replace_id, int64_t now_ms, int64_t *out_seq,
                                           char *out, int32_t capacity);
GT_API int32_t gt_fix_session_make_status_request(GtFixSession *session,
                                                  const char *client_order_id, const char *symbol,
                                                  int32_t side, int64_t now_ms, int64_t *out_seq,
                                                  char *out, int32_t capacity);
GT_API int32_t gt_fix_session_on_message(GtFixSession *session, const char *raw, int32_t raw_len,
                                         int64_t now_ms, GtFixAction *out_action,
                                         GtReport *out_report, char *error, int32_t error_capacity);
GT_API int32_t gt_fix_session_reply(const GtFixSession *session, int32_t index, char *out,
                                    int32_t capacity);

#ifdef __cplusplus
}
#endif
