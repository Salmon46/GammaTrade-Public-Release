"""Loads the C++ library. The structs mirror cpp/include/gammatrade/c_api.h."""

from __future__ import annotations

import ctypes
import os
import sys
import sysconfig
from ctypes import (
    CFUNCTYPE,
    POINTER,
    c_char,
    c_char_p,
    c_double,
    c_int32,
    c_int64,
    c_uint8,
    c_uint64,
    c_void_p,
)
from pathlib import Path

ABI_VERSION = 11
GT_STRATEGY, GT_RISK_RULE, GT_EXECUTION_MODEL = 1, 2, 3
SYMBOL_SIZE = 32
ORDER_ID_SIZE = 64
BOOK_DEPTH = 20


class EngineConfig(ctypes.Structure):
    _fields_ = [
        ("initial_cash", c_double),
        ("slippage_bps", c_double),
        ("commission_bps", c_double),
        ("max_volume_share", c_double),
        ("borrow_rate", c_double),
        ("cost_factor", c_double),
        ("latency_ms", c_int64),
        ("live", c_int32),
        ("fill_on_next_tick", c_int32),
    ]


class RiskConfig(ctypes.Structure):
    _fields_ = [
        ("max_order_size", c_double),
        ("max_order_value", c_double),
        ("max_position_value", c_double),
        ("max_drawdown", c_double),
        ("max_daily_loss", c_double),
        ("max_leverage", c_double),
        ("max_positions", c_int32),
        ("max_orders_per_second", c_int32),
        ("allow_short", c_int32),
        ("max_price_deviation_pct", c_double),
        ("max_staleness_ms", c_int64),
    ]


class InstrumentSpec(ctypes.Structure):
    _fields_ = [
        ("symbol", c_char * SYMBOL_SIZE),
        ("tick_size", c_double),
        ("lot_size", c_double),
        ("min_notional", c_double),
        ("maker_fee_bps", c_double),
        ("taker_fee_bps", c_double),
    ]


class Bar(ctypes.Structure):
    _fields_ = [
        ("symbol", c_char * SYMBOL_SIZE),
        ("open", c_double),
        ("high", c_double),
        ("low", c_double),
        ("close", c_double),
        ("volume", c_double),
        ("timestamp_ms", c_int64),
    ]


class DataField(ctypes.Structure):
    _fields_ = [
        ("key", c_char_p),
        ("value", c_double),
        ("text", c_char_p),
    ]


class DataEvent(ctypes.Structure):
    _fields_ = [
        ("source", c_char_p),
        ("timestamp_ms", c_int64),
        ("fields", POINTER(DataField)),
        ("field_count", c_int32),
    ]


class BookLevel(ctypes.Structure):
    _fields_ = [
        ("price", c_double),
        ("quantity", c_double),
    ]


class OrderBook(ctypes.Structure):
    _fields_ = [
        ("symbol", c_char * SYMBOL_SIZE),
        ("timestamp_ms", c_int64),
        ("sequence", c_uint64),
        ("bid_count", c_int32),
        ("ask_count", c_int32),
        ("bids", BookLevel * BOOK_DEPTH),
        ("asks", BookLevel * BOOK_DEPTH),
    ]


class LatencyStats(ctypes.Structure):
    _fields_ = [
        ("min_ns", c_double),
        ("p50_ns", c_double),
        ("p95_ns", c_double),
        ("p99_ns", c_double),
        ("p999_ns", c_double),
        ("max_ns", c_double),
        ("mean_ns", c_double),
        ("samples", c_uint64),
    ]


class Order(ctypes.Structure):
    _fields_ = [
        ("order_id", c_uint64),
        ("client_order_id", c_char * ORDER_ID_SIZE),
        ("symbol", c_char * SYMBOL_SIZE),
        ("side", c_int32),
        ("type", c_int32),
        ("time_in_force", c_int32),
        ("status", c_int32),
        ("reduce_only", c_int32),
        ("post_only", c_int32),
        ("triggered", c_int32),
        ("is_exit", c_int32),
        ("quantity", c_double),
        ("filled_quantity", c_double),
        ("limit_price", c_double),
        ("stop_price", c_double),
        ("average_price", c_double),
        ("commission", c_double),
        ("created_ms", c_int64),
        ("exit_stop_loss", c_double),
        ("exit_take_profit", c_double),
        ("exit_trailing_pct", c_double),
    ]


