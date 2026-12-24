"""VIP event listener — monitors a persistent CTPP channel for doorbell and call events.

The Comelit app's PUSH channel is one-shot (FCM token registration, then close).
Actual call events (doorbell ring = CALL_FSM_STATUS_CHANGE / IN_ALERTING) arrive as
binary VIP messages on the CTPP channel. This module opens a CTPP channel with the
apartment's VIP address on the persistent TCP connection and watches for incoming events.

Binary CTPP message format:
  [prefix LE16] [timestamp LE32] [action BE16] [flags/param BE16]
  [extra bytes] [0xFFFFFFFF] [caller\0] [callee\0\0]

Known prefixes (from PCAP analysis):
  0x18C0 = call init (client → server)
  0x1800 = ACK / response
  0x1820 = confirm ACK
  0x1840 = event/notification (server → client, during call)
  0x1860 = VIP event (server → client, call setup / FSM change)
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import struct
import time
from collections.abc import Callable

from .client import IconaBridgeClient
from .const import is_verbose_logging
from .ctpp import _VIP_ACK_TS_INCR, parse_registration_result
from .models import DeviceConfig, PushEvent
from .protocol import encode_call_response_ack, encode_ctpp_init

_LOGGER = logging.getLogger(__name__)

# CTPP prefixes sent by the device
PREFIX_ACK = 0x1800
PREFIX_CONFIRM = 0x1820
PREFIX_VIDEO_EVENT = 0x1840
PREFIX_VIP_EVENT = 0x1860
PREFIX_CALL_INIT = 0x18C0

# VIP FSM action codes (carried in 0x1860 messages)
ACTION_IDLE = 0x0000  # Device returned to idle state
ACTION_IN_ALERTING = 0x0001  # Incoming call / doorbell ring
ACTION_CONNECTED = 0x0002  # Call was answered
ACTION_DOOR_OPENED = 0x0003  # Door opened (OUT_INITIATED, confirmed by testing)
ACTION_OUT_ALERTING = 0x0004  # Outgoing call is ringing
ACTION_CLOSED = 0x0005  # Call ended
ACTION_CALL_TERMINATED = 0x000A  # Call terminated by far end (seen after video stop)
ACTION_REGISTRATION_RENEWAL = 0x0010  # REGISTER result — must ACK with 0x1800+0x1820

# Message code (parsed as "flags") of the RELEASE that ends a call.
MSG_CODE_RELEASE = 0x000E

# Seconds to wait for the device to answer a registration renewal.
RENEWAL_TIMEOUT = 10.0

# Minimum message size: prefix(2) + timestamp(4) + action(2) = 8
MIN_MSG_SIZE = 8


def _derive_event_ack_ts(dev_ts: int) -> int:
    """Derive the ACK timestamp for a device-initiated VIP event.

    Treating the 4-byte little-endian timestamp as raw bytes:
        ack[0] = dev[0] ^ 0x80   (direction bit)
        ack[1] = dev[1]
        ack[2] = dev[3]          (echo dev's view of phone seq)
        ack[3] = dev[2] + 1      (next expected dev seq, mod 256)
    """
    b = bytearray(dev_ts.to_bytes(4, "little"))
    b[0] ^= 0x80
    b[2], b[3] = b[3], (b[2] + 1) & 0xFF
    return int.from_bytes(b, "little")


def parse_ctpp_message(data: bytes) -> dict | None:
    """Parse a binary CTPP message into its components.

    Returns a dict with prefix, timestamp, action, addresses, etc.
    Returns None if the data is too short or doesn't look like a CTPP message.
    """
    if len(data) < MIN_MSG_SIZE:
        return None

    prefix = struct.unpack_from("<H", data, 0)[0]
    timestamp = struct.unpack_from("<I", data, 2)[0]
    action = struct.unpack_from(">H", data, 6)[0]

    result: dict = {
        "prefix": prefix,
        "timestamp": timestamp,
        "action": action,
        "raw": data,
    }

    # Extract flags if present (messages with flags are >= 10 bytes)
    if len(data) >= 10:
        result["flags"] = struct.unpack_from(">H", data, 8)[0]

    # Extract VIP addresses (null-terminated ASCII strings starting with "SB")
    addresses: list[str] = []
    i = 0
    while i < len(data) - 1:
        if data[i : i + 2] == b"SB":
            end = data.index(0, i) if 0 in data[i:] else len(data)
            addr = data[i:end].decode("ascii", errors="replace")
            addresses.append(addr)
            i = end + 1
        else:
            i += 1
    result["addresses"] = addresses

    return result


class VipEventListener:
    """Listens for VIP events on a persistent CTPP channel.

    Opens a CTPP channel with the apartment's VIP address so the device
    sends call-related binary events (doorbell ring, call end, etc.).
    """

    def __init__(
        self,
        client: IconaBridgeClient,
        config: DeviceConfig,
        callback: Callable[[PushEvent], None],
        init_ts: int,
    ) -> None:
        self._client = client
        self._config = config
        self._callback = callback
        # init_ts is the LE32 counter the coordinator sent in encode_ctpp_init.
        # All outgoing ACKs on this channel must use `init_ts + _VIP_ACK_TS_INCR`
        # (PCAP-verified: client never derives ACK ts from the device's
        # renewal ts — using device_ts causes the device to reject the ACK).
        self._init_ts = init_ts
        self._ack_ts = (init_ts + _VIP_ACK_TS_INCR) & 0xFFFFFFFF
        # (registration id, future) of the renewal waiting for its result.
        self._pending_renewal: tuple[int, asyncio.Future[int]] | None = None
        # Connection id (low 16 bits of the timestamp) of the ring in progress,
        # used to recognise the RELEASE that ends it.
        self._ring_conn_id: int | None = None
        self._task: asyncio.Task | None = None
        self._running = False
        # Timestamp of the last fired event per type — used to deduplicate
        # repeated transmissions (device retransmits call init every ~1-2s).
        self._last_fired: dict[str, float] = {}
        self._dedup_window: float = 10.0  # seconds
        # Tracks the last device timestamp seen per (prefix, action) pair so
        # we can detect retransmits: if the device resends the same message
        # with an identical timestamp within _retransmit_window seconds, our
        # previous ACK was not accepted.
        self._last_seen_ts: dict[tuple[int, int], tuple[int, float]] = {}
        self._retransmit_window: float = 10.0  # seconds
        # Counts (prefix, action) pairs that reached no handler — useful for
        # detecting firmware changes or unimplemented event types.
        self.decode_misses: dict[tuple[int, int], int] = {}
        # Number of times the listener loop has restarted after an unhandled
        # exception — surface this for diagnostics.
        self.restart_count: int = 0

    @property
    def init_ts(self) -> int:
        """Return the timestamp of the last registration sent on the channel."""
        return self._init_ts

    async def renew_registration(self, timeout: float = RENEWAL_TIMEOUT) -> bool | None:
        """Register again on the open channel, as the Comelit app does.

        The device only sends rings while the registration lease is valid, so
        this has to run before the lease ends. The listener task must be
        running: it receives the result and acknowledges it.

        Returns True if the device accepted it, False if it refused it, None
        if it did not answer in time.
        """
        init_ts = int(time.time()) & 0xFFFFFFFF
        future: asyncio.Future[int] = asyncio.get_running_loop().create_future()
        self._init_ts = init_ts
        self._ack_ts = (init_ts + _VIP_ACK_TS_INCR) & 0xFFFFFFFF
        self._pending_renewal = (init_ts & 0xFFFF, future)
        try:
            await self._client.send_binary(
                self._channel,
                encode_ctpp_init(self._config.apt_address, self._config.apt_subaddress, init_ts),
            )
            status = await asyncio.wait_for(future, timeout)
        except TimeoutError:
            return None
        finally:
            self._pending_renewal = None
        if status != 0:
            _LOGGER.warning("Device refused the registration renewal (status=0x%02X)", status)
        return status == 0

    def _resolve_renewal(self, data: bytes) -> None:
        """Hand a REGISTER result to the renewal that is waiting for it."""
        result = parse_registration_result(data)
        if result is None or self._pending_renewal is None:
            return
        reg_id, future = self._pending_renewal
        if result[0] == reg_id and not future.done():
            future.set_result(result[1])

    async def start(self) -> None:
        """Attach to the existing CTPP channel and start the listener task.

        The coordinator opens and initialises the CTPP channel before calling
        start(). This method simply looks it up and begins listening — no
        channel open, no init, no ACK pair needed here.
        """
        ctpp = self._client.get_channel("CTPP")
        if ctpp is None:
            raise RuntimeError(
                "CTPP channel not open — coordinator must call _open_ctpp_channels() before starting the VIP listener"
            )
        self._channel = ctpp

        self._running = True
        self._task = asyncio.create_task(self._listen_loop())
        if is_verbose_logging():
            _LOGGER.info("VIP event listener started on CTPP channel")

    async def stop_task(self) -> None:
        """Cancel the listener task only — leave CTPP_VIP / CSPB_VIP channels
        open in the client registry so the coordinator can rename them for
        reuse by a video session (avoids closing/reopening the CTPP session).
        """
        self._running = False
        if self._task and not self._task.done():
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        self._task = None

    async def stop(self) -> None:
        """Stop the listener task. Channels are owned by the coordinator."""
        await self.stop_task()

    async def _listen_loop(self) -> None:
        """Read binary messages from the CTPP channel and dispatch events.

        Supervisor: auto-restarts after unhandled exceptions, up to 5 times
        in 60 seconds, then re-raises so the coordinator can reconnect.
        """
        _RESTART_LIMIT = 5
        _RESTART_WINDOW = 60.0
        restart_times: list[float] = []

        while self._running:
            try:
                queue = self._channel.response_queue
                while self._running:
                    try:
                        data = await asyncio.wait_for(queue.get(), timeout=60.0)
                    except TimeoutError:
                        continue
                    await self._process_message(data)
            except asyncio.CancelledError:
                raise
            except Exception:
                now = time.time()
                restart_times = [t for t in restart_times if now - t < _RESTART_WINDOW]
                restart_times.append(now)
                self.restart_count += 1
                _LOGGER.error(
                    "VIP listener loop crashed (restart #%d, %d in %.0fs window)",
                    self.restart_count,
                    len(restart_times),
                    _RESTART_WINDOW,
                    exc_info=True,
                )
                if len(restart_times) > _RESTART_LIMIT:
                    _LOGGER.error(
                        "VIP listener exceeded %d restarts in %ds — escalating to coordinator",
                        _RESTART_LIMIT,
                        int(_RESTART_WINDOW),
                    )
                    raise
                await asyncio.sleep(1)

    async def _process_message(self, data: bytes) -> None:
        """Parse and dispatch a binary CTPP message."""
        msg = parse_ctpp_message(data)
        if msg is None:
            if is_verbose_logging():
                _LOGGER.debug(
                    "VIP: unparseable message (%d bytes): %s",
                    len(data),
                    data[:40].hex(),
                )
            return

        prefix = msg["prefix"]
        action = msg["action"]
        ts = msg["timestamp"]
        addresses = msg["addresses"]

        # Detect retransmits: device resending the same (prefix, action, ts)
        # means our previous ACK was not accepted.
        now = time.time()
        key = (prefix, action)
        last = self._last_seen_ts.get(key)
        is_retransmit = last is not None and last[0] == ts and (now - last[1]) < self._retransmit_window
        self._last_seen_ts[key] = (ts, now)

        # Log at INFO only for events that represent real VIP activity:
        # 0x18C0 (call init / doorbell), 0x1860 with a meaningful action.
        # 0x1840 messages and 0x1860/0x000A (CALL_TERMINATED) are video tail
        # traffic that floods the log after video stops — keep those at DEBUG.
        _is_real_vip = prefix == PREFIX_CALL_INIT or (
            prefix == PREFIX_VIP_EVENT and action not in (0x0000, ACTION_CALL_TERMINATED)
        )
        # Retransmits we expect and don't warn about:
        # - 0x1840 video tail (no valid counter to ACK after video stops)
        # - 0x1860/0x0003 (intentionally not ACK'd; see ACK branch below)
        _is_expected_retransmit = prefix == PREFIX_VIDEO_EVENT or (
            prefix == PREFIX_VIP_EVENT and action == ACTION_DOOR_OPENED
        )
        if is_retransmit:
            if _is_expected_retransmit:
                if is_verbose_logging():
                    _LOGGER.debug(
                        "VIP: expected retransmit ignored (prefix=0x%04X action=0x%04X ts=0x%08X)",
                        prefix,
                        action,
                        ts,
                    )
            else:
                _LOGGER.warning(
                    "VIP RETRANSMIT: prefix=0x%04X action=0x%04X ts=0x%08X "
                    "— our previous ACK was not accepted by device (addrs=%s)",
                    prefix,
                    action,
                    ts,
                    addresses,
                )
        elif _is_real_vip:
            if is_verbose_logging():
                _LOGGER.info(
                    "VIP event: prefix=0x%04X action=0x%04X ts=0x%08X flags=0x%04X addrs=%s (%d bytes)",
                    prefix,
                    action,
                    ts,
                    msg.get("flags", 0),
                    addresses,
                    len(data),
                )
        else:
            if is_verbose_logging():
                _LOGGER.debug(
                    "VIP tail/keepalive: prefix=0x%04X action=0x%04X ts=0x%08X (%d bytes)",
                    prefix,
                    action,
                    ts,
                    len(data),
                )

        if is_verbose_logging():
            _LOGGER.debug("VIP raw: %s", data.hex())

        # 0x1860/0x0010 is the device's answer to a registration we sent.
        # It must be ACKed with the pair (0x1800 + 0x1820) or it is resent.
        if prefix == PREFIX_VIP_EVENT and action == ACTION_REGISTRATION_RENEWAL:
            await self._send_renewal_ack(msg)
            self._resolve_renewal(data)
            return

        # ACK call-init (0x18C0) messages so the device clears its alerting state.
        # Without this ACK the device retransmits and the CTPP channel stays busy,
        # causing the next video-start codec exchange to time out.
        if prefix == PREFIX_CALL_INIT:
            await self._send_event_ack(msg)

        # ACK all call-phase (0x1840) and VIP FSM (0x1860) events, EXCEPT
        # door_opened (0x1860/0x0003) which does not require an ACK — the
        # device retransmits briefly then stops on its own, and any ACK we
        # send for it gets rejected anyway (wrong format / counter state).
        # Renewal (0x1860/0x0010) is handled above and returns early.
        if prefix in (PREFIX_VIDEO_EVENT, PREFIX_VIP_EVENT) and not (
            prefix == PREFIX_VIP_EVENT and action == ACTION_DOOR_OPENED
        ):
            await self._send_event_ack(msg)

        # Detect incoming call / doorbell ring.
        #
        # When someone rings the doorbell, the device sends a CALL_FSM_STATUS_CHANGE
        # event with IN_ALERTING status. Based on APK analysis:
        # - The native library receives this as a binary CTPP message
        # - Converts it to JSON with unit_type_id=1, msg_type_id=0,
        #   call_fsm_status_id=1 (IN_ALERTING)
        #
        # Since we don't have the native library's binary→JSON conversion,
        # we detect incoming calls heuristically:
        # - Device-initiated messages (0x1860, 0x1840, 0x18C0 from device)
        # - With a non-zero action code
        # - That contain our VIP address
        #
        # The 0x1800 prefix (ACK) is NOT an event — it's a response to our
        # messages, so we skip it.
        if prefix in (PREFIX_CALL_INIT, PREFIX_VIP_EVENT, PREFIX_VIDEO_EVENT):
            self._handle_vip_event(msg)

    async def _send_event_ack(self, msg: dict) -> None:
        """Send a single ACK (0x1800) for a device-initiated VIP event.

        Without this ACK the device retransmits the event and its CTPP
        state stays in "alerting", blocking subsequent door opens.

        ACK timestamp is derived from the device's event timestamp via
        `_derive_event_ack_ts`. Target address is `apt_address`; caller
        is `apt_address + apt_subaddress`.
        """
        apt_addr = self._config.apt_address
        apt_sub = self._config.apt_subaddress
        vip_address = f"{apt_addr}{apt_sub}"
        ack_ts = _derive_event_ack_ts(msg["timestamp"])
        try:
            await self._client.send_binary(
                self._channel,
                encode_call_response_ack(vip_address, apt_addr, ack_ts),
            )
            if is_verbose_logging():
                _LOGGER.debug(
                    "VIP: sent event ACK (action=0x%04X, ts=0x%08X)",
                    msg["action"],
                    self._ack_ts,
                )
        except Exception:
            _LOGGER.warning("VIP: failed to send event ACK", exc_info=True)

    async def _send_renewal_ack(self, msg: dict) -> None:
        """Acknowledge a 0x1860/0x0010 registration result.

        Timestamp is `init_ts + 0x01010000` — see __init__.
        """
        apt_addr = self._config.apt_address
        apt_sub = self._config.apt_subaddress
        vip_address = f"{apt_addr}{apt_sub}"
        try:
            await self._client.send_binary(
                self._channel,
                encode_call_response_ack(vip_address, apt_addr, self._ack_ts),
            )
            await self._client.send_binary(
                self._channel,
                encode_call_response_ack(vip_address, apt_addr, self._ack_ts, prefix=0x1820),
            )
            if is_verbose_logging():
                _LOGGER.info(
                    "VIP: sent renewal ACK pair (device_ts=0x%08X ack_ts=0x%08X)",
                    msg["timestamp"],
                    self._ack_ts,
                )
        except Exception:
            _LOGGER.warning("VIP: failed to send renewal ACK", exc_info=True)

    def _handle_vip_event(self, msg: dict) -> None:
        """Handle a VIP event that might be a doorbell ring or other call event."""
        prefix = msg["prefix"]
        action = msg["action"]
        addresses = msg["addresses"]
        conn_id = msg["timestamp"] & 0xFFFF

        # A RELEASE on the ring's own connection means the ring is over and
        # nobody answered it from here.
        if (
            prefix in (PREFIX_VIDEO_EVENT, PREFIX_VIP_EVENT)
            and action == ACTION_DOOR_OPENED
            and msg.get("flags") == MSG_CODE_RELEASE
            and conn_id == self._ring_conn_id
        ):
            self._ring_conn_id = None
            self._fire_event("missed_call", addresses)
            return

        # A 0x18C0 (call init) from the device means the device is initiating
        # a call to us — this IS the doorbell ring event.
        if prefix == PREFIX_CALL_INIT:
            if is_verbose_logging():
                _LOGGER.debug(
                    "CTPP call init received (action=0x%04X, addrs=%s)",
                    action,
                    addresses,
                )
            self._ring_conn_id = conn_id
            self._fire_event("ring", addresses)
            return

        # 0x1860 = VIP FSM event. Action encodes the event subtype — see ACTION_* constants.
        if prefix == PREFIX_VIP_EVENT and action != 0:
            if is_verbose_logging():
                _LOGGER.debug(
                    "VIP FSM event received: action=0x%04X flags=0x%04X addrs=%s",
                    action,
                    msg.get("flags", 0),
                    addresses,
                )
            if action == ACTION_IN_ALERTING:
                # IN_ALERTING: someone rang the doorbell
                self._ring_conn_id = conn_id
                self._fire_event("ring", addresses)
            elif action == ACTION_CONNECTED:
                # CONNECTED: call was answered
                pass
            elif action == ACTION_DOOR_OPENED:
                # 0x1860/0x0003 fires in two distinct cases:
                # - Real door open: caller (addresses[0]) is an entrance
                #   address (e.g. SB100001), echoing which entrance opened
                # - Apartment-side FSM transition after a missed/abandoned
                #   ring: caller is the apartment's own bare address (e.g.
                #   SB000006), no entrance involved
                # Only fire door_opened in the first case.
                caller = addresses[0] if addresses else ""
                if caller and caller == self._config.apt_address:
                    if is_verbose_logging():
                        _LOGGER.debug(
                            "VIP FSM 0x0003 ignored (apartment-internal, addrs=%s)",
                            addresses,
                        )
                else:
                    self._fire_event("door_opened", addresses)
            elif action == ACTION_OUT_ALERTING:
                # OUT_ALERTING: outgoing call is ringing
                pass
            elif action == ACTION_CLOSED:
                # CLOSED: call ended
                pass
            elif action == ACTION_IDLE:
                # IDLE: device returned to idle state
                pass
            else:
                key = (prefix, action)
                self.decode_misses[key] = self.decode_misses.get(key, 0) + 1
                if is_verbose_logging():
                    _LOGGER.debug(
                        "VIP FSM event ignored (unknown action=0x%04X, miss_count=%d)",
                        action,
                        self.decode_misses[key],
                    )
            return

        # 0x1840/0x0000 is an empty keepalive the device sends after ~20 s
        # without traffic on a call. It was already ACKed and says nothing
        # about how the call ended.
        if prefix == PREFIX_VIDEO_EVENT and action == 0:
            return

        # 0x1840 events are call-related but may be codec negotiation, config
        # acks, etc. Only log them for now — don't fire events.
        key = (prefix, action)
        self.decode_misses[key] = self.decode_misses.get(key, 0) + 1
        if is_verbose_logging():
            _LOGGER.debug(
                "VIP event (not doorbell): prefix=0x%04X action=0x%04X addrs=%s (miss_count=%d)",
                prefix,
                action,
                addresses,
                self.decode_misses[key],
            )

    def _fire_event(self, event_type: str, addresses: list[str]) -> None:
        """Create and dispatch a PushEvent, deduplicating rapid retransmissions."""
        now = time.time()
        if now - self._last_fired.get(event_type, 0.0) < self._dedup_window:
            if is_verbose_logging():
                _LOGGER.debug("VIP: suppressing duplicate %s event", event_type)
            return
        self._last_fired[event_type] = now
        if is_verbose_logging():
            _LOGGER.info("VIP: firing %s event (addrs=%s)", event_type, addresses)

        caller = addresses[0] if addresses else ""
        event = PushEvent(
            event_type=event_type,
            apt_address=caller,
            timestamp=now,
            raw={"source": "ctpp_vip", "addresses": addresses},
        )
        try:
            self._callback(event)
        except Exception:
            _LOGGER.exception("Error in VIP event callback")
