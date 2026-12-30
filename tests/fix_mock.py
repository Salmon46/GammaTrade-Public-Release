"""Local async TCP/TLS FIX 4.4 acceptor used by tests."""

from __future__ import annotations

import asyncio
import contextlib
import ssl
import time
from collections.abc import Sequence

from gammatrade.venues.base import VenueError
from gammatrade.venues.fix import fix_frame, parse_tags, read_fix_frame, verify_fix_frame_cpp


def _utc_now() -> str:
    now = time.time()
    ms = int((now - int(now)) * 1000)
    return time.strftime("%Y%m%d-%H:%M:%S", time.gmtime(now)) + f".{ms:03d}"


class MockFixAcceptor:
    """Local async TCP/TLS FIX 4.4 acceptor used by tests."""

    def __init__(
        self,
        fill_price: float = 100.0,
        *,
        ssl_context: ssl.SSLContext | None = None,
        drop_status_requests: bool = False,
        reject_amends: bool = False,
        refuse_logon_reason: str = "",
        strict_header_order: bool = True,
        expected_username: str = "",
        expected_password: str = "",
    ) -> None:
        self.fill_price = fill_price
        self.ssl_context = ssl_context
        self.drop_status_requests = drop_status_requests
        self.reject_amends = reject_amends
        self.refuse_logon_reason = refuse_logon_reason
        self.strict_header_order = strict_header_order
        self.expected_username = expected_username
        self.expected_password = expected_password
        self.server: asyncio.AbstractServer | None = None
        self.port: int = 0
        self.received_types: list[str] = []
        self.received_messages: list[dict[int, str]] = []
        self.received_raw: list[bytes] = []
        self._seq = 1
        self._expected_client_seq = 1
        self._orders: dict[str, dict[str, str]] = {}
        self._writers: list[tuple[asyncio.StreamWriter, str, str]] = []

    async def fill_open_order(
        self,
        cl_id: str,
        fill_price: float | None = None,
        *,
        fill_qty: float | None = None,
        commission: float = 0.0,
        comm_type: str = "3",
        exec_id: str | None = None,
    ) -> None:
        """Simulate an exchange fill (partial or full) on a resting limit or amended order."""
        rec = self._orders.get(cl_id)
        if rec is None or not self._writers:
            return
        total_qty = float(rec["qty"])
        prev_filled = float(rec["filled"])
        delta = (total_qty - prev_filled) if fill_qty is None else min(fill_qty, total_qty - prev_filled)
        new_filled = prev_filled + delta
        px = fill_price if fill_price is not None else float(rec["px"])
        prev_avg = float(rec.get("avg_px", "0"))
        avg_px = ((prev_filled * prev_avg) + (delta * px)) / new_filled if new_filled > 0 else px
        status = "2" if new_filled >= total_qty - 1e-9 else "1"
        rec["status"] = status
        rec["filled"] = f"{new_filled:g}"
        rec["avg_px"] = f"{avg_px:g}"
        rec["px"] = f"{px:g}"
        writer, me, peer = self._writers[-1]
        extra: list[tuple[int, str]] = []
        if commission > 0:
            extra.extend([(12, f"{commission:g}"), (13, comm_type)])
        await self._send_exec(
            writer,
            me,
            peer,
            cl_id,
            rec["sym"],
            rec["side"],
            rec["qty"],
            rec["filled"],
            rec["avg_px"],
            status,
            exec_type="F",
            last_qty=f"{delta:g}",
            last_px=f"{px:g}",
            exec_id=exec_id,
            extra=extra,
        )

    async def bust_trade(self, cl_id: str, bust_qty: float, bust_price: float) -> None:
        """Simulate a Trade Cancel / Bust (ExecType 150=H)."""
        rec = self._orders.get(cl_id)
        if rec is None or not self._writers:
            return
        new_filled = max(0.0, float(rec["filled"]) - bust_qty)
        rec["filled"] = f"{new_filled:g}"
        rec["status"] = "1" if new_filled > 0 else "0"
        writer, me, peer = self._writers[-1]
        await self._send_exec(
            writer,
            me,
            peer,
            cl_id,
            rec["sym"],
            rec["side"],
            rec["qty"],
            rec["filled"],
            rec.get("avg_px", f"{bust_price:g}"),
            rec["status"],
            exec_type="H",
            last_qty=f"{bust_qty:g}",
            last_px=f"{bust_price:g}",
        )

    async def drop_clients(self) -> None:
        """Force-close all active client TCP sockets to test reconnection."""
        for writer, _, _ in list(self._writers):
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
        self._writers.clear()

    async def start(self) -> int:
        self.server = await asyncio.start_server(self._handle_client, "127.0.0.1", 0, ssl=self.ssl_context)
        sock = self.server.sockets[0]
        self.port = int(sock.getsockname()[1])
        return self.port

    async def stop(self) -> None:
        await self.drop_clients()
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
            self.server = None

    async def _send_exec(
        self,
        writer: asyncio.StreamWriter,
        sender: str,
        target: str,
        cl_id: str,
        sym: str,
        side: str,
        qty: str,
        filled: str,
        avg_px: str,
        status: str,
        exec_type: str | None = None,
        *,
        last_qty: str | None = None,
        last_px: str | None = None,
        exec_id: str | None = None,
        order_id: str | None = None,
        extra: Sequence[tuple[int, str]] = (),
    ) -> None:
        lq = filled if last_qty is None else last_qty
        lp = avg_px if last_px is None else last_px
        fields: list[tuple[int, str]] = [
            (49, sender),
            (56, target),
            (34, str(self._seq)),
            (52, _utc_now()),
            (37, order_id if order_id is not None else f"FIX-{self._seq}"),
            (11, cl_id),
            (17, exec_id or f"EXEC-{self._seq}"),
            (150, exec_type or status),
            (39, status),
            (55, sym),
            (54, side),
            (38, qty),
            (14, filled),
            (6, avg_px if float(filled) > 0 else "0"),
            (32, lq),
            (31, lp if float(lq) > 0 else "0"),
            *extra,
        ]
        exec_rep = fix_frame("8", fields)
        self._seq += 1
        writer.write(exec_rep)
        await writer.drain()

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                raw = await read_fix_frame(reader)
                msg_type = verify_fix_frame_cpp(raw)
                self.received_raw.append(raw)
                self.received_types.append(msg_type)
                tags = parse_tags(raw)
                self.received_messages.append(tags)
                me = tags.get(56, "ACCEPTOR")
                peer = tags.get(49, "CLIENT")

                if msg_type == "A":
                    if self.refuse_logon_reason:
                        lo = fix_frame(
                            "5",
                            [
                                (49, me),
                                (56, peer),
                                (34, str(self._seq)),
                                (52, _utc_now()),
                                (58, self.refuse_logon_reason),
                            ],
                        )
                        self._seq += 1
                        writer.write(lo)
                        await writer.drain()
                        break
                    if self.expected_username and (
                        tags.get(553) != self.expected_username or tags.get(554) != self.expected_password
                    ):
                        lo = fix_frame(
                            "5",
                            [
                                (49, me),
                                (56, peer),
                                (34, str(self._seq)),
                                (52, _utc_now()),
                                (58, "Invalid credentials"),
                            ],
                        )
                        self._seq += 1
                        writer.write(lo)
                        await writer.drain()
                        break
                    self._writers.append((writer, me, peer))
                    if tags.get(141) == "Y":
                        self._seq = 1
                        self._expected_client_seq = 1
                    client_seq = int(tags.get(34, "1"))
                    if client_seq < self._expected_client_seq:
                        lo = fix_frame(
                            "5",
                            [
                                (49, me),
                                (56, peer),
                                (34, str(self._seq)),
                                (52, _utc_now()),
                                (
                                    58,
                                    f"MsgSeqNum too low, expecting {self._expected_client_seq} but received {client_seq}",
                                ),
                            ],
                        )
                        self._seq += 1
                        writer.write(lo)
                        await writer.drain()
                        break
                    self._expected_client_seq = client_seq + 1
                    ack_fields: list[tuple[int, str]] = [
                        (49, me),
                        (56, peer),
                        (34, str(self._seq)),
                        (52, _utc_now()),
                        (98, "0"),
                        (108, tags.get(108, "30")),
                    ]
                    if tags.get(141) == "Y":
                        ack_fields.append((141, "Y"))
                    self._seq += 1
                    writer.write(fix_frame("A", ack_fields))
                    await writer.drain()
                elif msg_type == "1":
                    self._expected_client_seq = max(self._expected_client_seq, int(tags.get(34, "0")) + 1)
                    hb: list[tuple[int, str]] = [
                        (49, me),
                        (56, peer),
                        (34, str(self._seq)),
                        (52, _utc_now()),
                    ]
                    if 112 in tags:
                        hb.append((112, tags[112]))
                    self._seq += 1
                    writer.write(fix_frame("0", hb))
                    await writer.drain()
                elif msg_type == "D":
                    self._expected_client_seq = max(self._expected_client_seq, int(tags.get(34, "0")) + 1)
                    cl_id = tags.get(11, "")
                    qty = tags.get(38, "1")
                    px = tags.get(44, str(self.fill_price))
                    sym = tags.get(55, "BTC/USD")
                    side = tags.get(54, "1")
                    status = "2" if tags.get(40) == "1" else "0"
                    filled = qty if status == "2" else "0"
                    self._orders[cl_id] = {
                        "sym": sym,
                        "side": side,
                        "qty": qty,
                        "px": px,
                        "avg_px": px if status == "2" else "0",
                        "status": status,
                        "filled": filled,
                    }
                    await self._send_exec(
                        writer,
                        me,
                        peer,
                        cl_id,
                        sym,
                        side,
                        qty,
                        filled,
                        px,
                        status,
                        exec_type="F" if status == "2" else "0",
                    )
                elif msg_type == "G":
                    self._expected_client_seq = max(self._expected_client_seq, int(tags.get(34, "0")) + 1)
                    orig_id = tags.get(41, "")
                    new_id = tags.get(11, orig_id)
                    if self.reject_amends or orig_id not in self._orders:
                        rej = fix_frame(
                            "9",
                            [
                                (49, me),
                                (56, peer),
                                (34, str(self._seq)),
                                (52, _utc_now()),
                                (37, f"FIX-{self._seq}"),
                                (11, new_id),
                                (41, orig_id),
                                (39, "0" if orig_id in self._orders else "8"),
                                (434, "2"),
                                (102, "0"),
                                (58, "Amend rejected"),
                            ],
                        )
                        self._seq += 1
                        writer.write(rej)
                        await writer.drain()
                        continue
                    qty = tags.get(38, "1")
                    px = tags.get(44, str(self.fill_price))
                    sym = tags.get(55, "BTC/USD")
                    side = tags.get(54, "1")
                    old = self._orders.pop(orig_id)
                    self._orders[new_id] = {
                        "sym": sym,
                        "side": side,
                        "qty": qty,
                        "px": px,
                        "avg_px": old.get("avg_px", "0"),
                        "status": "0",
                        "filled": old.get("filled", "0"),
                    }
                    await self._send_exec(
                        writer,
                        me,
                        peer,
                        new_id,
                        sym,
                        side,
                        qty,
                        old.get("filled", "0"),
                        px,
                        "0",
                        exec_type="5",
                        extra=[(41, orig_id)],
                    )
                elif msg_type == "F":
                    self._expected_client_seq = max(self._expected_client_seq, int(tags.get(34, "0")) + 1)
                    orig_id = tags.get(41, "")
                    rec = self._orders.get(orig_id)
                    if rec is None:
                        rej = fix_frame(
                            "9",
                            [
                                (49, me),
                                (56, peer),
                                (34, str(self._seq)),
                                (52, _utc_now()),
                                (37, "NONE"),
                                (11, tags.get(11, orig_id)),
                                (41, orig_id),
                                (39, "8"),
                                (434, "1"),
                                (102, "1"),
                                (58, "Unknown order"),
                            ],
                        )
                        self._seq += 1
                        writer.write(rej)
                        await writer.drain()
                        continue
                    rec["status"] = "4"
                    await self._send_exec(
                        writer,
                        me,
                        peer,
                        orig_id,
                        tags.get(55, rec.get("sym", "BTC/USD")),
                        tags.get(54, rec.get("side", "1")),
                        tags.get(38, rec.get("qty", "0")),
                        rec.get("filled", "0"),
                        rec.get("avg_px", "0"),
                        "4",
                        exec_type="4",
                    )
                elif msg_type == "H":
                    self._expected_client_seq = max(self._expected_client_seq, int(tags.get(34, "0")) + 1)
                    if self.drop_status_requests:
                        continue
                    cl_id = tags.get(11, "")
                    found_rec = self._orders.get(cl_id)
                    if found_rec:
                        await self._send_exec(
                            writer,
                            me,
                            peer,
                            cl_id,
                            found_rec["sym"],
                            found_rec["side"],
                            found_rec["qty"],
                            found_rec["filled"],
                            found_rec.get("avg_px", found_rec["px"]),
                            found_rec["status"],
                            exec_type="I",
                        )
                    else:
                        await self._send_exec(
                            writer,
                            me,
                            peer,
                            cl_id,
                            tags.get(55, "BTC/USD"),
                            tags.get(54, "1"),
                            "0",
                            "0",
                            "0",
                            "8",
                            exec_type="I",
                            order_id="NONE",
                            extra=[(103, "5"), (58, "Unknown order")],
                        )
                elif msg_type == "5":
                    self._expected_client_seq = max(self._expected_client_seq, int(tags.get(34, "0")) + 1)
                    break
                else:
                    self._expected_client_seq = max(self._expected_client_seq, int(tags.get(34, "0")) + 1)
        except (asyncio.IncompleteReadError, ConnectionError, OSError, VenueError):
            pass
        finally:
            self._writers = [(w, m, p) for (w, m, p) in self._writers if w is not writer]
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