class Report(ctypes.Structure):
    _fields_ = [
        ("order_id", c_uint64),
        ("client_order_id", c_char * ORDER_ID_SIZE),
        ("symbol", c_char * SYMBOL_SIZE),
        ("side", c_int32),
        ("status", c_int32),
        ("reject_reason", c_int32),
        ("is_exit", c_int32),
        ("quantity", c_double),
        ("filled_quantity", c_double),
        ("average_price", c_double),
        ("last_quantity", c_double),
        ("last_price", c_double),
        ("commission", c_double),
        ("realized_pnl", c_double),
        ("timestamp_ms", c_int64),
        ("message", c_char * 160),
    ]


class Position(ctypes.Structure):
    _fields_ = [
        ("symbol", c_char * SYMBOL_SIZE),
        ("quantity", c_double),
        ("average_price", c_double),
        ("realized_pnl", c_double),
        ("last_price", c_double),
        ("stop_loss", c_double),
        ("take_profit", c_double),
        ("trailing_pct", c_double),
        ("best_price", c_double),
    ]


class Snapshot(ctypes.Structure):
    _fields_ = [
        ("initial_cash", c_double),
        ("cash", c_double),
        ("equity", c_double),
        ("peak_equity", c_double),
        ("realized_pnl", c_double),
        ("unrealized_pnl", c_double),
        ("commission", c_double),
        ("drawdown", c_double),
        ("max_drawdown", c_double),
        ("orders", c_uint64),
        ("fills", c_uint64),
        ("rejects", c_uint64),
        ("halted", c_int32),
        ("halted_today", c_int32),
        ("day", c_int64),
        ("day_start_equity", c_double),
        ("committed", c_double),
    ]


class Account(ctypes.Structure):
    _fields_ = [
        ("position", c_double),
        ("gross_exposure", c_double),
        ("equity", c_double),
        ("open_positions", c_int32),
    ]


DestroyFunction = CFUNCTYPE(None, c_void_p)
CheckFunction = CFUNCTYPE(c_int32, c_void_p, POINTER(Order), c_double, POINTER(Account), c_void_p, c_int32)
ApprovedFunction = CFUNCTYPE(None, c_void_p, POINTER(Order), c_double, POINTER(Account))


class RiskRule(ctypes.Structure):
    _fields_ = [
        ("self", c_void_p),
        ("check", CheckFunction),
        ("on_approved", ApprovedFunction),
        ("destroy", DestroyFunction),
    ]


class Trade(ctypes.Structure):
    _fields_ = [
        ("symbol", c_char_p),
        ("side", c_int32),
        ("is_maker", c_int32),
        ("quantity", c_double),
        ("price", c_double),
        ("timestamp_ms", c_int64),
        ("bar", POINTER(Bar)),
    ]


TradeFunction = CFUNCTYPE(c_double, c_void_p, POINTER(Trade))


class ExecutionModel(ctypes.Structure):
    _fields_ = [
        ("self", c_void_p),
        ("commission", TradeFunction),
        ("fill_price", TradeFunction),
        ("fill_quantity", TradeFunction),
        ("destroy", DestroyFunction),
    ]


class Host(ctypes.Structure):
    _fields_ = [
        ("context", c_void_p),
        ("submit", CFUNCTYPE(None, c_void_p, POINTER(Order), POINTER(Report))),
        ("cancel", CFUNCTYPE(c_int32, c_void_p, c_char_p)),
        (
            "amend",
            CFUNCTYPE(c_int32, c_void_p, c_char_p, c_double, c_double, c_double, POINTER(Report)),
        ),
        ("set_exits", CFUNCTYPE(c_int32, c_void_p, c_char_p, c_double, c_double, c_double)),
        ("position", CFUNCTYPE(None, c_void_p, c_char_p, POINTER(Position))),
        ("account", CFUNCTYPE(None, c_void_p, POINTER(Snapshot))),
        ("last_price", CFUNCTYPE(c_double, c_void_p, c_char_p)),
        ("is_closing", CFUNCTYPE(c_int32, c_void_p, c_char_p)),
        ("fail", CFUNCTYPE(None, c_void_p, c_char_p)),
    ]


