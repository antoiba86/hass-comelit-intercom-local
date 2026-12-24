"""Unit tests for ctpp_init_sequence — no device needed."""

from __future__ import annotations

import struct
import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.comelit_intercom_local.ctpp import (
    _VIP_ACK_TS_INCR,
    ctpp_init_sequence,
    parse_registration_result,
)


def _make_client(responses: list) -> MagicMock:
    """Return a mock client whose read_response yields items from *responses*."""
    client = MagicMock()
    client.send_binary = AsyncMock()
    client.read_response = AsyncMock(side_effect=responses)
    return client


class TestVipAckTsIncr:
    def test_value(self):
        assert _VIP_ACK_TS_INCR == 0x01010000

    def test_matches_captured_app_registration(self):
        """only_notifications.pcap: init [56 b9 f0 d1] is ACKed with [56 b9 f1 d2]."""
        init_ts = int.from_bytes(bytes.fromhex("56b9f0d1"), "little")
        ack_ts = (init_ts + _VIP_ACK_TS_INCR) & 0xFFFFFFFF
        assert ack_ts.to_bytes(4, "little") == bytes.fromhex("56b9f1d2")


class TestCtppInitSequence:
    @pytest.mark.asyncio
    async def test_sends_ctpp_init(self):
        """ctpp_init_sequence must send encode_ctpp_init as the first binary message."""
        client = _make_client([b"\x00\x18" + b"\x00" * 6, None])
        channel = MagicMock()

        with pytest.MonkeyPatch().context() as mp:
            from custom_components.comelit_intercom_local import ctpp as ctpp_mod

            sent = []
            client.send_binary = AsyncMock(side_effect=lambda ch, data: sent.append(data))
            await ctpp_init_sequence(client, channel, "SB000006", 1, "SB0000061", 0x12345678)

        assert len(sent) >= 1

    @pytest.mark.asyncio
    async def test_reads_two_responses(self):
        """ctpp_init_sequence must call read_response exactly twice for the device init responses."""
        resp1 = b"\x00\x18" + struct.pack("<I", 0) + struct.pack(">H", 0)
        resp2 = b"\x20\x18" + struct.pack("<I", 0) + struct.pack(">H", 0)
        client = _make_client([resp1, resp2])
        channel = MagicMock()

        await ctpp_init_sequence(client, channel, "SB000006", 1, "SB0000061", 0x10000000)

        assert client.read_response.await_count == 2

    @pytest.mark.asyncio
    async def test_sends_ack_pair_after_responses(self):
        """After draining 2 responses, two ACK messages (0x1800 and 0x1820) must be sent."""
        resp = b"\x00\x18" + struct.pack("<I", 0) + struct.pack(">H", 0)
        client = _make_client([resp, resp])
        channel = MagicMock()

        sent: list[bytes] = []
        client.send_binary = AsyncMock(side_effect=lambda ch, data: sent.append(data))

        await ctpp_init_sequence(client, channel, "SB000006", 1, "SB0000061", 0x10000000)

        # 1 init + 2 ACKs = 3 total sends
        assert len(sent) == 3
        # Last two must start with 0x1800 and 0x1820
        prefixes = [struct.unpack_from("<H", s, 0)[0] for s in sent[-2:]]
        assert 0x1800 in prefixes
        assert 0x1820 in prefixes

    @pytest.mark.asyncio
    async def test_ack_timestamp_is_init_ts_plus_ctr_incr(self):
        """ACK timestamp must be (init_ts + _VIP_ACK_TS_INCR) & 0xFFFFFFFF."""
        init_ts = 0x12000000
        resp = b"\x00\x18" + struct.pack("<I", 0) + struct.pack(">H", 0)
        client = _make_client([resp, resp])
        channel = MagicMock()

        sent: list[bytes] = []
        client.send_binary = AsyncMock(side_effect=lambda ch, data: sent.append(data))

        await ctpp_init_sequence(client, channel, "SB000006", 1, "SB0000061", init_ts)

        expected_ts = (init_ts + _VIP_ACK_TS_INCR) & 0xFFFFFFFF
        # The ACK messages are encode_call_response_ack; check LE32 at offset 2
        for ack in sent[-2:]:
            actual_ts = struct.unpack_from("<I", ack, 2)[0]
            assert actual_ts == expected_ts

    @pytest.mark.asyncio
    async def test_timeout_on_no_response_is_handled(self):
        """If read_response returns None (timeout), sequence continues without raising."""
        client = _make_client([None, None])
        channel = MagicMock()

        # Must not raise
        await ctpp_init_sequence(
            client,
            channel,
            "SB000006",
            1,
            "SB0000061",
            0x10000000,
            response_timeout=0.1,
        )

    @pytest.mark.asyncio
    async def test_ack_ts_wraps_at_32_bits(self):
        """Timestamp addition must wrap at 32 bits."""
        init_ts = 0xFFFF0000
        resp = b"\x00\x18" + struct.pack("<I", 0) + struct.pack(">H", 0)
        client = _make_client([resp, resp])
        channel = MagicMock()

        sent: list[bytes] = []
        client.send_binary = AsyncMock(side_effect=lambda ch, data: sent.append(data))

        await ctpp_init_sequence(client, channel, "SB000006", 1, "SB0000061", init_ts)

        expected_ts = (init_ts + _VIP_ACK_TS_INCR) & 0xFFFFFFFF
        for ack in sent[-2:]:
            actual_ts = struct.unpack_from("<I", ack, 2)[0]
            assert actual_ts == expected_ts

    @pytest.mark.asyncio
    async def test_send_ack_false_omits_ack_pair(self):
        """send_ack=False must send only the init message — no ACK pair."""
        client = _make_client([None, None])
        channel = MagicMock()

        sent: list[bytes] = []
        client.send_binary = AsyncMock(side_effect=lambda ch, data: sent.append(data))

        await ctpp_init_sequence(
            client,
            channel,
            "SB000006",
            1,
            "SB0000061",
            0x10000000,
            send_ack=False,
        )

        assert len(sent) == 1

    @pytest.mark.asyncio
    async def test_send_ack_false_still_reads_responses(self):
        """send_ack=False must still drain the two device responses."""
        client = _make_client([None, None])
        channel = MagicMock()

        await ctpp_init_sequence(
            client,
            channel,
            "SB000006",
            1,
            "SB0000061",
            0x10000000,
            send_ack=False,
        )

        assert client.read_response.await_count == 2

    @pytest.mark.asyncio
    async def test_fast_ack_uses_init_ts_not_device_ts(self):
        """When 0x1860 is seen, ACK timestamp must use init_ts + _VIP_ACK_TS_INCR (not device ts)."""
        init_ts = 0x12000000
        device_ts = 0xDEADBEEF  # deliberately different to catch wrong formula
        # 0x1860 prefix LE16 + device_ts LE32 + action BE16
        resp_1860 = struct.pack("<H", 0x1860) + struct.pack("<I", device_ts) + struct.pack(">H", 0x0010)
        client = _make_client([resp_1860, None])
        channel = MagicMock()

        sent: list[bytes] = []
        client.send_binary = AsyncMock(side_effect=lambda ch, data: sent.append(data))

        await ctpp_init_sequence(client, channel, "SB000006", 1, "SB0000061", init_ts)

        expected_ts = (init_ts + _VIP_ACK_TS_INCR) & 0xFFFFFFFF
        # ACK messages are the 2nd and 3rd sends (1st is ctpp_init)
        for ack in sent[1:3]:
            actual_ts = struct.unpack_from("<I", ack, 2)[0]
            assert actual_ts == expected_ts, (
                f"ACK ts 0x{actual_ts:08X} should be init_ts+CTR (0x{expected_ts:08X}), not device_ts-derived"
            )

    @pytest.mark.asyncio
    async def test_fast_ack_prevents_double_ack(self):
        """When 0x1860 triggers the fast ACK, no second ACK pair must be sent."""
        init_ts = 0x12000000
        device_ts = 0xDEADBEEF
        resp_1860 = struct.pack("<H", 0x1860) + struct.pack("<I", device_ts) + struct.pack(">H", 0x0010)
        client = _make_client([resp_1860, None])
        channel = MagicMock()

        sent: list[bytes] = []
        client.send_binary = AsyncMock(side_effect=lambda ch, data: sent.append(data))

        await ctpp_init_sequence(client, channel, "SB000006", 1, "SB0000061", init_ts)

        # 1 init + 2 ACKs = exactly 3; no extra ACK pair from ctpp_init_sequence
        assert len(sent) == 3


