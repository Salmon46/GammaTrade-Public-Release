#pragma once

// FIX 4.4 frame codec and session state machine.

#include "gammatrade/types.hpp"

#include <cstdint>
#include <map>
#include <optional>
#include <string>
#include <string_view>
#include <utility>
#include <vector>

namespace gammatrade::fix {

inline constexpr char SOH = '\x01';

class FixMessage {
public:
  FixMessage() = default;

  void set(int tag, std::string value);
  void set_int(int tag, int64_t value);
  void set_double(int tag, double value, int precision = -1);

  std::optional<std::string_view> get(int tag) const;
  std::optional<int64_t> get_int(int tag) const;
  std::optional<double> get_double(int tag) const;
  std::string msg_type() const;

  const std::vector<std::pair<int, std::string>> &fields() const { return fields_; }

  // Serialize with canonical FIX 4.4 header ordering, 8=FIX.4.4, 9=BodyLength, and 10=CheckSum.
  std::string encode() const;

  // Parse raw SOH-delimited FIX 4.4 frame, validating BeginString, BodyLength, CheckSum,
  // and reading RawDataLength (95) / RawData (96) binary payloads verbatim.
  static bool parse(std::string_view raw, FixMessage &out, std::string &error);
  static int compute_checksum(std::string_view payload);

private:
  std::vector<std::pair<int, std::string>> fields_;
};

struct FixSessionConfig {
  std::string sender_comp_id = "GAMMATRADE";
  std::string target_comp_id = "VENUE";
  int heart_bt_int = 30;
  std::string username{};
  std::string password{};
  std::string account{};
  bool short_sell_side = false;
  std::vector<std::pair<int, std::string>> custom_tags{};
};

struct InboundAction {
  std::string msg_type;
  bool sequence_gap = false;
  bool poss_dup = false;
  bool rejected = false;
  bool comp_id_mismatch = false;
  bool session_logon = false;
  bool session_logout = false;
  bool is_status_reply = false;
  bool is_pending_replace = false;
  bool is_trade_cancel = false;
  bool is_unknown_order = false;
  int64_t expected_seq = 0;
  int64_t received_seq = 0;
  int64_t ref_seq_num = 0;
  std::string ref_id;
  std::string reject_text;
  std::string venue_order_id;
  std::string exec_id;
  std::string orig_cl_ord_id;
  std::string exec_type;
  std::optional<FixMessage> reply;    // primary reply (for single-reply callers)
  std::vector<FixMessage> replies;    // all replies (e.g. ResendRequest replay + GapFill)
  std::optional<core::Report> report; // populated for ExecutionReport (35=8)
};

class FixSession {
public:
  explicit FixSession(FixSessionConfig config = {}) : config_(std::move(config)) {}

  const FixSessionConfig &config() const { return config_; }
  int64_t next_out_seq() const { return next_out_seq_; }
  int64_t expected_in_seq() const { return expected_in_seq_; }
  bool logged_on() const { return logged_on_; }

  void set_custom_tag(int tag, std::string value);

  void restore_sequences(int64_t next_out_seq, int64_t expected_in_seq) {
    next_out_seq_ = next_out_seq > 0 ? next_out_seq : 1;
    expected_in_seq_ = expected_in_seq > 0 ? expected_in_seq : 1;
    resend_requested_for_ = 0;
  }

  void clear_resend_state() { resend_requested_for_ = 0; }

  FixMessage make_logon(int64_t now_ms, bool reset_seq = false);
  FixMessage make_logout(int64_t now_ms, const std::string &text = "");
  FixMessage make_heartbeat(int64_t now_ms, const std::string &test_req_id = "");
  FixMessage make_test_request(int64_t now_ms, const std::string &test_req_id);
  FixMessage make_resend_request(int64_t now_ms, int64_t begin_seq, int64_t end_seq = 0);
  FixMessage make_reject(int64_t now_ms, int64_t ref_seq_num, const std::string &text = "");
  FixMessage make_sequence_reset(int64_t now_ms, int64_t seq_num, int64_t new_seq_no,
                                 bool gap_fill = true);
  FixMessage make_new_order(const core::Order &order, int64_t now_ms);
  FixMessage make_cancel(const core::Order &order, const std::string &cancel_cl_ord_id,
                         int64_t now_ms);
  FixMessage make_replace(const core::Order &order, const std::string &replace_cl_ord_id,
                          int64_t now_ms);
  FixMessage make_status_request(const std::string &client_order_id, const std::string &symbol,
                                 core::Side side, int64_t now_ms);

  InboundAction on_message(const FixMessage &msg, int64_t now_ms);

  // Decode an ExecutionReport (35=8) into a GammaTrade Report.
  static bool to_report(const FixMessage &msg, core::Report &out);
  static std::string format_utc_timestamp(int64_t timestamp_ms);
  static bool is_admin_type(std::string_view msg_type);

private:
  FixMessage make_base(const std::string &msg_type, int64_t now_ms, bool store = false);
  void apply_order_tags(FixMessage &msg) const;
  const char *map_side(const core::Order &order) const;

  FixSessionConfig config_;
  int64_t next_out_seq_ = 1;
  int64_t expected_in_seq_ = 1;
  int64_t resend_requested_for_ = 0;
  bool logged_on_ = false;
  struct SentMeta {
    int64_t sent_ms = 0;
    bool is_exit = false;
  };
  std::map<int64_t, FixMessage> sent_app_messages_;
  std::map<int64_t, SentMeta> sent_app_meta_;
};

}  // namespace gammatrade::fix