class Strategy(ctypes.Structure):
    _fields_ = [
        ("self", c_void_p),
        ("on_start", CFUNCTYPE(None, c_void_p, POINTER(Host))),
        ("warm_up", CFUNCTYPE(None, c_void_p, POINTER(Bar))),
        ("on_bar", CFUNCTYPE(None, c_void_p, POINTER(Host), POINTER(Bar))),
        (
            "on_tick",
            CFUNCTYPE(None, c_void_p, POINTER(Host), c_char_p, c_double, c_double, c_double, c_int64),
        ),
        ("on_order", CFUNCTYPE(None, c_void_p, POINTER(Host), POINTER(Report))),
        ("on_data", CFUNCTYPE(None, c_void_p, POINTER(Host), POINTER(DataEvent))),
        ("on_book", CFUNCTYPE(None, c_void_p, POINTER(Host), POINTER(OrderBook))),
        ("destroy", DestroyFunction),
    ]


class Param(ctypes.Structure):
    _fields_ = [("name", c_char_p), ("value", c_double)]


class BatchScenario(ctypes.Structure):
    _fields_ = [
        ("params", POINTER(Param)),
        ("param_count", c_int32),
        ("shuffle_seed", c_int64),
        ("noise_seed", c_int64),
        ("noise_size", c_double),
        ("start_ms", c_int64),
        ("end_ms", c_int64),
        ("cost_factor", c_double),
        ("latency_ms", c_int64),
    ]


class BatchOutcome(ctypes.Structure):
    _fields_ = [
        ("return_count", c_int32),
        ("trades", c_int32),
        ("pnl_count", c_int32),
        ("refused", c_int32),
    ]


class PluginInfo(ctypes.Structure):
    _fields_ = [
        ("kind", c_int32),
        ("name", c_char_p),
        ("defaults", POINTER(Param)),
        ("default_count", c_int32),
        ("create", CFUNCTYPE(c_int32, POINTER(Param), c_int32, c_void_p, c_char_p, c_int32)),
    ]


class FixAction(ctypes.Structure):
    _fields_ = [
        ("msg_type", c_char * 16),
        ("sequence_gap", c_int32),
        ("poss_dup", c_int32),
        ("rejected", c_int32),
        ("comp_id_mismatch", c_int32),
        ("session_logon", c_int32),
        ("session_logout", c_int32),
        ("is_status_reply", c_int32),
        ("is_pending_replace", c_int32),
        ("is_trade_cancel", c_int32),
        ("is_unknown_order", c_int32),
        ("has_report", c_int32),
        ("reply_count", c_int32),
        ("expected_seq", c_int64),
        ("received_seq", c_int64),
        ("ref_seq_num", c_int64),
        ("ref_id", c_char * ORDER_ID_SIZE),
        ("orig_cl_ord_id", c_char * ORDER_ID_SIZE),
        ("venue_order_id", c_char * ORDER_ID_SIZE),
        ("exec_id", c_char * ORDER_ID_SIZE),
        ("exec_type", c_char * 16),
        ("reject_text", c_char * 160),
    ]


