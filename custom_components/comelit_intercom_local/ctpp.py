"""CTPP channel helpers: shared init/handshake sequence.

All CTPP consumers (VIP listener, video session, standalone door open) use
ctpp_init_sequence() so the registration handshake is implemented exactly once.

The init message is a REGISTER request that asks the device for a lease of
REGISTRATION_LEASE seconds. The device answers with a REGISTER result, and
stops sending doorbell rings once the lease expires, even though the TCP
connection stays up. The coordinator therefore has to renew it in time.
"""

from __future__ import annotations

import logging
import struct

from .channels import Channel
from .client import IconaBridgeClient
from .const import is_verbose_logging
from .protocol import encode_call_response_ack, encode_ctpp_init

_LOGGER = logging.getLogger(__name__)

# Offset from our init timestamp to the timestamp of the ACKs that follow it.
# Both sub-counters advance: ours, because the init consumed one, and the
# device's, because the result we acknowledge did. PCAP-verified in every
# capture, e.g. init [56 b9 f0 d1] -> ACK [56 b9 f1 d2].
_VIP_ACK_TS_INCR = 0x01010000

# Lease requested by encode_ctpp_init (_CTPP_INIT_SEPARATOR, LE16 0x0E10).
REGISTRATION_LEASE = 3600

# Minimum response length: prefix(2) + timestamp(4) + action(2) = 8 bytes.
_CTPP_RESPONSE_MIN_LEN = 8

_PREFIX_CALL_INIT = 0x18C0
_PREFIX_VIP_EVENT = 0x1860

# REGISTER result: 16-byte payload that starts with message code 0x0041.
_REGISTER_RESULT_LEN = 0x0010
_REGISTER_RESULT_CODE = 0x0041
_REGISTER_RESULT_STATUS_OFFSET = 22

# How many device-initiated calls to set aside while waiting for the result.
_MAX_DEFERRED = 8


def parse_registration_result(data: bytes) -> tuple[int, int] | None:
    """Return (registration id, status) of a REGISTER result, or None.

    Status 0 means accepted. The id echoes the one in our init message, which
    is the low 16 bits of its timestamp.
    """
    if len(data) <= _REGISTER_RESULT_STATUS_OFFSET:
        return None
    prefix = struct.unpack_from("<H", data, 0)[0]
    length, code = struct.unpack_from(">HH", data, 6)
    if prefix != _PREFIX_VIP_EVENT or length != _REGISTER_RESULT_LEN or code != _REGISTER_RESULT_CODE:
        return None
    return struct.unpack_from("<H", data, 10)[0], data[_REGISTER_RESULT_STATUS_OFFSET]


async def ctpp_init_sequence(
    client: IconaBridgeClient,
    channel: Channel,
    apt_addr: str,
    apt_sub: int,
    our_addr: str,
    timestamp: int | None = None,
    response_timeout: float = 5.0,
    send_ack: bool = True,
    keep_rings: bool = False,
) -> bool | None:
    """CTPP handshake: init → drain 2 responses → optionally send ACK pair.

    The ACK pair (0x1800 + 0x1820) is required for VIP listener and video
    sessions but must NOT be sent for standalone door opens — the original
    door open flow never sent it.

    Args:
        client: the shared ICONA Bridge client.
        channel: the already-open CTPP channel.
        apt_addr: apartment address without subaddress (e.g. "SB000006").
        apt_sub: apartment subaddress integer (e.g. 1).
        our_addr: full address including subaddress (e.g. "SB0000061").
        timestamp: LE32 timestamp to embed in the init message.
        response_timeout: seconds to wait for each device response.
        send_ack: send the ACK pair after draining responses (default True).
        keep_rings: put a ring that arrives during the handshake back on the
            channel for the VIP listener, instead of consuming it.

    Returns:
        True if the device accepted the registration, False if it refused it,
        None if no result was seen.
    """
    init_payload = encode_ctpp_init(apt_addr, apt_sub, timestamp)
    await client.send_binary(channel, init_payload)

    accepted = await read_response_ctpp(client, channel, response_timeout, keep_rings=keep_rings)

    if send_ack:
        assert timestamp is not None
        ack_ts = (timestamp + _VIP_ACK_TS_INCR) & 0xFFFFFFFF
        await client.send_binary(channel, encode_call_response_ack(our_addr, apt_addr, ack_ts))
        await client.send_binary(channel, encode_call_response_ack(our_addr, apt_addr, ack_ts, prefix=0x1820))
        if is_verbose_logging():
            _LOGGER.debug(
                "CTPP ACK pair sent (init_ts=0x%08X ack_ts=0x%08X)",
                timestamp,
                ack_ts,
            )
    return accepted


async def read_response_ctpp(
    client: IconaBridgeClient,
    channel: Channel,
    response_timeout: float = 5.0,
    keep_rings: bool = False,
) -> bool | None:
    """Drain up to 2 device responses after CTPP init.

    The device typically sends [0x1800 init ACK][0x1860 REGISTER result] in
    quick succession. A ring that is in progress can arrive in between
    (PCAP-verified: only_notifications.pcap).

    Returns True/False for an accepted/refused registration, None if no
    result was among the responses.
    """
    accepted: bool | None = None
    deferred: list[bytes] = []
    drained = 0
    while drained < 2:
        resp = await client.read_response(channel, timeout=response_timeout)
        if resp and len(resp) >= _CTPP_RESPONSE_MIN_LEN:
            prefix = struct.unpack_from("<H", resp, 0)[0]
            if keep_rings and prefix == _PREFIX_CALL_INIT and len(deferred) < _MAX_DEFERRED:
                deferred.append(resp)
                continue
            drained += 1
            result = parse_registration_result(resp)
            if result is not None:
                accepted = result[1] == 0
            if is_verbose_logging():
                _LOGGER.debug(
                    "CTPP init response %d: %d bytes, prefix=0x%04X ts=0x%08X action=0x%04X",
                    drained,
                    len(resp),
                    prefix,
                    struct.unpack_from("<I", resp, 2)[0],
                    struct.unpack_from(">H", resp, 6)[0],
                )
        else:
            drained += 1
            if is_verbose_logging():
                _LOGGER.debug("CTPP init response %d: no response (timeout)", drained)

    for resp in deferred:
        channel.response_queue.put_nowait(resp)
    return accepted
