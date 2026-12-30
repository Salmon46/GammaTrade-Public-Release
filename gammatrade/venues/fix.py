"""FIX 4.4 execution venue backed by the C++ session in ``cpp/src/fix44.cpp``."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import ssl
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator, Mapping, Sequence
from ctypes import byref, c_int64, create_string_buffer
from dataclasses import replace as dc_replace
from pathlib import Path
from typing import Any, ClassVar

from gammatrade.core import _native
from gammatrade.core._native import lib
from gammatrade.core.engine import report_from_c
from gammatrade.core.models import Order, OrderStatus, OrderType, Report, Side
from gammatrade.venues.base import Account, Venue, VenueError, VenueOrder

logger = logging.getLogger("gammatrade.fix")

SOH = b"\x01"
_MAX_BODY_BYTES = 1_048_576
_MAX_SEEN_EXEC_IDS = 2_000


def fix_frame(msg_type: str, fields: Sequence[tuple[int, str]]) -> bytes:
    """Build a framed FIX 4.4 message with BodyLength (9) and CheckSum (10)."""
    header_order = (49, 56, 34, 43, 97, 52, 122)
    field_map = {tag: val for tag, val in fields if tag not in (8, 9, 10, 35)}
    body_parts = [f"35={msg_type}"]
    for htag in header_order:
        if htag in field_map:
            body_parts.append(f"{htag}={field_map[htag]}")
    header_set = set(header_order)
    for tag, val in fields:
        if tag not in (8, 9, 10, 35) and tag not in header_set:
            body_parts.append(f"{tag}={val}")
    body = ("\x01".join(body_parts) + "\x01").encode("ascii")
    head = f"8=FIX.4.4\x019={len(body)}\x01".encode("ascii")
    payload = head + body
    checksum = sum(payload) % 256
    return payload + f"10={checksum:03d}\x01".encode("ascii")


def parse_tags(raw: bytes) -> dict[int, str]:
    """Parse ASCII FIX tag=value fields, skipping over RawData (95/96) payloads."""
    tags: dict[int, str] = {}
    pos = 0
    raw_len = -1
    n = len(raw)
    while pos < n:
        eq = raw.find(b"=", pos)
        if eq <= pos:
            break
        try:
            tag = int(raw[pos:eq].decode("ascii"))
        except ValueError:
            break
        val_start = eq + 1
        if tag == 96 and raw_len >= 0:
            end = val_start + raw_len
            raw_len = -1
        else:
            end = raw.find(SOH, val_start)
        if end < 0 or end >= n:
            break
        val_bytes = raw[val_start:end]
        val = val_bytes.decode("latin1") if tag == 96 else val_bytes.decode("ascii", errors="replace")
        tags[tag] = val
        if tag == 95:
            with contextlib.suppress(ValueError):
                raw_len = int(val)
        pos = end + 1
    return tags


async def read_fix_frame(reader: asyncio.StreamReader) -> bytes:
    """Read one FIX 4.4 frame using ``9=BodyLength``."""
    try:
        header = await reader.readuntil(SOH)
    except asyncio.LimitOverrunError as err:
        raise VenueError("FIX header field exceeds buffer limit") from err
    if header != b"8=FIX.4.4\x01":
        raise VenueError(f"Unexpected FIX BeginString header: {header!r}")
    try:
        len_field = await reader.readuntil(SOH)
    except asyncio.LimitOverrunError as err:
        raise VenueError("FIX BodyLength field exceeds buffer limit") from err
    if not len_field.startswith(b"9=") or not len_field.endswith(SOH):
        raise VenueError(f"Malformed FIX BodyLength field: {len_field!r}")
    try:
        body_len = int(len_field[2:-1].decode("ascii"))
    except ValueError as err:
        raise VenueError(f"Invalid FIX BodyLength: {len_field!r}") from err
    if body_len < 0 or body_len > _MAX_BODY_BYTES:
        raise VenueError(f"FIX BodyLength out of bounds: {body_len}")
    body = await reader.readexactly(body_len)
    try:
        trailer = await reader.readuntil(SOH)
    except asyncio.LimitOverrunError as err:
        raise VenueError("FIX CheckSum field exceeds buffer limit") from err
    if not trailer.startswith(b"10=") or not trailer.endswith(SOH):
        raise VenueError(f"Malformed FIX CheckSum trailer: {trailer!r}")
    return header + len_field + body + trailer


def encode_new_order_cpp(sender: str, target: str, seq: int, order: Order, now_ms: int) -> bytes:
    """Encode a ``NewOrderSingle`` (35=D) via the C++ FIX codec."""
    c_order = _order_to_c(order)
    buf = create_string_buffer(2048)
    n = lib.gt_fix_encode_new_order(
        sender.encode(), target.encode(), seq, byref(c_order), now_ms, buf, len(buf)
    )
    if n <= 0:
        raise VenueError("C++ FIX 4.4 codec failed to encode NewOrderSingle")
    return buf.raw[:n]


def encode_cancel_cpp(sender: str, target: str, seq: int, order: Order, cancel_id: str, now_ms: int) -> bytes:
    """Encode an ``OrderCancelRequest`` (35=F) via the C++ FIX codec."""
    c_order = _order_to_c(order)
    buf = create_string_buffer(2048)
    n = lib.gt_fix_encode_cancel(
        sender.encode(), target.encode(), seq, byref(c_order), cancel_id.encode(), now_ms, buf, len(buf)
    )
    if n <= 0:
        raise VenueError("C++ FIX 4.4 codec failed to encode OrderCancelRequest")
    return buf.raw[:n]


def encode_replace_cpp(
    sender: str, target: str, seq: int, order: Order, replace_id: str, now_ms: int
) -> bytes:
    """Encode an ``OrderCancelReplaceRequest`` (35=G) via the C++ FIX codec."""
    c_order = _order_to_c(order)
    buf = create_string_buffer(2048)
    n = lib.gt_fix_encode_replace(
        sender.encode(), target.encode(), seq, byref(c_order), replace_id.encode(), now_ms, buf, len(buf)
    )
    if n <= 0:
        raise VenueError("C++ FIX 4.4 codec failed to encode OrderCancelReplaceRequest")
    return buf.raw[:n]


def encode_status_request_cpp(
    sender: str, target: str, seq: int, client_order_id: str, symbol: str, side: Side, now_ms: int
) -> bytes:
    """Encode an ``OrderStatusRequest`` (35=H) via the C++ FIX codec."""
    buf = create_string_buffer(1024)
    n = lib.gt_fix_encode_status_request(
        sender.encode(),
        target.encode(),
        seq,
        client_order_id.encode(),
        symbol.encode(),
        int(side),
        now_ms,
        buf,
        len(buf),
    )
    if n <= 0:
        raise VenueError("C++ FIX 4.4 codec failed to encode OrderStatusRequest")
    return buf.raw[:n]


def decode_exec_report_cpp(frame: bytes) -> tuple[Report, str]:
    """Decode a FIX 4.4 ``ExecutionReport`` (35=8) via the C++ codec."""
    out = _native.Report()
    venue_id = create_string_buffer(128)
    err = create_string_buffer(256)
    ok = lib.gt_fix_decode_exec_report(frame, len(frame), byref(out), venue_id, len(venue_id), err, len(err))
    if not ok:
        raise VenueError(err.value.decode(errors="replace") or "Invalid FIX ExecutionReport")
    return report_from_c(out), venue_id.value.decode(errors="replace")


def verify_fix_frame_cpp(frame: bytes) -> str:
    """Validate a FIX 4.4 frame in C++ and return its ``MsgType`` (tag 35)."""
    msg_type = create_string_buffer(16)
    err = create_string_buffer(256)
    if not lib.gt_fix_verify_frame(frame, len(frame), msg_type, len(msg_type), err, len(err)):
        raise VenueError(err.value.decode(errors="replace") or "Invalid FIX frame")
    return msg_type.value.decode(errors="replace")


def _validate_order_id(order_id: str) -> None:
    encoded = order_id.encode("ascii", errors="strict")
    if not encoded or len(encoded) >= _native.ORDER_ID_SIZE:
        raise VenueError(
            f"FIX ClOrdID must be 1..{_native.ORDER_ID_SIZE - 1} ASCII bytes, got {len(encoded)}"
        )


def _order_to_c(order: Order) -> _native.Order:
    _validate_order_id(order.client_order_id)
    sym_bytes = order.symbol.encode("ascii", errors="strict")
    if not sym_bytes or len(sym_bytes) >= _native.SYMBOL_SIZE:
        raise VenueError(f"FIX Symbol must be 1..{_native.SYMBOL_SIZE - 1} ASCII bytes")
    return _native.Order(
        0,
        order.client_order_id.encode("ascii"),
        sym_bytes,
        order.side,
        order.type,
        order.time_in_force,
        order.status,
        order.reduce_only,
        order.post_only,
        order.triggered,
        order.is_exit,
        order.quantity,
        order.filled_quantity,
        order.limit_price,
        order.stop_price,
        order.average_price,
        order.commission,
        order.created_ms,
        order.exits.stop_loss,
        order.exits.take_profit,
        order.exits.trailing_stop,
    )


class FixVenue(Venue):
    """FIX 4.4 execution venue over async TCP or TLS.

    Delegates session framing, sequence tracking, sender/target checks, resend replay,
    and ExecutionReport decoding to ``gammatrade::fix::FixSession`` in C++17.
    """

    name: ClassVar[str] = "fix44"
    trades: ClassVar[bool] = True
    reports_balances: ClassVar[bool] = False

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 9878,
        sender_comp_id: str = "GAMMATRADE",
        target_comp_id: str = "ACCEPTOR",
        heart_bt_int: int = 30,
        initial_cash: float | None = None,
        *,
        use_tls: bool = False,
        ssl_context: ssl.SSLContext | None = None,
        reset_seq_on_logon: bool = False,
        seq_store_path: str | Path | None = None,
        username: str = "",
        password: str = "",
        account: str = "",
        short_sell_side: bool = False,
        custom_tags: Mapping[int, str] | None = None,
        reconnect: bool = True,
        request_timeout: float = 5.0,
    ) -> None:
        self.host = host
        self.port = port
        self.sender_comp_id = sender_comp_id
        self.target_comp_id = target_comp_id
        self.heart_bt_int = max(1, int(heart_bt_int))
        self.use_tls = use_tls or ssl_context is not None
        self.ssl_context = ssl_context
        self.reset_seq_on_logon = reset_seq_on_logon
        self.seq_store_path = Path(seq_store_path) if seq_store_path else None
        self.username = username
        self.password = password
        self.account_id = account
        self.short_sell_side = short_sell_side
        self.custom_tags = dict(custom_tags or {})
        self.reconnect = reconnect
        self.request_timeout = request_timeout

        self._session: Any = lib.gt_fix_session_create(
            sender_comp_id.encode(),
            target_comp_id.encode(),
            self.heart_bt_int,
            username.encode() if username else None,
            password.encode() if password else None,
            account.encode() if account else None,
            1 if short_sell_side else 0,
        )
        for tag, val in self.custom_tags.items():
            lib.gt_fix_session_set_custom_tag(self._session, int(tag), str(val).encode())

        self._cash = float(initial_cash) if initial_cash is not None else 0.0
        self._positions: dict[str, float] = {}
        self._last_prices: dict[str, float] = {}
        self._order_filled: dict[str, float] = {}
        self._order_commission: dict[str, float] = {}
        self._seen_exec_ids: deque[str] = deque(maxlen=_MAX_SEEN_EXEC_IDS)
        self._seen_exec_set: set[str] = set()

        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._listener: asyncio.Task[None] | None = None
        self._heartbeat_task: asyncio.Task[None] | None = None
        self._reconnect_task: asyncio.Task[None] | None = None
        self._connected = asyncio.Event()
        self._closed = False
        self._has_connected = False
        self._last_rx = 0.0
        self._last_tx = 0.0
        self._test_req_sent_at: float | None = None
        self._send_lock = asyncio.Lock()

        self._orders: dict[str, VenueOrder] = {}
        self._canonical_id: dict[str, str] = {}
        self._latest_wire_id: dict[str, str] = {}
        self._pending_replace: dict[str, str] = {}
        self._amend_locks: dict[str, asyncio.Lock] = {}

        # Separate pending waiter registries so find_order() never overwrites submit()/amend().
        self._pending_submit: dict[str, asyncio.Future[VenueOrder]] = {}
        self._pending_replace_waiters: dict[str, asyncio.Future[VenueOrder]] = {}
        self._pending_status: dict[str, list[asyncio.Future[VenueOrder | None]]] = {}
        self._seq_to_waiter: dict[int, tuple[str, str]] = {}

        self._changes: asyncio.Queue[str] = asyncio.Queue()
        self.rejects: list[str] = []
        self._load_sequences()

    def __del__(self) -> None:
        handle = getattr(self, "_session", None)
        if handle:
            self._session = None
            with contextlib.suppress(Exception):
                lib.gt_fix_session_destroy(handle)

    @property
    def _out_seq(self) -> int:
        out_seq, in_seq = c_int64(), c_int64()
        lib.gt_fix_session_get_sequences(self._session, byref(out_seq), byref(in_seq))
        return int(out_seq.value)

    @property
    def _in_seq(self) -> int:
        out_seq, in_seq = c_int64(), c_int64()
        lib.gt_fix_session_get_sequences(self._session, byref(out_seq), byref(in_seq))
        return int(in_seq.value)

    def supports(self, order: Order) -> bool:
        return order.type in (OrderType.MARKET, OrderType.LIMIT, OrderType.STOP, OrderType.STOP_LIMIT)

    def save_state(self) -> dict[str, Any]:
        return {
            "out_seq": self._out_seq,
            "in_seq": self._in_seq,
            "cash": self._cash,
            "positions": dict(self._positions),
            "order_filled": dict(self._order_filled),
            "order_commission": dict(self._order_commission),
            "seen_exec_ids": list(self._seen_exec_ids),
            "canonical_id": dict(self._canonical_id),
            "latest_wire_id": dict(self._latest_wire_id),
        }

    def load_state(self, state: Any) -> None:
        if not isinstance(state, dict):
            return
        out_seq = max(self._out_seq, int(state.get("out_seq", 1)))
        in_seq = max(self._in_seq, int(state.get("in_seq", 1)))
        lib.gt_fix_session_restore_sequences(self._session, out_seq, in_seq)
        if "cash" in state:
            self._cash = float(state["cash"])
        if isinstance(state.get("positions"), dict):
            self._positions = {str(k): float(v) for k, v in state["positions"].items()}
        if isinstance(state.get("order_filled"), dict):
            self._order_filled = {str(k): float(v) for k, v in state["order_filled"].items()}
        if isinstance(state.get("order_commission"), dict):
            self._order_commission = {str(k): float(v) for k, v in state["order_commission"].items()}
        if isinstance(state.get("seen_exec_ids"), list):
            self._seen_exec_ids.clear()
            self._seen_exec_set.clear()
            for eid in state["seen_exec_ids"][-_MAX_SEEN_EXEC_IDS:]:
                s = str(eid)
                self._seen_exec_ids.append(s)
                self._seen_exec_set.add(s)
        if isinstance(state.get("canonical_id"), dict):
            self._canonical_id = {str(k): str(v) for k, v in state["canonical_id"].items()}
        if isinstance(state.get("latest_wire_id"), dict):
            self._latest_wire_id = {str(k): str(v) for k, v in state["latest_wire_id"].items()}

    def _load_sequences(self) -> None:
        if self.seq_store_path and self.seq_store_path.is_file():
            try:
                data = json.loads(self.seq_store_path.read_text(encoding="utf-8"))
                if not isinstance(data, dict) or "out_seq" not in data or "in_seq" not in data:
                    raise ValueError("missing out_seq or in_seq keys")
                out_seq = int(data["out_seq"])
                in_seq = int(data["in_seq"])
                if out_seq < 1 or in_seq < 1:
                    raise ValueError("sequence numbers must be >= 1")
                lib.gt_fix_session_restore_sequences(self._session, out_seq, in_seq)
            except Exception as error:
                logger.warning(
                    "FIX 4.4 sequence file %s is damaged or unreadable (%s); resetting sequences to 1",
                    self.seq_store_path,
                    error,
                )

    def _persist_sequences(self) -> None:
        if self.seq_store_path is not None:
            self.seq_store_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.seq_store_path.with_name(f".{self.seq_store_path.name}.{os.getpid()}.tmp")
            payload = json.dumps({"out_seq": self._out_seq, "in_seq": self._in_seq})
            try:
                tmp.write_text(payload, encoding="utf-8")
                os.replace(tmp, self.seq_store_path)
            except BaseException:
                tmp.unlink(missing_ok=True)
                raise

    async def connect(self) -> None:
        self._closed = False
        await self._open_and_logon(reset_seq=self.reset_seq_on_logon and not self._has_connected)
        self._has_connected = True

    async def _open_and_logon(self, *, reset_seq: bool) -> None:
        ssl_arg: ssl.SSLContext | bool | None = None
        if self.use_tls:
            ssl_arg = self.ssl_context or ssl.create_default_context()
        reader, writer = await asyncio.open_connection(
            self.host,
            self.port,
            ssl=ssl_arg,
            limit=2 * _MAX_BODY_BYTES,
        )
        self._reader, self._writer = reader, writer
        lib.gt_fix_session_clear_resend(self._session)
        try:
            frame, _ = self._encode_logon(reset_seq)
            await self._send_raw(frame)
            ack = await asyncio.wait_for(read_fix_frame(reader), timeout=self.request_timeout)
            action, _report, replies = self._process_inbound_frame(ack)
            mt = action.msg_type.decode(errors="replace")
            rtxt = action.reject_text.decode(errors="replace")
            if action.comp_id_mismatch:
                raise VenueError(f"FIX 4.4 logon refused: {rtxt}")
            if action.session_logout or action.rejected:
                reason = rtxt or f"FIX message {mt}"
                raise VenueError(f"FIX 4.4 logon refused ({mt}): {reason}")
            if not action.session_logon:
                raise VenueError(f"FIX 4.4 acceptor returned {mt or 'unknown'} instead of Logon (35=A)")
            for rep_frame in replies:
                await self._send_raw(rep_frame)
        except Exception:
            await self._drop_socket()
            raise

        self._persist_sequences()
        now = time.monotonic()
        self._last_rx = now
        self._last_tx = now
        self._test_req_sent_at = None
        self._connected.set()
        self._listener = asyncio.create_task(self._listen())
        self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())

    async def _drop_socket(self) -> None:
        self._connected.clear()
        writer = self._writer
        self._reader = None
        self._writer = None
        if writer is not None:
            with contextlib.suppress(Exception):
                writer.close()
                await writer.wait_closed()

    def _fail_inflight(self, exc: Exception) -> None:
        for fut in list(self._pending_submit.values()):
            if not fut.done():
                fut.set_exception(exc)
        self._pending_submit.clear()
        for fut in list(self._pending_replace_waiters.values()):
            if not fut.done():
                fut.set_exception(exc)
        self._pending_replace_waiters.clear()
        self._pending_replace.clear()
        for waiters in list(self._pending_status.values()):
            for st_fut in waiters:
                if not st_fut.done():
                    st_fut.set_exception(exc)
        self._pending_status.clear()
        self._seq_to_waiter.clear()

    async def close(self) -> None:
        self._closed = True
        self._connected.clear()
        for task in (self._reconnect_task, self._heartbeat_task, self._listener):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        self._reconnect_task = self._heartbeat_task = self._listener = None
        if self._writer is not None:
            with contextlib.suppress(Exception):
                frame, _ = self._encode_logout()
                await self._send_raw(frame)
            await self._drop_socket()
        self._fail_inflight(ConnectionError("FIX 4.4 session closed"))
        self._persist_sequences()

    async def _ensure_connected(self, wait_timeout: float = 3.0) -> None:
        if self._writer is not None and self._connected.is_set():
            return
        if self._closed or not self.reconnect:
            raise ConnectionError("FIX 4.4 session is not connected")
        if self._reconnect_task is None or self._reconnect_task.done():
            self._reconnect_task = asyncio.create_task(self._reconnect_loop())
        try:
            await asyncio.wait_for(self._connected.wait(), timeout=wait_timeout)
        except TimeoutError as err:
            raise ConnectionError("FIX 4.4 session is reconnecting") from err

    async def _handle_disconnect(self, reason: str) -> None:
        if self._closed:
            return
        logger.warning("FIX 4.4 disconnected: %s", reason)
        current = asyncio.current_task()
        for task in (self._heartbeat_task, self._listener):
            if task is not None and task is not current:
                task.cancel()
        await self._drop_socket()
        self._fail_inflight(ConnectionError(f"FIX 4.4 disconnected: {reason}"))
        self._persist_sequences()
        if (
            self.reconnect
            and not self._closed
            and (self._reconnect_task is None or self._reconnect_task.done())
        ):
            self._reconnect_task = asyncio.create_task(self._reconnect_loop())

    async def _reconnect_loop(self) -> None:
        delay = 0.5
        while not self._closed and not self._connected.is_set():
            try:
                await asyncio.sleep(delay)
                if self._closed or self._connected.is_set():
                    return
                await self._open_and_logon(reset_seq=self.reset_seq_on_logon)
                logger.info("FIX 4.4 reconnected to %s:%s", self.host, self.port)
                return
            except asyncio.CancelledError:
                return
            except Exception as exc:
                logger.warning("FIX 4.4 reconnect failed (%s); retrying in %.1fs", exc, delay)
                delay = min(delay * 2.0, 30.0)

    async def account(self, symbols: Sequence[str]) -> Account:
        equity = self._cash + sum(
            qty * self._last_prices.get(sym, 0.0) for sym, qty in self._positions.items()
        )
        return Account(
            equity=equity,
            cash=self._cash,
            positions={s: q for s, q in self._positions.items() if abs(q) > 1e-12},
        )

    async def submit(self, order: Order) -> VenueOrder:
        _validate_order_id(order.client_order_id)
        await self._ensure_connected()
        fut: asyncio.Future[VenueOrder] = asyncio.get_running_loop().create_future()
        self._pending_submit[order.client_order_id] = fut
        frame, seq = self._encode_new_order(order)
        self._seq_to_waiter[seq] = ("submit", order.client_order_id)
        try:
            await self._send_raw(frame)
            return await asyncio.wait_for(fut, timeout=self.request_timeout)
        finally:
            self._pending_submit.pop(order.client_order_id, None)
            self._seq_to_waiter.pop(seq, None)

    async def amend(self, order: Order, *, replace_id: str | None = None) -> VenueOrder:
        """Send an ``OrderCancelReplaceRequest`` (35=G) to modify an open order in-place."""
        _validate_order_id(order.client_order_id)
        canonical = self._canonical_id.get(order.client_order_id, order.client_order_id)
        rep_id = replace_id or f"rep-{uuid.uuid4().hex[:12]}"
        _validate_order_id(rep_id)
        lock = self._amend_locks.setdefault(canonical, asyncio.Lock())
        async with lock:
            await self._ensure_connected()
            orig_wire_id = self._latest_wire_id.get(canonical, canonical)
            self._pending_replace[rep_id] = canonical
            wire_order = dc_replace(order, client_order_id=orig_wire_id)
            fut: asyncio.Future[VenueOrder] = asyncio.get_running_loop().create_future()
            self._pending_replace_waiters[rep_id] = fut
            frame, seq = self._encode_replace(wire_order, rep_id)
            self._seq_to_waiter[seq] = ("replace", rep_id)
            try:
                await self._send_raw(frame)
                return await asyncio.wait_for(fut, timeout=self.request_timeout)
            finally:
                self._pending_replace_waiters.pop(rep_id, None)
                self._pending_replace.pop(rep_id, None)
                self._seq_to_waiter.pop(seq, None)

    async def cancel(self, order: Order, venue_order_id: str) -> None:
        _validate_order_id(order.client_order_id)
        await self._ensure_connected()
        canonical = self._canonical_id.get(order.client_order_id, order.client_order_id)
        wire_id = self._latest_wire_id.get(canonical, canonical)
        wire_order = dc_replace(order, client_order_id=wire_id)
        cancel_id = f"cxl-{uuid.uuid4().hex[:12]}"
        self._canonical_id[cancel_id] = canonical
        frame, _seq = self._encode_cancel(wire_order, cancel_id)
        await self._send_raw(frame)

    async def find_order(self, order: Order, venue_order_id: str) -> VenueOrder | None:
        _validate_order_id(order.client_order_id)
        await self._ensure_connected()
        canonical = self._canonical_id.get(order.client_order_id, order.client_order_id)
        wire_id = self._latest_wire_id.get(canonical, canonical)
        fut: asyncio.Future[VenueOrder | None] = asyncio.get_running_loop().create_future()
        self._pending_status.setdefault(wire_id, []).append(fut)
        frame, seq = self._encode_status_request(wire_id, order.symbol, order.side)
        self._seq_to_waiter[seq] = ("status", wire_id)
        try:
            await self._send_raw(frame)
            return await asyncio.wait_for(fut, timeout=min(self.request_timeout, 2.0))
        except TimeoutError as err:
            cached = self._orders.get(canonical)
            if cached is not None:
                return cached
            raise TimeoutError(f"FIX 4.4 status query timed out for {canonical}") from err
        finally:
            waiters = self._pending_status.get(wire_id)
            if waiters is not None:
                with contextlib.suppress(ValueError):
                    waiters.remove(fut)
                if not waiters:
                    self._pending_status.pop(wire_id, None)
            self._seq_to_waiter.pop(seq, None)

    async def order_changes(self, symbols: Sequence[str]) -> AsyncIterator[str]:
        while True:
            yield await self._changes.get()

    def describe(self) -> str:
        proto = "FIX 4.4+TLS" if self.use_tls else "FIX 4.4"
        return f"{proto} ({self.sender_comp_id}->{self.target_comp_id} @ {self.host}:{self.port})"

    # C++ FixSession encoding wrappers

    def _encode_logon(self, reset_seq: bool) -> tuple[bytes, int]:
        buf = create_string_buffer(2048)
        seq = c_int64()
        n = lib.gt_fix_session_make_logon(
            self._session, int(time.time() * 1000), 1 if reset_seq else 0, byref(seq), buf, len(buf)
        )
        if n <= 0:
            raise VenueError("C++ FIX session failed to encode Logon")
        self._persist_sequences()
        return buf.raw[:n], int(seq.value)

    def _encode_logout(self, text: str = "") -> tuple[bytes, int]:
        buf = create_string_buffer(2048)
        seq = c_int64()
        n = lib.gt_fix_session_make_logout(
            self._session, int(time.time() * 1000), text.encode(), byref(seq), buf, len(buf)
        )
        if n <= 0:
            raise VenueError("C++ FIX session failed to encode Logout")
        self._persist_sequences()
        return buf.raw[:n], int(seq.value)

    def _encode_heartbeat(self, test_req_id: str = "") -> tuple[bytes, int]:
        buf = create_string_buffer(1024)
        seq = c_int64()
        n = lib.gt_fix_session_make_heartbeat(
            self._session, int(time.time() * 1000), test_req_id.encode(), byref(seq), buf, len(buf)
        )
        if n <= 0:
            raise VenueError("C++ FIX session failed to encode Heartbeat")
        self._persist_sequences()
        return buf.raw[:n], int(seq.value)

    def _encode_test_request(self, test_req_id: str) -> tuple[bytes, int]:
        buf = create_string_buffer(1024)
        seq = c_int64()
        n = lib.gt_fix_session_make_test_request(
            self._session, int(time.time() * 1000), test_req_id.encode(), byref(seq), buf, len(buf)
        )
        if n <= 0:
            raise VenueError("C++ FIX session failed to encode TestRequest")
        self._persist_sequences()
        return buf.raw[:n], int(seq.value)

    def _encode_reject(self, ref_seq: int, text: str) -> tuple[bytes, int]:
        buf = create_string_buffer(1024)
        seq = c_int64()
        n = lib.gt_fix_session_make_reject(
            self._session, int(time.time() * 1000), ref_seq, text[:100].encode(), byref(seq), buf, len(buf)
        )
        if n <= 0:
            raise VenueError("C++ FIX session failed to encode Reject")
        self._persist_sequences()
        return buf.raw[:n], int(seq.value)

    def _encode_new_order(self, order: Order) -> tuple[bytes, int]:
        c_order = _order_to_c(order)
        buf = create_string_buffer(4096)
        seq = c_int64()
        n = lib.gt_fix_session_make_new_order(
            self._session, byref(c_order), int(time.time() * 1000), byref(seq), buf, len(buf)
        )
        if n <= 0:
            raise VenueError("C++ FIX session failed to encode NewOrderSingle")
        self._persist_sequences()
        return buf.raw[:n], int(seq.value)

    def _encode_cancel(self, order: Order, cancel_id: str) -> tuple[bytes, int]:
        c_order = _order_to_c(order)
        buf = create_string_buffer(4096)
        seq = c_int64()
        n = lib.gt_fix_session_make_cancel(
            self._session,
            byref(c_order),
            cancel_id.encode(),
            int(time.time() * 1000),
            byref(seq),
            buf,
            len(buf),
        )
        if n <= 0:
            raise VenueError("C++ FIX session failed to encode OrderCancelRequest")
        self._persist_sequences()
        return buf.raw[:n], int(seq.value)

    def _encode_replace(self, order: Order, replace_id: str) -> tuple[bytes, int]:
        c_order = _order_to_c(order)
        buf = create_string_buffer(4096)
        seq = c_int64()
        n = lib.gt_fix_session_make_replace(
            self._session,
            byref(c_order),
            replace_id.encode(),
            int(time.time() * 1000),
            byref(seq),
            buf,
            len(buf),
        )
        if n <= 0:
            raise VenueError("C++ FIX session failed to encode OrderCancelReplaceRequest")
        self._persist_sequences()
        return buf.raw[:n], int(seq.value)

    def _encode_status_request(self, client_order_id: str, symbol: str, side: Side) -> tuple[bytes, int]:
        buf = create_string_buffer(2048)
        seq = c_int64()
        n = lib.gt_fix_session_make_status_request(
            self._session,
            client_order_id.encode(),
            symbol.encode(),
            int(side),
            int(time.time() * 1000),
            byref(seq),
            buf,
            len(buf),
        )
        if n <= 0:
            raise VenueError("C++ FIX session failed to encode OrderStatusRequest")
        self._persist_sequences()
        return buf.raw[:n], int(seq.value)

    def _process_inbound_frame(self, frame: bytes) -> tuple[_native.FixAction, Report | None, list[bytes]]:
        action = _native.FixAction()
        c_rep = _native.Report()
        err = create_string_buffer(256)
        ok = lib.gt_fix_session_on_message(
            self._session,
            frame,
            len(frame),
            int(time.time() * 1000),
            byref(action),
            byref(c_rep),
            err,
            len(err),
        )
        if not ok:
            raise VenueError(err.value.decode(errors="replace") or "Invalid FIX frame")
        replies: list[bytes] = []
        buf = create_string_buffer(8192)
        for idx in range(int(action.reply_count)):
            n = lib.gt_fix_session_reply(self._session, idx, buf, len(buf))
            if n > 0:
                replies.append(buf.raw[:n])
        self._persist_sequences()
        rep = report_from_c(c_rep) if action.has_report else None
        return action, rep, replies

    async def _send_raw(self, frame: bytes) -> None:
        async with self._send_lock:
            writer = self._writer
            if writer is None:
                raise ConnectionError("FIX 4.4 session is not connected")
            writer.write(frame)
            await writer.drain()
            self._last_tx = time.monotonic()

    async def _heartbeat_loop(self) -> None:
        interval = float(self.heart_bt_int)
        poll = min(interval * 0.25, 0.5)
        while self._writer is not None and not self._closed:
            await asyncio.sleep(poll)
            if self._writer is None or self._closed:
                return
            now = time.monotonic()
            if self._test_req_sent_at is not None and now - self._test_req_sent_at >= interval:
                await self._handle_disconnect("heartbeat timeout (no response to TestRequest)")
                return
            try:
                if now - self._last_tx >= interval:
                    hb, _ = self._encode_heartbeat()
                    await self._send_raw(hb)
                if self._test_req_sent_at is None and now - self._last_rx >= interval * 1.25:
                    tr, _ = self._encode_test_request(f"tr-{int(now * 1000)}")
                    await self._send_raw(tr)
                    self._test_req_sent_at = now
            except (ConnectionError, OSError) as exc:
                await self._handle_disconnect(f"heartbeat write error: {exc}")
                return

    def _fail_waiter_by_reject(self, ref_seq: int, ref_id: str, reason: str) -> None:
        if ref_id:
            self._pending_replace.pop(ref_id, None)
            for registry in (self._pending_replace_waiters, self._pending_submit):
                fut = registry.get(ref_id)
                if fut is not None and not fut.done():
                    fut.set_exception(VenueError(reason))
            for st_fut in self._pending_status.get(ref_id, ()):
                if not st_fut.done():
                    st_fut.set_exception(VenueError(reason))
        if ref_seq > 0 and ref_seq in self._seq_to_waiter:
            kind, key = self._seq_to_waiter.pop(ref_seq)
            if kind == "replace":
                self._pending_replace.pop(key, None)
                rep_fut = self._pending_replace_waiters.get(key)
                if rep_fut is not None and not rep_fut.done():
                    rep_fut.set_exception(VenueError(reason))
            elif kind == "submit":
                sub_fut = self._pending_submit.get(key)
                if sub_fut is not None and not sub_fut.done():
                    sub_fut.set_exception(VenueError(reason))
            elif kind == "status":
                for st_fut in self._pending_status.get(key, ()):
                    if not st_fut.done():
                        st_fut.set_exception(VenueError(reason))

    async def _listen(self) -> None:
        disconnect_reason: str | None = None
        while self._reader is not None and not self._closed:
            reader = self._reader
            try:
                frame = await read_fix_frame(reader)
            except (asyncio.IncompleteReadError, ConnectionError, OSError) as exc:
                disconnect_reason = str(exc) or type(exc).__name__
                break
            except VenueError as exc:
                self.rejects.append(str(exc))
                logger.warning("FIX framing error: %s", exc)
                if "exceeds buffer limit" in str(exc):
                    disconnect_reason = str(exc)
                    break
                with contextlib.suppress(Exception):
                    rej, _ = self._encode_reject(self._in_seq, str(exc))
                    await self._send_raw(rej)
                continue

            self._last_rx = time.monotonic()
            self._test_req_sent_at = None
            try:
                action, report, replies = self._process_inbound_frame(frame)
            except VenueError as exc:
                self.rejects.append(str(exc))
                with contextlib.suppress(Exception):
                    rej, _ = self._encode_reject(self._in_seq, str(exc))
                    await self._send_raw(rej)
                continue

            for rep_frame in replies:
                try:
                    await self._send_raw(rep_frame)
                except (ConnectionError, OSError) as exc:
                    disconnect_reason = str(exc)
                    break
            if disconnect_reason is not None:
                break

            msg_type = action.msg_type.decode(errors="replace")
            reject_text = action.reject_text.decode(errors="replace")
            if action.comp_id_mismatch:
                self.rejects.append(reject_text)
                continue
            if action.session_logout:
                disconnect_reason = reject_text or "broker sent Logout (35=5)"
                break
            if action.rejected and msg_type in ("3", "9", "j"):
                reason = reject_text or f"FIX message {msg_type} reject"
                self.rejects.append(reason)
                ref_id = action.ref_id.decode(errors="replace")
                self._fail_waiter_by_reject(int(action.ref_seq_num), ref_id, reason)
                continue
            if action.rejected:
                self.rejects.append(reject_text)
                continue

            if report is not None:
                self._handle_exec_report(action, report)

        if disconnect_reason is not None and not self._closed:
            await self._handle_disconnect(disconnect_reason)

    def _handle_exec_report(self, action: _native.FixAction, report: Report) -> None:
        wire_id = report.client_order_id
        orig_id = action.orig_cl_ord_id.decode(errors="replace")
        venue_order_id = action.venue_order_id.decode(errors="replace")
        exec_id = action.exec_id.decode(errors="replace")
        exec_type = action.exec_type.decode(errors="replace")

        # Unknown-order reply to OrderStatusRequest (150=I, 39=8, 103=5 / unknown):
        # Resolve status queries with None instead of marking a live order rejected.
        if action.is_unknown_order:
            for key in (wire_id, orig_id):
                for st_fut in self._pending_status.get(key, ()):
                    if not st_fut.done():
                        st_fut.set_result(None)
            return

        # Pending Replace (150=E or 39=E): keep original wire ID and waiter active until 150=5 or 35=9.
        if action.is_pending_replace:
            return

        if wire_id in self._pending_replace:
            canonical = self._pending_replace[wire_id]
            if report.status is OrderStatus.REJECTED or exec_type == "8":
                self._pending_replace.pop(wire_id, None)
                rep_fut = self._pending_replace_waiters.get(wire_id)
                if rep_fut is not None and not rep_fut.done():
                    rep_fut.set_exception(VenueError(report.message or "FIX replace rejected"))
                return
            self._pending_replace.pop(wire_id, None)
            self._canonical_id[wire_id] = canonical
            self._latest_wire_id[canonical] = wire_id
        else:
            canonical = self._canonical_id.get(wire_id, self._canonical_id.get(orig_id, orig_id or wire_id))
            if wire_id and wire_id != canonical and report.status is not OrderStatus.REJECTED:
                self._canonical_id[wire_id] = canonical
                if exec_type == "5":
                    self._latest_wire_id[canonical] = wire_id

        cum_commission = self._apply_fill_accounting(
            report,
            canonical,
            exec_id=exec_id,
            exec_type=exec_type,
            is_trade_cancel=bool(action.is_trade_cancel),
            is_status_reply=bool(action.is_status_reply),
        )
        msg_text = report.message
        if action.is_trade_cancel:
            msg_text = f"trade bust: {msg_text}" if msg_text else "trade bust"
        prev_vo = self._orders.get(canonical)
        if (
            action.is_status_reply
            and prev_vo is not None
            and prev_vo.message.startswith("trade bust")
            and prev_vo.filled_quantity == report.filled_quantity
        ):
            msg_text = prev_vo.message  # sessions learn about it from find_order()
        vo = VenueOrder(
            client_order_id=canonical,
            venue_order_id=venue_order_id,
            status=report.status,
            filled_quantity=report.filled_quantity,
            average_price=report.average_price,
            commission=cum_commission,
            message=msg_text,
        )
        changed = prev_vo is None or prev_vo != vo
        self._orders[canonical] = vo

        # Only trigger _changes when state actually changed and not on solicited status replies.
        if not action.is_status_reply and changed:
            self._changes.put_nowait(canonical)

        if action.is_status_reply:
            for key in (wire_id, canonical):
                for fut in self._pending_status.get(key, ()):
                    if not fut.done():
                        fut.set_result(vo)
            return

        for key in (wire_id, canonical):
            fut_rep = self._pending_replace_waiters.get(key)
            if fut_rep is not None and not fut_rep.done():
                fut_rep.set_result(vo)
            fut_sub = self._pending_submit.get(key)
            if fut_sub is not None and not fut_sub.done():
                fut_sub.set_result(vo)
            for fut_st in self._pending_status.get(key, ()):
                if not fut_st.done():
                    fut_st.set_result(vo)

    def _apply_fill_accounting(
        self,
        report: Report,
        canonical_id: str,
        *,
        exec_id: str,
        exec_type: str,
        is_trade_cancel: bool,
        is_status_reply: bool,
    ) -> float:
        key = canonical_id
        prev_filled = self._order_filled.get(key, 0.0)
        cum_comm = self._order_commission.get(key, 0.0)

        already_seen = bool(exec_id and exec_id in self._seen_exec_set)
        if exec_id and not already_seen and not is_status_reply:
            if len(self._seen_exec_ids) == _MAX_SEEN_EXEC_IDS:
                oldest = self._seen_exec_ids.popleft()
                self._seen_exec_set.discard(oldest)
            self._seen_exec_ids.append(exec_id)
            self._seen_exec_set.add(exec_id)

        if is_trade_cancel:
            delta = report.filled_quantity - prev_filled
            if delta < -1e-12:
                self._order_filled[key] = max(0.0, report.filled_quantity)
                px = report.last_price or report.average_price
                if px > 0:
                    self._last_prices[report.symbol] = px
                    signed = delta if report.side is Side.BUY else -delta
                    self._positions[report.symbol] = self._positions.get(report.symbol, 0.0) + signed
                    self._cash -= signed * px
                if report.commission > 0 and not already_seen:
                    cum_comm = max(0.0, cum_comm - report.commission)
                    self._order_commission[key] = cum_comm
                    self._cash += report.commission
            return cum_comm

        # Accumulate per-fill commission (tag 12) once per unique non-status fill ExecID.
        comm_added = 0.0
        if (
            not is_status_reply
            and not already_seen
            and report.commission > 0
            and (exec_type in ("1", "2", "F") or report.last_quantity > 1e-12)
        ):
            comm_added = report.commission
            cum_comm += comm_added
            self._order_commission[key] = cum_comm

        delta = report.filled_quantity - prev_filled
        if delta > 1e-12:
            self._order_filled[key] = report.filled_quantity
            px = report.last_price or report.average_price
            if px > 0:
                self._last_prices[report.symbol] = px
                signed = delta if report.side is Side.BUY else -delta
                self._positions[report.symbol] = self._positions.get(report.symbol, 0.0) + signed
                self._cash -= signed * px + comm_added
        elif comm_added > 0:
            self._cash -= comm_added
        return cum_comm