# name -> (return type, argument types)
_FUNCTIONS = {
    "gt_abi_version": (c_int32, []),
    "gt_engine_create": (c_void_p, [POINTER(EngineConfig), POINTER(RiskConfig)]),
    "gt_engine_destroy": (None, [c_void_p]),
    "gt_engine_add_risk_rule": (None, [c_void_p, POINTER(RiskRule)]),
    "gt_engine_set_execution_model": (None, [c_void_p, POINTER(ExecutionModel)]),
    "gt_engine_register_instrument": (None, [c_void_p, POINTER(InstrumentSpec)]),
    "gt_library_open": (c_void_p, [c_char_p, c_char_p, c_int32]),
    "gt_library_size": (c_int32, [c_void_p]),
    "gt_library_plugin": (POINTER(PluginInfo), [c_void_p, c_int32]),
    "gt_backtest": (
        c_int32,
        [
            c_void_p,
            POINTER(Strategy),
            POINTER(Bar),
            c_int32,
            c_int32,
            POINTER(DataEvent),
            c_int32,
            POINTER(c_double),
            POINTER(c_uint8),
            c_char_p,
            c_int32,
        ],
    ),
    "gt_engine_on_bars": (c_int32, [c_void_p, POINTER(Bar), c_int32]),
    "gt_engine_on_tick": (c_int32, [c_void_p, c_char_p, c_double, c_double, c_double, c_int64]),
    "gt_engine_on_book": (c_int32, [c_void_p, POINTER(OrderBook)]),
    "gt_engine_on_book_delta": (
        c_int32,
        [c_void_p, c_char_p, c_int32, c_double, c_double, c_uint64, c_int64, POINTER(c_int32)],
    ),
    "gt_engine_waiting": (c_int32, [c_void_p]),
    "gt_engine_take_reports": (c_int32, [c_void_p, POINTER(Report), c_int32]),
    "gt_engine_submit": (None, [c_void_p, POINTER(Order), POINTER(Report)]),
    "gt_engine_cancel": (c_int32, [c_void_p, c_char_p, POINTER(Report)]),
    "gt_engine_amend": (
        c_int32,
        [c_void_p, c_char_p, c_double, c_double, c_double, c_int64, POINTER(Report)],
    ),
    "gt_engine_check_amend": (
        c_int32,
        [c_void_p, c_char_p, c_double, c_double, c_double, c_int64, c_int32, POINTER(Report)],
    ),
    "gt_engine_set_exits": (c_int32, [c_void_p, c_char_p, c_double, c_double, c_double]),
    "gt_engine_venue_update": (
        c_int32,
        [
            c_void_p,
            c_char_p,
            c_int32,
            c_double,
            c_double,
            c_double,
            c_int64,
            c_char_p,
            POINTER(Report),
        ],
    ),
    "gt_engine_remove_from_position": (None, [c_void_p, c_char_p, c_double]),
    "gt_engine_restore_account": (None, [c_void_p, c_double, c_double, c_double, c_double]),
    "gt_engine_restore_limits": (None, [c_void_p, POINTER(Snapshot), c_char_p]),
    "gt_engine_restore_position": (None, [c_void_p, POINTER(Position)]),
    "gt_engine_restore_order": (None, [c_void_p, POINTER(Order)]),
    "gt_engine_halt": (None, [c_void_p, c_char_p]),
    "gt_engine_resume": (None, [c_void_p]),
    "gt_engine_halt_reason": (c_int32, [c_void_p, POINTER(c_char), c_int32]),
    "gt_engine_equity": (c_double, [c_void_p]),
    "gt_engine_last_price": (c_double, [c_void_p, c_char_p]),
    "gt_engine_snapshot": (None, [c_void_p, POINTER(Snapshot)]),
    "gt_engine_position": (None, [c_void_p, c_char_p, POINTER(Position)]),
    "gt_engine_positions": (c_int32, [c_void_p, POINTER(Position), c_int32]),
    "gt_engine_open_orders": (c_int32, [c_void_p, POINTER(Order), c_int32]),
    "gt_engine_is_closing": (c_int32, [c_void_p, c_char_p]),
    "gt_benchmark": (c_int64, [c_int32]),
    "gt_benchmark_ipc": (None, [c_int32, POINTER(LatencyStats), POINTER(LatencyStats)]),
    "gt_batch_backtest": (
        c_int32,
        [
            POINTER(PluginInfo),
            POINTER(EngineConfig),
            POINTER(RiskConfig),
            POINTER(Bar),
            c_int32,
            POINTER(DataEvent),
            c_int32,
            POINTER(BatchScenario),
            c_int32,
            c_int32,
            POINTER(BatchOutcome),
            POINTER(c_double),
            c_int32,
            POINTER(c_double),
            c_int32,
        ],
    ),
    "gt_fix_encode_new_order": (
        c_int32,
        [c_char_p, c_char_p, c_int64, POINTER(Order), c_int64, c_char_p, c_int32],
    ),
    "gt_fix_encode_cancel": (
        c_int32,
        [c_char_p, c_char_p, c_int64, POINTER(Order), c_char_p, c_int64, c_char_p, c_int32],
    ),
    "gt_fix_encode_replace": (
        c_int32,
        [c_char_p, c_char_p, c_int64, POINTER(Order), c_char_p, c_int64, c_char_p, c_int32],
    ),
    "gt_fix_encode_status_request": (
        c_int32,
        [c_char_p, c_char_p, c_int64, c_char_p, c_char_p, c_int32, c_int64, c_char_p, c_int32],
    ),
    "gt_fix_decode_exec_report": (
        c_int32,
        [c_char_p, c_int32, POINTER(Report), c_char_p, c_int32, c_char_p, c_int32],
    ),
    "gt_fix_verify_frame": (c_int32, [c_char_p, c_int32, c_char_p, c_int32, c_char_p, c_int32]),
    "gt_fix_session_create": (
        c_void_p,
        [c_char_p, c_char_p, c_int32, c_char_p, c_char_p, c_char_p, c_int32],
    ),
    "gt_fix_session_destroy": (None, [c_void_p]),
    "gt_fix_session_set_custom_tag": (None, [c_void_p, c_int32, c_char_p]),
    "gt_fix_session_restore_sequences": (None, [c_void_p, c_int64, c_int64]),
    "gt_fix_session_get_sequences": (None, [c_void_p, POINTER(c_int64), POINTER(c_int64)]),
    "gt_fix_session_clear_resend": (None, [c_void_p]),
    "gt_fix_session_make_logon": (
        c_int32,
        [c_void_p, c_int64, c_int32, POINTER(c_int64), c_char_p, c_int32],
    ),
    "gt_fix_session_make_logout": (
        c_int32,
        [c_void_p, c_int64, c_char_p, POINTER(c_int64), c_char_p, c_int32],
    ),
    "gt_fix_session_make_heartbeat": (
        c_int32,
        [c_void_p, c_int64, c_char_p, POINTER(c_int64), c_char_p, c_int32],
    ),
    "gt_fix_session_make_test_request": (
        c_int32,
        [c_void_p, c_int64, c_char_p, POINTER(c_int64), c_char_p, c_int32],
    ),
    "gt_fix_session_make_reject": (
        c_int32,
        [c_void_p, c_int64, c_int64, c_char_p, POINTER(c_int64), c_char_p, c_int32],
    ),
    "gt_fix_session_make_new_order": (
        c_int32,
        [c_void_p, POINTER(Order), c_int64, POINTER(c_int64), c_char_p, c_int32],
    ),
    "gt_fix_session_make_cancel": (
        c_int32,
        [c_void_p, POINTER(Order), c_char_p, c_int64, POINTER(c_int64), c_char_p, c_int32],
    ),
    "gt_fix_session_make_replace": (
        c_int32,
        [c_void_p, POINTER(Order), c_char_p, c_int64, POINTER(c_int64), c_char_p, c_int32],
    ),
    "gt_fix_session_make_status_request": (
        c_int32,
        [c_void_p, c_char_p, c_char_p, c_int32, c_int64, POINTER(c_int64), c_char_p, c_int32],
    ),
    "gt_fix_session_on_message": (
        c_int32,
        [c_void_p, c_char_p, c_int32, c_int64, POINTER(FixAction), POINTER(Report), c_char_p, c_int32],
    ),
    "gt_fix_session_reply": (c_int32, [c_void_p, c_int32, c_char_p, c_int32]),
}

_NAME = {"win32": "gammatrade_core.dll", "darwin": "libgammatrade_core.dylib"}.get(
    sys.platform, "libgammatrade_core.so"
)


def _find_library() -> Path:
    override = os.getenv("GAMMATRADE_CORE_LIB")
    if override:
        return Path(override)
    here = Path(__file__).resolve().parent
    # In an editable install the library is in site-packages, not next to this file
    for folder in (here, Path(sysconfig.get_path("platlib")) / "gammatrade" / "core"):
        if (folder / _NAME).is_file():
            return folder / _NAME
    raise ImportError(
        f"{_NAME} is missing, so this GammaTrade install is incomplete. Reinstall it with "
        "`pip install --force-reinstall gammatrade`, or `pip install -e .` in a source checkout."
    )


def _load() -> ctypes.CDLL:
    path = _find_library()
    library = ctypes.CDLL(str(path))
    for name, (result, arguments) in _FUNCTIONS.items():
        function = getattr(library, name, None)
        if function is None:
            break
        function.restype, function.argtypes = result, arguments
    else:
        if library.gt_abi_version() == ABI_VERSION:
            return library
    raise ImportError(f"{path} belongs to another version of GammaTrade. Reinstall the package.")


lib = _load()
