"""HDHomeRun discovery on UDP port 65001, so clients find the tuner on the local network by themselves.

Clients broadcast a discover request; each tuner answers with its device id, tuner count and URLs. Packets are
a type and a length (both big-endian), tag-length-value fields, then a CRC-32 (zlib's, little-endian).
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import socket
import zlib
from collections.abc import Callable
from dataclasses import dataclass

logger = logging.getLogger(__name__)

DISCOVER_PORT = 65001
TYPE_DISCOVER_REQUEST = 0x0002
TYPE_DISCOVER_REPLY = 0x0003
TAG_DEVICE_TYPE = 0x01
TAG_DEVICE_ID = 0x02
TAG_TUNER_COUNT = 0x10
TAG_LINEUP_URL = 0x27
TAG_BASE_URL = 0x2A
TAG_DEVICE_AUTH = 0x2B
DEVICE_TYPE_TUNER = 0x00000001
WILDCARD = 0xFFFFFFFF
# libhdhomerun only accepts device ids whose nibbles, alternately looked up here and taken as they are, XOR to 0
_CHECKSUM_LOOKUP = (0xA, 0x5, 0xF, 0x6, 0x7, 0xC, 0x1, 0xB, 0x9, 0x2, 0x8, 0xD, 0x4, 0x3, 0xE, 0x0)


def _checksum(value: int) -> int:
    checksum = 0
    for shift in range(28, -1, -4):
        nibble = (value >> shift) & 0x0F
        checksum ^= _CHECKSUM_LOOKUP[nibble] if shift % 8 == 4 else nibble
    return checksum


def valid_device_id(value: int) -> bool:
    return _checksum(value) == 0


def device_id(terminal_id: str) -> str:
    """A stable, valid HDHomeRun device id (8 hex digits) derived from the box's terminal id"""
    value = int(hashlib.sha256(terminal_id.encode()).hexdigest()[:8], 16)
    value ^= _checksum(value)  # the last nibble is taken as it is, so this makes the checksum 0
    return f'{value:08X}'


def _length(size: int) -> bytes:
    return bytes([size]) if size < 0x80 else bytes([0x80 | (size & 0x7F), size >> 7])


def encode(packet_type: int, fields: list[tuple[int, bytes]]) -> bytes:
    payload = b''.join(bytes([tag]) + _length(len(value)) + value for tag, value in fields)
    body = packet_type.to_bytes(2, 'big') + len(payload).to_bytes(2, 'big') + payload
    return body + zlib.crc32(body).to_bytes(4, 'little')


def decode(data: bytes) -> tuple[int, dict[int, bytes]] | None:
    """The type and fields of a packet, or None if it is malformed"""
    if len(data) < 8 or zlib.crc32(data[:-4]) != int.from_bytes(data[-4:], 'little'):
        return None
    packet_type = int.from_bytes(data[0:2], 'big')
    end = 4 + int.from_bytes(data[2:4], 'big')
    if end != len(data) - 4:
        return None
    fields: dict[int, bytes] = {}
    position = 4
    while position < end:
        if position + 2 > end:
            return None
        tag, size = data[position], data[position + 1]
        position += 2
        if size & 0x80:
            if position >= end:
                return None
            size = (size & 0x7F) | (data[position] << 7)
            position += 1
        if position + size > end:
            return None
        fields[tag] = data[position:position + size]
        position += size
    return packet_type, fields


@dataclass(frozen=True)
class DeviceInfo:
    device_id: str
    tuner_count: int
    base_url: str
    device_auth: str = 'fetchtv-pvr'

    def reply(self) -> bytes:
        return encode(TYPE_DISCOVER_REPLY, [
            (TAG_DEVICE_TYPE, DEVICE_TYPE_TUNER.to_bytes(4, 'big')),
            (TAG_DEVICE_ID, int(self.device_id, 16).to_bytes(4, 'big')),
            (TAG_TUNER_COUNT, bytes([min(self.tuner_count, 255)])),
            (TAG_BASE_URL, self.base_url.encode()),
            (TAG_LINEUP_URL, f'{self.base_url}/lineup.json'.encode()),
            (TAG_DEVICE_AUTH, self.device_auth.encode()),
        ])


def wants(fields: dict[int, bytes], info: DeviceInfo) -> bool:
    """Whether a discover request is looking for this device (a tuner, any device, or this id)"""
    device_type = fields.get(TAG_DEVICE_TYPE)
    if device_type is not None and int.from_bytes(device_type, 'big') not in (DEVICE_TYPE_TUNER, WILDCARD):
        return False
    wanted_id = fields.get(TAG_DEVICE_ID)
    return wanted_id is None or int.from_bytes(wanted_id, 'big') in (WILDCARD, int(info.device_id, 16))


def local_address_for(remote_host: str) -> str:
    """This host's address on the route to a client (no packet is sent)"""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect((remote_host, DISCOVER_PORT))
        return probe.getsockname()[0]


def direct_url(host: str, port: int) -> str:
    """This server's own address for media servers. Plain HTTP: HDHomeRun clients only speak HTTP to tuners."""
    return f'http://[{host}]:{port}' if ':' in host else f'http://{host}:{port}'


class DiscoveryProtocol(asyncio.DatagramProtocol):
    """Answers discover requests. info(client_host) gives the device's details, or None when it is not ready."""

    def __init__(self, info: Callable[[str], DeviceInfo | None]):
        self._info = info
        self._transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport) -> None:
        self._transport = transport

    def datagram_received(self, data: bytes, addr) -> None:
        packet = decode(data)
        if packet is None or packet[0] != TYPE_DISCOVER_REQUEST:
            return
        try:
            info = self._info(addr[0])
        except OSError as error:
            logger.debug('No reply to discovery from %s: %s', addr[0], error)
            return
        if info is not None and wants(packet[1], info) and self._transport is not None:
            logger.debug('Answering discovery from %s', addr[0])
            self._transport.sendto(info.reply(), addr)


async def start_discovery(host: str, info: Callable[[str], DeviceInfo | None], port: int = DISCOVER_PORT
                          ) -> asyncio.DatagramTransport | None:
    """Listen for discover requests; None (with a warning) if the port cannot be opened"""
    loop = asyncio.get_running_loop()
    try:
        transport, _ = await loop.create_datagram_endpoint(lambda: DiscoveryProtocol(info),
                                                           local_addr=(host, port))
    except OSError as error:
        logger.warning('HDHomeRun discovery is off: UDP port %d could not be opened (%s)', port, error)
        return None
    logger.info('Answering HDHomeRun discovery on UDP port %d', port)
    return transport