def _register_result(status: int = 0) -> bytes:
    """REGISTER result as captured in only_notifications.pcap (frame 88)."""
    return (
        bytes.fromhex("6018d6b9d1f10010004112c9")
        + b"SB0000062\x00"
        + bytes([status, 0])
        + b"\xff\xff\xff\xff"
        + b"SB000006\x00SB0000062\x00\x00"
    )


_INIT_ACK = bytes.fromhex("0018d6b9d1f10000ffffffff") + b"SB000006\x00SB0000062\x00\x00"
_RING = bytes.fromhex("c0186400d86a00290001") + b"SB100001\x00\x00SB000006\x00\x00"


class TestRegistrationResult:
    def test_parses_captured_result(self):
        data = _register_result()
        assert len(data) == 48  # same size as on the wire
        assert parse_registration_result(data) == (0xC912, 0)

    def test_parses_refusal_status(self):
        assert parse_registration_result(_register_result(status=5)) == (0xC912, 5)

    @pytest.mark.parametrize("data", [b"", _INIT_ACK, _RING, _register_result()[:22]])
    def test_other_messages_are_not_results(self, data):
        assert parse_registration_result(data) is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("responses", "expected"),
        [
            ([_INIT_ACK, _register_result()], True),
            ([_INIT_ACK, _register_result(status=1)], False),
            ([_INIT_ACK, None], None),
        ],
    )
    async def test_sequence_reports_result(self, responses, expected):
        client = _make_client(responses)
        result = await ctpp_init_sequence(client, MagicMock(), "SB000006", 2, "SB0000062", 0xD1F0B956)
        assert result is expected

    @pytest.mark.asyncio
    async def test_ring_during_handshake_is_kept(self):
        """The app capture has a ring between the init ACK and the result."""
        client = _make_client([_INIT_ACK, _RING, _register_result()])
        channel = MagicMock()
        channel.response_queue = asyncio.Queue()

        accepted = await ctpp_init_sequence(client, channel, "SB000006", 2, "SB0000062", 0xD1F0B956, keep_rings=True)

        assert accepted is True
        assert channel.response_queue.get_nowait() == _RING

    @pytest.mark.asyncio
    async def test_door_and_video_still_read_exactly_two(self):
        """Without keep_rings (door.py, video_call.py) nothing changes."""
        client = _make_client([_INIT_ACK, _RING, _register_result()])
        channel = MagicMock()
        channel.response_queue = asyncio.Queue()

        await ctpp_init_sequence(client, channel, "SB000006", 2, "SB0000062", 0xD1F0B956)

        assert client.read_response.await_count == 2
        assert channel.response_queue.empty()
