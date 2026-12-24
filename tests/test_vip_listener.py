"""Unit tests for VipEventListener and parse_ctpp_message."""

from __future__ import annotations

import asyncio
import struct
import time
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

from custom_components.comelit_intercom_local.models import DeviceConfig, PushEvent
from custom_components.comelit_intercom_local.vip_listener import (
    ACTION_CLOSED,
    ACTION_CONNECTED,
    ACTION_DOOR_OPENED,
    ACTION_IDLE,
    ACTION_IN_ALERTING,
    ACTION_OUT_ALERTING,
    ACTION_REGISTRATION_RENEWAL,
    MIN_MSG_SIZE,
    PREFIX_ACK,
    PREFIX_CALL_INIT,
    PREFIX_CONFIRM,
    PREFIX_VIDEO_EVENT,
    PREFIX_VIP_EVENT,
    VipEventListener,
    _derive_event_ack_ts,
    parse_ctpp_message,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_ctpp_msg(
    prefix: int,
    timestamp: int,
    action: int,
    flags: int | None = None,
    addresses: list[str] | None = None,
) -> bytes:
    """Build a binary CTPP message for testing."""
    buf = bytearray()
    buf += struct.pack("<H", prefix)
    buf += struct.pack("<I", timestamp)
    buf += struct.pack(">H", action)
    if flags is not None:
        buf += struct.pack(">H", flags)
    if addresses:
        buf += b"\xff\xff\xff\xff"
        for addr in addresses:
            buf += addr.encode("ascii") + b"\x00"
    return bytes(buf)


def _make_config(apt_address: str = "SB000006", apt_subaddress: int = 1) -> DeviceConfig:
    return DeviceConfig(apt_address=apt_address, apt_subaddress=apt_subaddress)


def _make_listener(
    callback=None,
    apt_address: str = "SB000006",
    apt_subaddress: int = 1,
    init_ts: int = 0x12000000,
) -> VipEventListener:
    client = MagicMock()
    client.send_binary = AsyncMock()
    config = _make_config(apt_address, apt_subaddress)
    cb = callback or MagicMock()
    listener = VipEventListener(client, config, cb, init_ts=init_ts)
    # Attach a fake open channel so send_binary works
    listener._channel = MagicMock()
    listener._channel.response_queue = asyncio.Queue()
    return listener


# ---------------------------------------------------------------------------
# parse_ctpp_message
# ---------------------------------------------------------------------------


class TestParseCtppMessage:
    def test_returns_none_for_too_short(self):
        for n in range(MIN_MSG_SIZE):
            assert parse_ctpp_message(b"\x00" * n) is None

    def test_parses_prefix_le16(self):
        data = _make_ctpp_msg(PREFIX_VIP_EVENT, 0x12345678, 0x0001)
        msg = parse_ctpp_message(data)
        assert msg["prefix"] == PREFIX_VIP_EVENT

    def test_parses_timestamp_le32(self):
        data = _make_ctpp_msg(PREFIX_VIP_EVENT, 0xDEADBEEF, 0x0002)
        msg = parse_ctpp_message(data)
        assert msg["timestamp"] == 0xDEADBEEF

    def test_parses_action_be16(self):
        data = _make_ctpp_msg(PREFIX_VIP_EVENT, 0, ACTION_IN_ALERTING)
        msg = parse_ctpp_message(data)
        assert msg["action"] == ACTION_IN_ALERTING

    def test_no_flags_when_less_than_10_bytes(self):
        # 8 bytes exactly — no flags
        data = b"\x60\x18" + struct.pack("<I", 0) + struct.pack(">H", 0)
        assert len(data) == MIN_MSG_SIZE
        msg = parse_ctpp_message(data)
        assert "flags" not in msg

    def test_parses_flags_when_ge_10_bytes(self):
        data = _make_ctpp_msg(PREFIX_VIP_EVENT, 0, 0, flags=0xABCD)
        msg = parse_ctpp_message(data)
        assert msg["flags"] == 0xABCD

    def test_extracts_sb_addresses(self):
        data = _make_ctpp_msg(PREFIX_VIP_EVENT, 0, 0, flags=0, addresses=["SB000001", "SB000006"])
        msg = parse_ctpp_message(data)
        assert "SB000001" in msg["addresses"]
        assert "SB000006" in msg["addresses"]

    def test_no_addresses_when_none_present(self):
        data = _make_ctpp_msg(PREFIX_VIP_EVENT, 0, 0, flags=0)
        msg = parse_ctpp_message(data)
        assert msg["addresses"] == []

    def test_raw_bytes_included(self):
        data = _make_ctpp_msg(PREFIX_CALL_INIT, 42, 0)
        msg = parse_ctpp_message(data)
        assert msg["raw"] == data

    def test_minimum_size_exactly_parses(self):
        data = b"\x60\x18\x00\x00\x00\x00\x00\x01"  # 8 bytes
        msg = parse_ctpp_message(data)
        assert msg is not None
        assert msg["action"] == 1


# ---------------------------------------------------------------------------
# VipEventListener._fire_event — deduplication
# ---------------------------------------------------------------------------


class TestFireEvent:
    def test_fires_callback_with_push_event(self):
        cb = MagicMock()
        listener = _make_listener(cb)

        listener._fire_event("ring", ["SB000001"])

        cb.assert_called_once()
        event: PushEvent = cb.call_args[0][0]
        assert event.event_type == "ring"
        assert event.apt_address == "SB000001"

    def test_first_address_used_as_apt_address(self):
        cb = MagicMock()
        listener = _make_listener(cb)

        listener._fire_event("ring", ["SB000001", "SB000006"])

        event: PushEvent = cb.call_args[0][0]
        assert event.apt_address == "SB000001"

    def test_empty_addresses_gives_empty_apt_address(self):
        cb = MagicMock()
        listener = _make_listener(cb)

        listener._fire_event("ring", [])

        event: PushEvent = cb.call_args[0][0]
        assert event.apt_address == ""

    def test_duplicate_within_window_suppressed(self):
        cb = MagicMock()
        listener = _make_listener(cb)
        listener._dedup_window = 10.0

        listener._fire_event("ring", [])
        listener._fire_event("ring", [])

        cb.assert_called_once()

    def test_different_event_types_not_deduplicated(self):
        cb = MagicMock()
        listener = _make_listener(cb)

        listener._fire_event("ring", [])
        listener._fire_event("door_opened", [])

        assert cb.call_count == 2

    def test_fires_again_after_dedup_window(self):
        cb = MagicMock()
        listener = _make_listener(cb)

        # Pre-seed the last_fired time so it appears old
        listener._last_fired["ring"] = time.time() - 20.0
        listener._dedup_window = 10.0

        listener._fire_event("ring", [])

        cb.assert_called_once()

    def test_raw_includes_addresses_and_source(self):
        cb = MagicMock()
        listener = _make_listener(cb)

        listener._fire_event("ring", ["SB000001"])

        event: PushEvent = cb.call_args[0][0]
        assert event.raw["source"] == "ctpp_vip"
        assert event.raw["addresses"] == ["SB000001"]

    def test_callback_exception_does_not_propagate(self):
        cb = MagicMock(side_effect=RuntimeError("boom"))
        listener = _make_listener(cb)

        # Should not raise
        listener._fire_event("ring", [])


# ---------------------------------------------------------------------------
# VipEventListener._handle_vip_event
# ---------------------------------------------------------------------------


class TestHandleVipEvent:
    def _msg(self, prefix: int, action: int, addresses: list[str] | None = None) -> dict:
        return {
            "prefix": prefix,
            "timestamp": 0,
            "action": action,
            "flags": 0,
            "addresses": addresses or [],
        }

    def test_call_init_fires_doorbell_ring(self):
        cb = MagicMock()
        listener = _make_listener(cb)

        listener._handle_vip_event(self._msg(PREFIX_CALL_INIT, 0))

        cb.assert_called_once()
        assert cb.call_args[0][0].event_type == "ring"

    def test_vip_event_in_alerting_fires_doorbell_ring(self):
        cb = MagicMock()
        listener = _make_listener(cb)

        listener._handle_vip_event(self._msg(PREFIX_VIP_EVENT, ACTION_IN_ALERTING))

        cb.assert_called_once()
        assert cb.call_args[0][0].event_type == "ring"

    def test_vip_event_door_opened_fires_door_opened(self):
        cb = MagicMock()
        listener = _make_listener(cb)

        listener._handle_vip_event(self._msg(PREFIX_VIP_EVENT, ACTION_DOOR_OPENED))

        cb.assert_called_once()
        assert cb.call_args[0][0].event_type == "door_opened"

    def test_vip_event_connected_does_not_fire(self):
        cb = MagicMock()
        listener = _make_listener(cb)

        listener._handle_vip_event(self._msg(PREFIX_VIP_EVENT, ACTION_CONNECTED))

        cb.assert_not_called()

    def test_vip_event_closed_does_not_fire(self):
        cb = MagicMock()
        listener = _make_listener(cb)

        listener._handle_vip_event(self._msg(PREFIX_VIP_EVENT, ACTION_CLOSED))

        cb.assert_not_called()

    def test_vip_event_idle_does_not_fire(self):
        cb = MagicMock()
        listener = _make_listener(cb)

        listener._handle_vip_event(self._msg(PREFIX_VIP_EVENT, ACTION_IDLE))

        cb.assert_not_called()

    def test_vip_event_out_alerting_does_not_fire(self):
        cb = MagicMock()
        listener = _make_listener(cb)

        listener._handle_vip_event(self._msg(PREFIX_VIP_EVENT, ACTION_OUT_ALERTING))

        cb.assert_not_called()

    def test_vip_event_zero_action_does_not_fire(self):
        cb = MagicMock()
        listener = _make_listener(cb)

        listener._handle_vip_event(self._msg(PREFIX_VIP_EVENT, 0))

        cb.assert_not_called()

    def test_idle_keepalive_does_not_fire_missed_call(self):
        """0x1840/0x0000 is an idle keepalive, sent ~20 s into a ring."""
        cb = MagicMock()
        listener = _make_listener(cb)

        listener._handle_vip_event(self._msg(PREFIX_VIDEO_EVENT, 0x0000))

        cb.assert_not_called()

    def test_prefix_event_with_nonzero_action_does_not_fire(self):
        """0x1840 events with non-zero action are call-related internals, not user-visible."""
        cb = MagicMock()
        listener = _make_listener(cb)

        listener._handle_vip_event(self._msg(PREFIX_VIDEO_EVENT, 0x0001))

        cb.assert_not_called()

    def test_ack_prefix_does_not_fire(self):
        cb = MagicMock()
        listener = _make_listener(cb)

        listener._handle_vip_event(self._msg(PREFIX_ACK, 0x0001))

        cb.assert_not_called()


# ---------------------------------------------------------------------------
# VipEventListener._process_message
# ---------------------------------------------------------------------------


class TestProcessMessage:
    @pytest.mark.asyncio
    async def test_too_short_message_ignored(self):
        cb = MagicMock()
        listener = _make_listener(cb)

        await listener._process_message(b"\x60\x18")  # only 2 bytes

        cb.assert_not_called()

    @pytest.mark.asyncio
    async def test_registration_renewal_sends_ack_pair_not_event(self):
        cb = MagicMock()
        listener = _make_listener(cb)

        data = _make_ctpp_msg(PREFIX_VIP_EVENT, 0x12345678, ACTION_REGISTRATION_RENEWAL, flags=0)
        await listener._process_message(data)

        # No user-visible event
        cb.assert_not_called()
        # send_binary called twice (ACK + CONFIRM)
        assert listener._client.send_binary.await_count == 2

    @pytest.mark.asyncio
    async def test_door_opened_fires_event_without_ack(self):
        cb = MagicMock()
        listener = _make_listener(cb)

        # Real door open: caller is an entrance address, NOT the apartment
        data = _make_ctpp_msg(
            PREFIX_VIP_EVENT,
            0x12345678,
            ACTION_DOOR_OPENED,
            flags=0,
            addresses=["SB100001", "SB0000061"],
        )
        await listener._process_message(data)

        # Event fired
        cb.assert_called_once()
        assert cb.call_args[0][0].event_type == "door_opened"
        # No ACK is sent — door_opened does not require one; the device
        # retransmits briefly and stops on its own, and any ACK we send
        # for this event gets rejected.
        listener._client.send_binary.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_door_opened_apartment_internal_does_not_fire(self):
        """0x1860/0x0003 with apt_address as caller is an FSM transition
        after a missed/abandoned ring, not a real door open.

        Real door opens carry an entrance address (e.g. SB100001) as caller.
        Apartment-internal transitions carry the apartment's own bare
        address (e.g. SB000006). Without this filter, missed doorbells
        would falsely fire door_opened ~10s after the ring.
        """
        cb = MagicMock()
        listener = _make_listener(cb, apt_address="SB000006")

        # Apartment-internal: caller is the apartment's bare address
        data = _make_ctpp_msg(
            PREFIX_VIP_EVENT,
            0x12345678,
            ACTION_DOOR_OPENED,
            flags=0,
            addresses=["SB000006", "SB0000061"],
        )
        await listener._process_message(data)

        cb.assert_not_called()
        listener._client.send_binary.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_call_init_fires_doorbell_ring(self):
        cb = MagicMock()
        listener = _make_listener(cb)

        data = _make_ctpp_msg(PREFIX_CALL_INIT, 0xABCD, 0, flags=0)
        await listener._process_message(data)

        cb.assert_called_once()
        assert cb.call_args[0][0].event_type == "ring"

    @pytest.mark.asyncio
    async def test_in_alerting_fires_doorbell_ring(self):
        cb = MagicMock()
        listener = _make_listener(cb)

        data = _make_ctpp_msg(PREFIX_VIP_EVENT, 0, ACTION_IN_ALERTING, flags=0)
        await listener._process_message(data)

        cb.assert_called_once()
        assert cb.call_args[0][0].event_type == "ring"

    @pytest.mark.asyncio
    async def test_renewal_ack_uses_init_ts_plus_ctr_incr(self):
        """Renewal ACK timestamp must be init_ts + _VIP_ACK_TS_INCR (0x01010000) — PCAP-verified.

        The client derives outgoing ACK timestamps from its OWN init_ts, not
        from the device's renewal timestamp. Using the device ts causes the
        device to reject the ACK and retransmit until it gives up.
        """
        cb = MagicMock()
        init_ts = 0x12000000
        listener = _make_listener(cb, init_ts=init_ts)

        # Device renewal timestamp is completely different — listener must ignore it
        device_ts = 0xE869C888
        data = _make_ctpp_msg(PREFIX_VIP_EVENT, device_ts, ACTION_REGISTRATION_RENEWAL, flags=0)

        sent_payloads: list[bytes] = []

        async def capture_send(channel, payload):
            sent_payloads.append(payload)

        listener._client.send_binary = AsyncMock(side_effect=capture_send)
        await listener._process_message(data)

        assert len(sent_payloads) == 2
        expected_ts = (init_ts + 0x01010000) & 0xFFFFFFFF
        for payload in sent_payloads:
            actual_ts = struct.unpack_from("<I", payload, 2)[0]
            assert actual_ts == expected_ts

    @pytest.mark.asyncio
    async def test_send_ack_failure_does_not_raise(self):
        """ACK send failure is logged but must not propagate."""
        cb = MagicMock()
        listener = _make_listener(cb)
        listener._client.send_binary = AsyncMock(side_effect=OSError("network error"))

        data = _make_ctpp_msg(PREFIX_VIP_EVENT, 0, ACTION_DOOR_OPENED, flags=0)
        # Must not raise
        await listener._process_message(data)


# ---------------------------------------------------------------------------
# VipEventListener.stop
# ---------------------------------------------------------------------------


class TestVipListenerStop:
    @pytest.mark.asyncio
    async def test_stop_cancels_task(self):
        listener = _make_listener()
        listener._running = True

        # Plant a long-running task
        async def _forever():
            await asyncio.sleep(9999)

        listener._task = asyncio.create_task(_forever())
        await listener.stop()

        assert listener._task is None
        assert listener._running is False

    @pytest.mark.asyncio
    async def test_stop_safe_when_no_task(self):
        listener = _make_listener()
        listener._running = False
        listener._task = None
        await listener.stop()  # must not raise


# ---------------------------------------------------------------------------
# VipEventListener._listen_loop
# ---------------------------------------------------------------------------


class TestListenLoop:
    @pytest.mark.asyncio
    async def test_listen_loop_dispatches_message(self):
        cb = MagicMock()
        listener = _make_listener(cb)
        listener._running = True

        def _stop_after_one(_event):
            listener._running = False

        cb.side_effect = _stop_after_one

        data = _make_ctpp_msg(PREFIX_VIP_EVENT, 0, ACTION_IN_ALERTING, flags=0)

        await listener._channel.response_queue.put(data)
        await listener._listen_loop()

        cb.assert_called_once()
        assert cb.call_args[0][0].event_type == "ring"


# ---------------------------------------------------------------------------
# VipEventListener.decode_misses — Phase 1a observability
# ---------------------------------------------------------------------------


class TestDecodeMisses:
    @pytest.mark.asyncio
    async def test_unknown_vip_action_increments_decode_miss(self):
        """Unknown action code in VIP event increments decode_misses counter."""
        listener = _make_listener()

        data = _make_ctpp_msg(PREFIX_VIP_EVENT, 0x12345678, 0xFFFF, flags=0)
        await listener._process_message(data)

        assert listener.decode_misses.get((PREFIX_VIP_EVENT, 0xFFFF), 0) == 1

    @pytest.mark.asyncio
    async def test_video_event_increments_decode_miss(self):
        """0x1840 events (call-related internals) are counted as decode misses."""
        listener = _make_listener()

        data = _make_ctpp_msg(PREFIX_VIDEO_EVENT, 0, 0x0099, flags=0)
        await listener._process_message(data)

        assert listener.decode_misses.get((PREFIX_VIDEO_EVENT, 0x0099), 0) == 1

    @pytest.mark.asyncio
    async def test_decode_miss_counter_accumulates(self):
        """Repeated unknown events accumulate in the counter."""
        listener = _make_listener()

        data = _make_ctpp_msg(PREFIX_VIP_EVENT, 0, 0xAAAA, flags=0)
        await listener._process_message(data)
        await listener._process_message(data)

        assert listener.decode_misses.get((PREFIX_VIP_EVENT, 0xAAAA), 0) == 2

    @pytest.mark.asyncio
    async def test_known_events_do_not_increment_decode_miss(self):
        """Known handled events (doorbell ring, door opened) don't count as misses."""
        cb = MagicMock()
        listener = _make_listener(cb)

        data = _make_ctpp_msg(PREFIX_CALL_INIT, 0xABCD, 0, flags=0)
        await listener._process_message(data)

        assert not listener.decode_misses


# ---------------------------------------------------------------------------
# VipEventListener._listen_loop supervisor — Phase 1b
# ---------------------------------------------------------------------------


class TestListenLoopSupervisor:
    @pytest.mark.asyncio
    async def test_restarts_after_single_exception(self):
        """One-shot exception in the read loop restarts it and increments restart_count."""
        cb = MagicMock()
        listener = _make_listener(cb)
        listener._running = True
        call_count = 0

        async def failing_process(data):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise RuntimeError("transient")
            listener._running = False

        listener._process_message = failing_process

        data = _make_ctpp_msg(PREFIX_VIP_EVENT, 0, ACTION_IN_ALERTING, flags=0)
        await listener._channel.response_queue.put(data)
        await listener._channel.response_queue.put(data)

        async def mock_sleep(t):
            pass  # no-op, but _running=False set in failing_process on next call

        with patch("asyncio.sleep", side_effect=mock_sleep):
            await listener._listen_loop()

        assert listener.restart_count == 1

    @pytest.mark.asyncio
    async def test_escalates_after_too_many_restarts(self):
        """More than 5 restarts in 60 s re-raises so the coordinator can reconnect."""
        listener = _make_listener()
        listener._running = True

        async def always_fail(data):
            raise RuntimeError("persistent")

        listener._process_message = always_fail

        data = _make_ctpp_msg(PREFIX_VIP_EVENT, 0, 0, flags=0)
        for _ in range(10):
            await listener._channel.response_queue.put(data)

        with patch("asyncio.sleep", new_callable=AsyncMock):
            with pytest.raises(RuntimeError, match="persistent"):
                await listener._listen_loop()

        assert listener.restart_count > 5

    @pytest.mark.asyncio
    async def test_cancelled_error_propagates_without_restart(self):
        """CancelledError is not treated as a loop crash — it propagates directly."""
        listener = _make_listener()
        listener._running = True

        async def cancel_on_get():
            raise asyncio.CancelledError()

        listener._channel.response_queue.get = cancel_on_get

        with pytest.raises(asyncio.CancelledError):
            await listener._listen_loop()

        assert listener.restart_count == 0


# ---------------------------------------------------------------------------
# Event ACK timestamp derivation
# ---------------------------------------------------------------------------


class TestDeriveEventAckTs:
    """Pinned dev-event → phone-ACK pairs from a clean wire trace."""

    @pytest.mark.parametrize(
        "dev_bytes, ack_bytes",
        [
            (b"\x64\x00\xd8\x6a", b"\xe4\x00\x6a\xd9"),  # call-init 0x18C0/0x0029
            (b"\xd6\xb9\xd1\xf1", b"\x56\xb9\xf1\xd2"),  # renewal 0x1860/0x0010
            (b"\x64\x00\xd9\x6a", b"\xe4\x00\x6a\xda"),  # video event 0x1840/0x0008
            (b"\x64\x00\xd9\x6b", b"\xe4\x00\x6b\xda"),  # device ACK
        ],
    )
    def test_pinned_pairs(self, dev_bytes, ack_bytes):
        dev_ts = int.from_bytes(dev_bytes, "little")
        expected = int.from_bytes(ack_bytes, "little")
        assert _derive_event_ack_ts(dev_ts) == expected

    def test_byte2_plus_1_wraps_at_ff(self):
        dev_ts = int.from_bytes(b"\x00\x00\xff\x00", "little")
        ack = _derive_event_ack_ts(dev_ts)
        assert ack.to_bytes(4, "little") == b"\x80\x00\x00\x00"


# ---------------------------------------------------------------------------
# missed_call — RELEASE on the ring's own connection
# ---------------------------------------------------------------------------


class TestMissedCall:
    """Timestamps from only_notifications.pcap: ring [64 00 d8 6a], release [64 00 da 6f]."""

    RING_TS = int.from_bytes(bytes.fromhex("6400d86a"), "little")
    RELEASE_TS = int.from_bytes(bytes.fromhex("6400da6f"), "little")
    OTHER_TS = int.from_bytes(bytes.fromhex("6500da6f"), "little")

    def _ring(self):
        return _make_ctpp_msg(PREFIX_CALL_INIT, self.RING_TS, 0x0029, flags=1, addresses=["SB000006", "SB0000061"])

    def _release(self, ts):
        return _make_ctpp_msg(PREFIX_VIP_EVENT, ts, 0x0003, flags=0x000E, addresses=["SB000006", "SB0000061"])

    def _keepalive(self):
        return _make_ctpp_msg(PREFIX_VIDEO_EVENT, self.RING_TS, 0, addresses=["SB000006", "SB0000061"])

    @pytest.mark.asyncio
    async def test_ring_keepalive_release(self):
        """Only the release ends the ring; the keepalive is ACKed but silent."""
        cb = MagicMock()
        listener = _make_listener(cb)

        await listener._process_message(self._ring())
        await listener._process_message(self._keepalive())
        assert [c.args[0].event_type for c in cb.call_args_list] == ["ring"]
        assert listener._client.send_binary.await_count == 2

        await listener._process_message(self._release(self.RELEASE_TS))
        assert [c.args[0].event_type for c in cb.call_args_list] == ["ring", "missed_call"]

    @pytest.mark.asyncio
    async def test_resent_release_fires_once(self):
        cb = MagicMock()
        listener = _make_listener(cb)
        listener._dedup_window = 0.0

        await listener._process_message(self._ring())
        for _ in range(3):
            await listener._process_message(self._release(self.RELEASE_TS))

        assert [c.args[0].event_type for c in cb.call_args_list] == ["ring", "missed_call"]

    @pytest.mark.asyncio
    async def test_release_of_another_call_is_ignored(self):
        cb = MagicMock()
        listener = _make_listener(cb)

        await listener._process_message(self._ring())
        await listener._process_message(self._release(self.OTHER_TS))

        assert [c.args[0].event_type for c in cb.call_args_list] == ["ring"]


# ---------------------------------------------------------------------------
# renew_registration
# ---------------------------------------------------------------------------


class TestRenewRegistration:
    """Runs the real listen loop against a device that answers the REGISTER."""

    @staticmethod
    def _answer(init: bytes, status: int = 0, reg_id: bytes | None = None) -> bytes:
        ts = bytes([init[2] ^ 0x80, init[3], init[5], (init[4] + 1) & 0xFF])
        return (
            b"\x60\x18"
            + ts
            + b"\x00\x10\x00\x41"
            + (reg_id or init[10:12])
            + b"SB0000061\x00"
            + bytes([status, 0])
            + b"\xff\xff\xff\xffSB000006\x00SB0000061\x00\x00"
        )

    async def _renew(self, make_answer, timeout=2.0):
        listener = _make_listener(init_ts=0x12000000)
        listener._client.get_channel = MagicMock(return_value=listener._channel)
        sent: list[bytes] = []

        async def send(_channel, payload):
            sent.append(payload)
            if payload[:2] == b"\xc0\x18" and (answer := make_answer(payload)):
                listener._channel.response_queue.put_nowait(answer)

        listener._client.send_binary = AsyncMock(side_effect=send)
        await listener.start()
        try:
            return listener, sent, await listener.renew_registration(timeout)
        finally:
            await listener.stop()

    @pytest.mark.asyncio
    async def test_accepted_and_acknowledged(self):
        listener, sent, accepted = await self._renew(self._answer)

        assert accepted is True
        init, ack, confirm = sent
        new_ts = struct.unpack_from("<I", init, 2)[0]
        assert new_ts == listener.init_ts != 0x12000000
        assert (ack[:2], confirm[:2]) == (b"\x00\x18", b"\x20\x18")
        for payload in (ack, confirm):
            assert struct.unpack_from("<I", payload, 2)[0] == (new_ts + 0x01010000) & 0xFFFFFFFF
        # Also equal to the ACK derived from the device's own message.
        dev_ts = struct.unpack_from("<I", self._answer(init), 2)[0]
        assert struct.unpack_from("<I", ack, 2)[0] == _derive_event_ack_ts(dev_ts)

    @pytest.mark.asyncio
    async def test_refused(self):
        _, _, accepted = await self._renew(lambda init: self._answer(init, status=3))
        assert accepted is False

    @pytest.mark.asyncio
    async def test_no_answer(self):
        _, _, accepted = await self._renew(lambda init: None, timeout=0.05)
        assert accepted is None

    @pytest.mark.asyncio
    async def test_result_of_another_registration_is_not_ours(self):
        def answer(init):
            return self._answer(init, reg_id=bytes([init[10] ^ 1, init[11]]))

        _, _, accepted = await self._renew(answer, timeout=0.05)
        assert accepted is None
