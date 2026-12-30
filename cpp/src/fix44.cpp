#include "gammatrade/fix/fix44.hpp"

#include <algorithm>
#include <cctype>
#include <cmath>
#include <cstdio>
#include <ctime>
#include <iomanip>
#include <sstream>

namespace gammatrade::fix {

namespace {
std::string trim_zeros(std::string s) {
  if (s.find('.') != std::string::npos) {
    while (!s.empty() && s.back() == '0') {
      s.pop_back();
    }
    if (!s.empty() && s.back() == '.') {
      s.pop_back();
    }
  }
  return s.empty() ? "0" : s;
}

bool contains_ci(std::string_view haystack, std::string_view needle) {
  if (needle.empty() || haystack.size() < needle.size()) {
    return false;
  }
  for (size_t i = 0; i + needle.size() <= haystack.size(); ++i) {
    bool match = true;
    for (size_t j = 0; j < needle.size(); ++j) {
      if (std::tolower(static_cast<unsigned char>(haystack[i + j])) !=
          std::tolower(static_cast<unsigned char>(needle[j]))) {
        match = false;
        break;
      }
    }
    if (match) {
      return true;
    }
  }
  return false;
}

// OrdStatus (tag 39) is authoritative per FIX 4.4; ExecType (tag 150) is only a fallback.
core::OrderStatus map_ord_status(std::string_view ord_status, std::string_view exec_type) {
  auto map_code = [](std::string_view code) -> std::optional<core::OrderStatus> {
    if (code == "2") return core::OrderStatus::FILLED;
    if (code == "4") return core::OrderStatus::CANCELLED;
    if (code == "3" || code == "C") return core::OrderStatus::EXPIRED;  // 3=Done for Day, C=Expired
    if (code == "8") return core::OrderStatus::REJECTED;
    if (code == "1") return core::OrderStatus::PARTIAL_FILL;
    if (code == "0" || code == "5" || code == "6" || code == "E") {
      return core::OrderStatus::SUBMITTED;
    }
    if (code == "A") return core::OrderStatus::PENDING;
    return std::nullopt;
  };
  if (!ord_status.empty()) {
    if (auto st = map_code(ord_status)) {
      return *st;
    }
  }
  if (!exec_type.empty()) {
    if (auto st = map_code(exec_type)) {
      return *st;
    }
  }
  return core::OrderStatus::PENDING;
}

const char *map_ord_type(core::OrderType type) {
  switch (type) {
    case core::OrderType::MARKET: return "1";
    case core::OrderType::LIMIT: return "2";
    case core::OrderType::STOP: return "3";
    case core::OrderType::STOP_LIMIT: return "4";
  }
  return "1";
}

const char *map_tif(core::TimeInForce tif) {
  switch (tif) {
    case core::TimeInForce::DAY: return "0";
    case core::TimeInForce::GTC: return "1";
    case core::TimeInForce::IOC: return "3";
    case core::TimeInForce::FOK: return "4";
  }
  return "1";
}

bool is_header_tag(int tag) {
  switch (tag) {
    case 35:
    case 49:
    case 56:
    case 34:
    case 43:
    case 97:
    case 52:
    case 122:
      return true;
    default:
      return false;
  }
}
}  // namespace

void FixMessage::set(int tag, std::string value) {
  for (auto &[k, v] : fields_) {
    if (k == tag) {
      v = std::move(value);
      return;
    }
  }
  fields_.emplace_back(tag, std::move(value));
}

void FixMessage::set_int(int tag, int64_t value) { set(tag, std::to_string(value)); }

void FixMessage::set_double(int tag, double value, int precision) {
  if (!std::isfinite(value) || value == 0.0) {
    set(tag, "0");
    return;
  }
  int decimals = precision;
  if (decimals < 0) {
    const int mag = static_cast<int>(std::floor(std::log10(std::abs(value))));
    decimals = std::clamp(11 - mag, 0, 15);
  }
  std::ostringstream oss;
  oss << std::fixed << std::setprecision(decimals) << value;
  set(tag, trim_zeros(oss.str()));
}

std::optional<std::string_view> FixMessage::get(int tag) const {
  for (const auto &[k, v] : fields_) {
    if (k == tag) {
      return std::string_view(v);
    }
  }
  return std::nullopt;
}

std::optional<int64_t> FixMessage::get_int(int tag) const {
  const auto val = get(tag);
  if (!val || val->empty()) return std::nullopt;
  try {
    size_t consumed = 0;
    const int64_t parsed = std::stoll(std::string(*val), &consumed);
    if (consumed != val->size()) return std::nullopt;
    return parsed;
  } catch (...) {
    return std::nullopt;
  }
}

std::optional<double> FixMessage::get_double(int tag) const {
  const auto val = get(tag);
  if (!val || val->empty()) return std::nullopt;
  try {
    size_t consumed = 0;
    const double parsed = std::stod(std::string(*val), &consumed);
    if (consumed != val->size() || !std::isfinite(parsed)) return std::nullopt;
    return parsed;
  } catch (...) {
    return std::nullopt;
  }
}

std::string FixMessage::msg_type() const {
  const auto mt = get(35);
  return mt ? std::string(*mt) : "";
}

int FixMessage::compute_checksum(std::string_view payload) {
  unsigned int sum = 0;
  for (unsigned char c : payload) {
    sum += c;
  }
  return static_cast<int>(sum % 256u);
}

std::string FixMessage::encode() const {
  std::string body;
  // Emit FIX 4.4 standard header fields in required order before body fields.
  static constexpr int kHeaderOrder[] = {35, 49, 56, 34, 43, 97, 52, 122};
  for (int htag : kHeaderOrder) {
    if (const auto val = get(htag)) {
      body += std::to_string(htag);
      body.push_back('=');
      body.append(val->data(), val->size());
      body.push_back(SOH);
    }
  }
  for (const auto &[tag, val] : fields_) {
    if (tag == 8 || tag == 9 || tag == 10 || is_header_tag(tag)) {
      continue;
    }
    body += std::to_string(tag);
    body.push_back('=');
    body += val;
    body.push_back(SOH);
  }
  std::string framed = "8=FIX.4.4";
  framed.push_back(SOH);
  framed += "9=" + std::to_string(body.size());
  framed.push_back(SOH);
  framed += body;

  const int chk = compute_checksum(framed);
  char buf[32];
  std::snprintf(buf, sizeof(buf), "10=%03d%c", chk, SOH);
  framed += buf;
  return framed;
}

bool FixMessage::parse(std::string_view raw, FixMessage &out, std::string &error) {
  out = FixMessage{};
  if (raw.size() < 12) {
    error = "FIX frame too short";
    return false;
  }
  const size_t chk_pos = raw.rfind("\x01" "10=");
  if (chk_pos == std::string_view::npos) {
    error = "missing FIX trailer tag 10 (CheckSum)";
    return false;
  }
  const std::string_view checked_region = raw.substr(0, chk_pos + 1);
  const int expected_chk = compute_checksum(checked_region);

  size_t pos = 0;
  int64_t declared_len = -1;
  size_t body_start = 0;
  int parsed_chk = -1;
  int64_t pending_raw_len = -1;

  while (pos < raw.size()) {
    const size_t eq = raw.find('=', pos);
    if (eq == std::string_view::npos || eq == pos) {
      error = "malformed FIX tag=value field";
      return false;
    }
    const std::string_view tag_str = raw.substr(pos, eq - pos);
    int tag = 0;
    try {
      size_t consumed = 0;
      tag = std::stoi(std::string(tag_str), &consumed);
      if (consumed != tag_str.size() || tag <= 0) {
        error = "non-numeric FIX tag";
        return false;
      }
    } catch (...) {
      error = "non-numeric FIX tag";
      return false;
    }

    size_t val_start = eq + 1;
    size_t end = std::string_view::npos;
    if (tag == 96 && pending_raw_len >= 0) {
      const size_t raw_bytes = static_cast<size_t>(pending_raw_len);
      if (val_start + raw_bytes >= raw.size() || raw[val_start + raw_bytes] != SOH) {
        error = "invalid RawData (tag 96) length or missing SOH terminator";
        return false;
      }
      end = val_start + raw_bytes;
      pending_raw_len = -1;
    } else {
      end = raw.find(SOH, val_start);
      if (end == std::string_view::npos) {
        error = "unterminated FIX field (missing SOH)";
        return false;
      }
    }

    const std::string_view val = raw.substr(val_start, end - val_start);
    if (tag == 8 && val != "FIX.4.4") {
      error = "unsupported FIX BeginString (expected FIX.4.4)";
      return false;
    }
    if (tag == 9) {
      try {
        size_t consumed = 0;
        declared_len = std::stoll(std::string(val), &consumed);
        if (consumed != val.size() || declared_len < 0) {
          error = "invalid BodyLength (tag 9)";
          return false;
        }
      } catch (...) {
        error = "invalid BodyLength (tag 9)";
        return false;
      }
      body_start = end + 1;
    } else if (tag == 95) {
      try {
        size_t consumed = 0;
        pending_raw_len = std::stoll(std::string(val), &consumed);
        if (consumed != val.size() || pending_raw_len < 0) {
          error = "invalid RawDataLength (tag 95)";
          return false;
        }
      } catch (...) {
        error = "invalid RawDataLength (tag 95)";
        return false;
      }
    } else if (tag == 10) {
      try {
        size_t consumed = 0;
        parsed_chk = std::stoi(std::string(val), &consumed);
        if (consumed != val.size()) {
          error = "invalid CheckSum (tag 10)";
          return false;
        }
      } catch (...) {
        error = "invalid CheckSum (tag 10)";
        return false;
      }
    }
    out.fields_.emplace_back(tag, std::string(val));
    pos = end + 1;
  }

  if (declared_len < 0) {
    error = "missing BodyLength (tag 9)";
    return false;
  }
  const size_t actual_body_len = (chk_pos + 1) - body_start;
  if (static_cast<size_t>(declared_len) != actual_body_len) {
    error = "FIX BodyLength mismatch";
    return false;
  }
  if (parsed_chk != expected_chk) {
    error = "FIX CheckSum mismatch";
    return false;
  }
  if (!out.get(35)) {
    error = "missing MsgType (tag 35)";
    return false;
  }
  return true;
}

bool FixSession::is_admin_type(std::string_view mt) {
  return mt == "0" || mt == "1" || mt == "2" || mt == "3" || mt == "4" || mt == "5" || mt == "A";
}

std::string FixSession::format_utc_timestamp(int64_t timestamp_ms) {
  const std::time_t secs = static_cast<std::time_t>(timestamp_ms / 1000);
  const int ms = static_cast<int>(std::abs(timestamp_ms % 1000));
  std::tm utc{};
#if defined(_WIN32)
  gmtime_s(&utc, &secs);
#else
  gmtime_r(&secs, &utc);
#endif
  char buf[96];
  std::snprintf(buf, sizeof(buf), "%04d%02d%02d-%02d:%02d:%02d.%03d", utc.tm_year + 1900,
                utc.tm_mon + 1, utc.tm_mday, utc.tm_hour, utc.tm_min, utc.tm_sec, ms);
  return std::string(buf);
}

void FixSession::set_custom_tag(int tag, std::string value) {
  for (auto &[k, v] : config_.custom_tags) {
    if (k == tag) {
      v = std::move(value);
      return;
    }
  }
  config_.custom_tags.emplace_back(tag, std::move(value));
}

void FixSession::apply_order_tags(FixMessage &msg) const {
  if (!config_.account.empty()) {
    msg.set(1, config_.account);
  }
  for (const auto &[tag, val] : config_.custom_tags) {
    if (tag > 0 && tag != 8 && tag != 9 && tag != 10 && !is_header_tag(tag)) {
      msg.set(tag, val);
    }
  }
}

const char *FixSession::map_side(const core::Order &order) const {
  if (order.side == core::Side::BUY) {
    return "1";
  }
  if (config_.short_sell_side && !order.reduce_only && !order.is_exit) {
    return "5";  // Sell Short
  }
  return "2";
}

FixMessage FixSession::make_base(const std::string &msg_type, int64_t now_ms, bool store) {
  FixMessage m;
  const int64_t seq = next_out_seq_++;
  m.set(35, msg_type);
  m.set(49, config_.sender_comp_id);
  m.set(56, config_.target_comp_id);
  m.set_int(34, seq);
  m.set(52, format_utc_timestamp(now_ms));
  if (store) {
    sent_app_messages_[seq] = m;
  }
  return m;
}

FixMessage FixSession::make_logon(int64_t now_ms, bool reset_seq) {
  if (reset_seq) {
    next_out_seq_ = 1;
    expected_in_seq_ = 1;
    resend_requested_for_ = 0;
    sent_app_messages_.clear();
    sent_app_meta_.clear();
  }
  FixMessage m = make_base("A", now_ms, false);
  m.set(98, "0");  // EncryptMethod = None
  m.set_int(108, config_.heart_bt_int);
  if (reset_seq) {
    m.set(141, "Y");
  }
  if (!config_.username.empty()) {
    m.set(553, config_.username);
  }
  if (!config_.password.empty()) {
    m.set(554, config_.password);
  }
  return m;
}

FixMessage FixSession::make_logout(int64_t now_ms, const std::string &text) {
  logged_on_ = false;
  FixMessage m = make_base("5", now_ms, false);
  if (!text.empty()) {
    m.set(58, text);
  }
  return m;
}

FixMessage FixSession::make_heartbeat(int64_t now_ms, const std::string &test_req_id) {
  FixMessage m = make_base("0", now_ms, false);
  if (!test_req_id.empty()) {
    m.set(112, test_req_id);
  }
  return m;
}

FixMessage FixSession::make_test_request(int64_t now_ms, const std::string &test_req_id) {
  FixMessage m = make_base("1", now_ms, false);
  m.set(112, test_req_id);
  return m;
}

FixMessage FixSession::make_resend_request(int64_t now_ms, int64_t begin_seq, int64_t end_seq) {
  FixMessage m = make_base("2", now_ms, false);
  m.set_int(7, begin_seq);
  m.set_int(16, end_seq);
  return m;
}

FixMessage FixSession::make_reject(int64_t now_ms, int64_t ref_seq_num, const std::string &text) {
  FixMessage m = make_base("3", now_ms, false);
  if (ref_seq_num > 0) {
    m.set_int(45, ref_seq_num);
  }
  if (!text.empty()) {
    m.set(58, text);
  }
  return m;
}

FixMessage FixSession::make_sequence_reset(int64_t now_ms, int64_t seq_num, int64_t new_seq_no,
                                           bool gap_fill) {
  FixMessage m;
  m.set(35, "4");
  m.set(49, config_.sender_comp_id);
  m.set(56, config_.target_comp_id);
  m.set_int(34, seq_num);
  if (gap_fill) {
    m.set(43, "Y");
  }
  m.set(52, format_utc_timestamp(now_ms));
  m.set_int(36, new_seq_no);
  m.set(123, gap_fill ? "Y" : "N");
  return m;
}

FixMessage FixSession::make_new_order(const core::Order &order, int64_t now_ms) {
  FixMessage m = make_base("D", now_ms, false);
  m.set(11, order.client_order_id);
  m.set(55, order.symbol);
  m.set(54, map_side(order));
  m.set(60, format_utc_timestamp(order.created_ms > 0 ? order.created_ms : now_ms));
  m.set_double(38, order.quantity);
  m.set(40, map_ord_type(order.type));
  if (order.type == core::OrderType::LIMIT || order.type == core::OrderType::STOP_LIMIT) {
    m.set_double(44, order.limit_price);
  }
  if (order.type == core::OrderType::STOP || order.type == core::OrderType::STOP_LIMIT) {
    m.set_double(99, order.stop_price);
  }
  if (order.post_only) {
    m.set(18, "6");  // ExecInst = Participate Do Not Initiate (post-only)
  }
  m.set(59, map_tif(order.time_in_force));
  apply_order_tags(m);
  if (const auto seq = m.get_int(34)) {
    sent_app_messages_[*seq] = m;
    sent_app_meta_[*seq] = {now_ms, order.reduce_only || order.is_exit};
  }
  return m;
}

FixMessage FixSession::make_cancel(const core::Order &order, const std::string &cancel_cl_ord_id,
                                   int64_t now_ms) {
  FixMessage m = make_base("F", now_ms, false);
  m.set(41, order.client_order_id);
  m.set(11, cancel_cl_ord_id);
  m.set(55, order.symbol);
  m.set(54, map_side(order));
  m.set(60, format_utc_timestamp(now_ms));
  m.set_double(38, order.quantity);
  apply_order_tags(m);
  if (const auto seq = m.get_int(34)) {
    sent_app_messages_[*seq] = m;
    sent_app_meta_[*seq] = {now_ms, order.reduce_only || order.is_exit};
  }
  return m;
}

FixMessage FixSession::make_replace(const core::Order &order, const std::string &replace_cl_ord_id,
                                    int64_t now_ms) {
  FixMessage m = make_base("G", now_ms, false);
  m.set(41, order.client_order_id);
  m.set(11, replace_cl_ord_id);
  m.set(55, order.symbol);
  m.set(54, map_side(order));
  m.set(60, format_utc_timestamp(now_ms));
  m.set_double(38, order.quantity);
  m.set(40, map_ord_type(order.type));
  if (order.type == core::OrderType::LIMIT || order.type == core::OrderType::STOP_LIMIT) {
    m.set_double(44, order.limit_price);
  }
  if (order.type == core::OrderType::STOP || order.type == core::OrderType::STOP_LIMIT) {
    m.set_double(99, order.stop_price);
  }
  if (order.post_only) {
    m.set(18, "6");
  }
  m.set(59, map_tif(order.time_in_force));
  apply_order_tags(m);
  if (const auto seq = m.get_int(34)) {
    sent_app_messages_[*seq] = m;
    sent_app_meta_[*seq] = {now_ms, order.reduce_only || order.is_exit};
  }
  return m;
}

FixMessage FixSession::make_status_request(const std::string &client_order_id,
                                           const std::string &symbol, core::Side side,
                                           int64_t now_ms) {
  FixMessage m = make_base("H", now_ms, false);
  m.set(11, client_order_id);
  m.set(55, symbol);
  m.set(54, side == core::Side::BUY ? "1" : "2");
  apply_order_tags(m);
  return m;
}

InboundAction FixSession::on_message(const FixMessage &msg, int64_t now_ms) {
  InboundAction action;
  const std::string mt = msg.msg_type();
  action.msg_type = mt;

  const auto sender = msg.get(49);
  const auto target = msg.get(56);
  if (!config_.target_comp_id.empty() && (!sender || *sender != config_.target_comp_id)) {
    action.comp_id_mismatch = true;
    action.rejected = true;
    action.reject_text = "Unexpected SenderCompID (tag 49)";
    return action;
  }
  if (!config_.sender_comp_id.empty() && (!target || *target != config_.sender_comp_id)) {
    action.comp_id_mismatch = true;
    action.rejected = true;
    action.reject_text = "Unexpected TargetCompID (tag 56)";
    return action;
  }

  const auto parsed_seq = msg.get_int(34);
  if (!parsed_seq || *parsed_seq <= 0) {
    action.rejected = true;
    action.reject_text = "Missing or non-numeric MsgSeqNum (tag 34)";
    FixMessage rej = make_reject(now_ms, 0, action.reject_text);
    action.replies.push_back(rej);
    action.reply = std::move(rej);
    return action;
  }
  const int64_t seq = *parsed_seq;
  action.received_seq = seq;
  action.expected_seq = expected_in_seq_;
  const bool poss_dup = msg.get(43).value_or("") == "Y";
  action.poss_dup = poss_dup;

  // SequenceReset-Reset (123=N or absent) resets expected_in_seq_ regardless of incoming MsgSeqNum,
  // including lowering it during broker-side daily resets.
  if (mt == "4" && msg.get(123).value_or("N") != "Y") {
    const auto new_seq = msg.get_int(36);
    if (!new_seq || *new_seq <= 0) {
      action.rejected = true;
      action.reject_text = "Invalid NewSeqNo (tag 36) in SequenceReset";
      FixMessage rej = make_reject(now_ms, seq, action.reject_text);
      action.replies.push_back(rej);
      action.reply = std::move(rej);
      return action;
    }
    expected_in_seq_ = *new_seq;
    resend_requested_for_ = 0;
    return action;
  }

  // Broker Logon with ResetSeqNumFlag (141=Y) resets session sequence state on both sides.
  if (mt == "A" && msg.get(141).value_or("") == "Y") {
    expected_in_seq_ = 1;
    if (next_out_seq_ > 2) {
      next_out_seq_ = 2;
    }
    resend_requested_for_ = 0;
    sent_app_messages_.clear();
    sent_app_meta_.clear();
  }

  if (seq > expected_in_seq_) {
    if (mt == "5") {
      logged_on_ = false;
      action.session_logout = true;
      action.reject_text = std::string(msg.get(58).value_or("FIX logout"));
      return action;
    }
    action.sequence_gap = true;
    action.expected_seq = expected_in_seq_;
    action.received_seq = seq;
    // Process Logon acceptance before requesting resend of missed messages.
    if (mt == "A") {
      logged_on_ = true;
      action.session_logon = true;
    }
    if (resend_requested_for_ != expected_in_seq_) {
      resend_requested_for_ = expected_in_seq_;
      // EndSeqNo=0 (infinity) per FIX 4.4 recovers both the missing messages and the triggering
      // message immediately instead of stalling until a subsequent heartbeat.
      FixMessage rr = make_resend_request(now_ms, expected_in_seq_, 0);
      action.replies.push_back(rr);
      action.reply = std::move(rr);
    }
    return action;
  }
  if (seq < expected_in_seq_) {
    if (!poss_dup && mt != "4") {
      if (mt == "5") {
        logged_on_ = false;
        action.session_logout = true;
        action.reject_text = std::string(msg.get(58).value_or("FIX logout"));
        return action;
      }
      if (mt == "A") {
        // Broker restarted with a lower sequence (e.g. overnight reset) without 141=Y.
        logged_on_ = false;
        action.rejected = true;
        action.reject_text =
            "Broker Logon MsgSeqNum too low (possible overnight sequence reset; restart with FIX_RESET_SEQ=1)";
        return action;
      }
      action.rejected = true;
      action.reject_text = "MsgSeqNum too low without PossDupFlag";
      FixMessage rej = make_reject(now_ms, seq, action.reject_text);
      action.replies.push_back(rej);
      action.reply = std::move(rej);
    }
    return action;
  }

  if (resend_requested_for_ == seq) {
    resend_requested_for_ = 0;
  }

  if (mt == "4") {
    // SequenceReset-GapFill (123=Y): seq == expected_in_seq_ verified above.
    const auto new_seq = msg.get_int(36);
    if (!new_seq || *new_seq <= expected_in_seq_) {
      action.rejected = true;
      action.reject_text = "GapFill NewSeqNo must exceed current MsgSeqNum";
      FixMessage rej = make_reject(now_ms, seq, action.reject_text);
      action.replies.push_back(rej);
      action.reply = std::move(rej);
      return action;
    }
    expected_in_seq_ = *new_seq;
    return action;
  }
  ++expected_in_seq_;

  if (mt == "A") {
    logged_on_ = true;
    action.session_logon = true;
  } else if (mt == "5") {
    logged_on_ = false;
    action.session_logout = true;
    if (const auto txt = msg.get(58)) {
      action.reject_text = std::string(*txt);
    }
  } else if (mt == "1") {
    const auto req_id = msg.get(112);
    FixMessage hb = make_heartbeat(now_ms, req_id ? std::string(*req_id) : "");
    action.replies.push_back(hb);
    action.reply = std::move(hb);
  } else if (mt == "2") {
    // ResendRequest: replay stored application messages with PossDupFlag (43=Y) and GapFill admin
    // gaps or stale opening orders (>15s old) so an outage never fills an old opening order late.
    static constexpr int64_t kMaxOpeningResendAgeMs = 15'000;
    const int64_t begin_seq = std::max<int64_t>(1, msg.get_int(7).value_or(1));
    int64_t end_seq = msg.get_int(16).value_or(0);
    if (end_seq <= 0 || end_seq >= next_out_seq_) {
      end_seq = next_out_seq_ - 1;
    }
    auto is_replayable = [&](int64_t s) -> bool {
      auto it = sent_app_messages_.find(s);
      if (it == sent_app_messages_.end()) return false;
      const auto sent_it = sent_app_meta_.find(s);
      const std::string sent_type = it->second.msg_type();
      if (sent_it != sent_app_meta_.end() && !sent_it->second.is_exit &&
          (sent_type == "D" || sent_type == "G") &&
          now_ms - sent_it->second.sent_ms > kMaxOpeningResendAgeMs) {
        return false;
      }
      return true;
    };
    int64_t cursor = begin_seq;
    while (cursor <= end_seq) {
      if (is_replayable(cursor)) {
        FixMessage dup = sent_app_messages_.at(cursor);
        if (const auto orig_ts = dup.get(52)) {
          dup.set(122, std::string(*orig_ts));
        }
        dup.set(43, "Y");
        dup.set(52, format_utc_timestamp(now_ms));
        action.replies.push_back(std::move(dup));
        ++cursor;
      } else {
        int64_t gap_end = cursor;
        while (gap_end <= end_seq && !is_replayable(gap_end)) {
          ++gap_end;
        }
        action.replies.push_back(make_sequence_reset(now_ms, cursor, gap_end, true));
        cursor = gap_end;
      }
    }
    if (!action.replies.empty()) {
      action.reply = action.replies.front();
    }
  } else if (mt == "3") {
    action.rejected = true;
    action.ref_seq_num = msg.get_int(45).value_or(0);
    if (const auto cl = msg.get(11)) action.ref_id = std::string(*cl);
    action.reject_text = std::string(msg.get(58).value_or("FIX session reject"));
  } else if (mt == "j") {
    action.rejected = true;
    action.ref_seq_num = msg.get_int(45).value_or(0);
    if (const auto ref = msg.get(379)) action.ref_id = std::string(*ref);
    else if (const auto cl = msg.get(11)) action.ref_id = std::string(*cl);
    action.reject_text = std::string(msg.get(58).value_or("FIX business message reject"));
  } else if (mt == "9") {
    action.rejected = true;
    if (const auto cl = msg.get(11)) action.ref_id = std::string(*cl);
    if (const auto orig = msg.get(41)) action.orig_cl_ord_id = std::string(*orig);
    action.reject_text = std::string(msg.get(58).value_or("order cancel/replace rejected"));
  } else if (mt == "8") {
    const auto exec_type = msg.get(150).value_or("");
    const auto ord_status = msg.get(39).value_or("");
    const auto ord_rej_reason = msg.get(103).value_or("");
    const auto text = msg.get(58).value_or("");
    const auto oid = msg.get(37).value_or("");
    action.exec_type = std::string(exec_type);
    action.venue_order_id = std::string(oid);
    if (const auto eid = msg.get(17)) action.exec_id = std::string(*eid);
    if (const auto orig = msg.get(41)) action.orig_cl_ord_id = std::string(*orig);
    action.is_status_reply = (exec_type == "I");
    action.is_pending_replace = (exec_type == "E" || ord_status == "E");
    action.is_trade_cancel = (exec_type == "H");
    action.is_unknown_order =
        action.is_status_reply && ord_status == "8" &&
        (ord_rej_reason == "5" || oid.empty() || oid == "NONE" || oid == "0" ||
         contains_ci(text, "unknown"));
    core::Report r;
    if (to_report(msg, r)) {
      action.report = std::move(r);
    }
  }
  return action;
}

bool FixSession::to_report(const FixMessage &msg, core::Report &out) {
  if (msg.msg_type() != "8") {
    return false;
  }
  out = core::Report{};
  if (const auto cl = msg.get(11)) out.client_order_id = std::string(*cl);
  if (const auto sym = msg.get(55)) out.symbol = std::string(*sym);
  const auto side_tag = msg.get(54);
  out.side = (side_tag && (*side_tag == "2" || *side_tag == "5" || *side_tag == "6"))
                 ? core::Side::SELL
                 : core::Side::BUY;
  const auto ord_status = msg.get(39).value_or("");
  const auto exec_type = msg.get(150).value_or("");
  out.status = map_ord_status(ord_status, exec_type);
  out.quantity = msg.get_double(38).value_or(0.0);
  out.filled_quantity = msg.get_double(14).value_or(0.0);
  out.average_price = msg.get_double(6).value_or(0.0);
  out.last_quantity = msg.get_double(32).value_or(0.0);
  out.last_price = msg.get_double(31).value_or(out.average_price);

  const double raw_comm = msg.get_double(12).value_or(0.0);
  const auto comm_type = msg.get(13).value_or("3");
  if (raw_comm != 0.0) {
    if (comm_type == "1") {
      // Per-unit commission
      const double basis_qty = out.last_quantity > 0.0 ? out.last_quantity : out.filled_quantity;
      out.commission = raw_comm * basis_qty;
    } else if (comm_type == "2") {
      // Percentage of notional
      const double basis_qty = out.last_quantity > 0.0 ? out.last_quantity : out.filled_quantity;
      const double basis_px = out.last_price > 0.0 ? out.last_price : out.average_price;
      out.commission = (raw_comm / 100.0) * basis_qty * basis_px;
    } else {
      // Absolute monetary amount (CommType=3 or omitted)
      out.commission = raw_comm;
    }
  }
  if (const auto txt = msg.get(58)) out.message = std::string(*txt);
  return true;
}

}  // namespace gammatrade::fix
