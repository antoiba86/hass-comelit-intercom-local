"""Doorbell rings over a real TCP connection to a device whose lease expires.

The real intercom keeps the connection open when the registration lease ends
and just stops sending rings. This device does the same, with a short lease.
"""

from __future__ import annotations

import asyncio
import struct
import time
from unittest.mock import patch

import pytest

from custom_components.comelit_intercom_local import coordinator as coordinator_mod
from custom_components.comelit_intercom_local.client import IconaBridgeClient
from custom_components.comelit_intercom_local.models import DeviceConfig
from custom_components.comelit_intercom_local.vip_listener import _derive_event_ack_ts

from .test_coordinator import _make_coordinator
from .test_video_flow_integration import FakeComelitDevice, _pkt

LEASE = 0.6
_ADDRS = b"\xff\xff\xff\xffSB000006\x00SB0000061\x00\x00"


class LeaseDevice(FakeComelitDevice):
    """Answers REGISTER like the real device and honours its lease."""

    def __init__(self) -> None:
        super().__init__()
        self.lease_end = 0.0
        self.registrations = 0
        self.expected_ack: bytes | None = None
        self.good_acks = 0
        self.bad_acks = 0
        self._ring_conn = 0

    async def _on_binary(self, req_id: int, body: bytes) -> None:
        if self._ch.get(req_id) != "CTPP":
            return
        prefix, ts = struct.unpack_from("<HI", body, 0)
        if prefix == 0x18C0 and body[8:10] == b"\x00\x40":
            assert struct.unpack_from("<H", body, 22)[0] == 3600  # lease we ask for
            self.registrations += 1
            self.lease_end = time.monotonic() + LEASE
            dev_ts = bytes([body[2] ^ 0x80, body[3], body[5], (body[4] + 1) & 0xFF])
            self.expected_ack = struct.pack("<I", _derive_event_ack_ts(int.from_bytes(dev_ts, "little")))
            self._write(_pkt(b"\x00\x18" + dev_ts + b"\x00\x00" + _ADDRS, req_id))
            result = b"\x00\x10\x00\x41" + body[10:12] + b"SB0000061\x00\x00\x00"
            self._write(_pkt(b"\x60\x18" + dev_ts + result + _ADDRS, req_id))
        elif prefix in (0x1800, 0x1820) and ts & 0xFFFF == struct.unpack("<H", self.expected_ack[:2])[0]:
            if body[2:6] == self.expected_ack:
                self.good_acks += 1
            else:
                self.bad_acks += 1

    async def ring(self) -> bool:
        """Press the doorbell. Returns False if nobody is registered."""
        if time.monotonic() > self.lease_end:
            return False
        self._ring_conn += 1
        ts = struct.pack("<H", 0x4000 + self._ring_conn) + b"\x10\x20"
        self._write(_pkt(b"\xc0\x18" + ts + b"\x00\x29\x00\x01" + _ADDRS, self._ctpp_id))
        await self._flush()
        return True


@pytest.fixture
async def setup():
    device = LeaseDevice()
    await device.start()
    client = IconaBridgeClient(device.host, device.port)
    await client.connect()
    coord = _make_coordinator()
    coord._client = client
    coord._config = DeviceConfig(apt_address="SB000006", apt_subaddress=1, caller_address="SB100001")
    events: list[str] = []
    coord.add_push_callback(lambda event: events.append(event.event_type))
    with (
        patch.object(coordinator_mod, "REGISTRATION_RENEW_AFTER", LEASE * 0.6),
        patch.object(coordinator_mod, "REGISTRATION_GIVE_UP_AFTER", LEASE * 0.9),
    ):
        await coord._open_ctpp_channels(client, coord._config)
        await coord._ensure_vip_listener()
        yield device, coord, events
    await coord._vip_listener.stop()
    await client.disconnect()
    await device.stop()


@pytest.mark.enable_socket
async def test_ring_is_lost_without_renewal(setup):
    """What users saw: connection up, sensor on, no ring."""
    device, coord, events = setup
    assert await device.ring()
    await asyncio.sleep(0.05)
    assert events == ["ring"]

    await asyncio.sleep(LEASE)
    assert coord._client.connected
    assert coord.vip_listener_active
    assert not await device.ring()


@pytest.mark.enable_socket
async def test_ring_arrives_long_after_the_first_lease(setup):
    device, coord, events = setup
    end = time.monotonic() + LEASE * 4
    while time.monotonic() < end:
        await asyncio.sleep(0.05)
        await coord._renew_registration_if_due()

    assert device.registrations >= 4
    assert await device.ring()
    await asyncio.sleep(0.05)
    assert events == ["ring"]
    # Every result was acknowledged with the pair, using the app's counters.
    assert (device.good_acks, device.bad_acks) == (device.registrations * 2, 0)
