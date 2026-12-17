import asyncio
import socket
import unittest
from types import SimpleNamespace

from fetchtv_pvr import __main__ as entry
from fetchtv_pvr import discovery
from fetchtv_pvr.config import Settings
from fetchtv_pvr.discovery import (TAG_BASE_URL, TAG_DEVICE_ID, TAG_DEVICE_TYPE, TAG_LINEUP_URL, TAG_TUNER_COUNT,
                                   TYPE_DISCOVER_REPLY, TYPE_DISCOVER_REQUEST, WILDCARD, DeviceInfo, decode, encode)
from tests.fakes import TERMINAL_ID

INFO = DeviceInfo(discovery.device_id(TERMINAL_ID), 2, 'http://192.0.2.10:5004')


def tuner_request(device_id=WILDCARD) -> bytes:
    return encode(TYPE_DISCOVER_REQUEST, [(TAG_DEVICE_TYPE, (1).to_bytes(4, 'big')),
                                          (TAG_DEVICE_ID, device_id.to_bytes(4, 'big'))])


class DeviceIdTests(unittest.TestCase):
    def test_stable_and_valid(self):
        first = discovery.device_id(TERMINAL_ID)
        self.assertEqual(first, discovery.device_id(TERMINAL_ID))
        self.assertRegex(first, r'^[0-9A-F]{8}$')
        for terminal in (TERMINAL_ID, 'other', '12|00:11:22:33:44:55', ''):
            self.assertTrue(discovery.valid_device_id(int(discovery.device_id(terminal), 16)))

    def test_checksum(self):
        valid = int(discovery.device_id(TERMINAL_ID), 16)
        self.assertFalse(discovery.valid_device_id(valid ^ 1))  # any change to the last digit breaks it
        self.assertFalse(discovery.valid_device_id(0x12345678))
        self.assertTrue(discovery.valid_device_id(0x12345674))  # the same with the last digit fixed


class PacketTests(unittest.TestCase):
    def test_reply_round_trip(self):
        packet_type, fields = decode(INFO.reply())
        self.assertEqual(packet_type, TYPE_DISCOVER_REPLY)
        self.assertEqual(int.from_bytes(fields[TAG_DEVICE_ID], 'big'), int(INFO.device_id, 16))
        self.assertEqual(fields[TAG_TUNER_COUNT], b'\x02')
        self.assertEqual(fields[TAG_BASE_URL], b'http://192.0.2.10:5004')
        self.assertEqual(fields[TAG_LINEUP_URL], b'http://192.0.2.10:5004/lineup.json')

    def test_long_field(self):
        value = b'x' * 300  # lengths over 127 take two bytes
        self.assertEqual(decode(encode(7, [(0x2A, value)]))[1][0x2A], value)

    def test_malformed(self):
        good = INFO.reply()
        self.assertIsNone(decode(good[:-1] + bytes([good[-1] ^ 1])))  # bad CRC
        self.assertIsNone(decode(b'\x00\x02'))
        for body in (b'\x00\x02\x00\x05\x01\x04\x00',  # length longer than the packet
                     b'\x00\x02\x00\x01\x01',  # a tag without a length
                     b'\x00\x02\x00\x02\x01\x85',  # a two-byte length cut short
                     b'\x00\x02\x00\x02\x01\x04'):  # a value cut short
            self.assertIsNone(decode(body + discovery.zlib.crc32(body).to_bytes(4, 'little')), body)

    def test_wants(self):
        fields = decode(tuner_request())[1]
        self.assertTrue(discovery.wants(fields, INFO))
        self.assertTrue(discovery.wants({}, INFO))
        self.assertTrue(discovery.wants(decode(tuner_request(int(INFO.device_id, 16)))[1], INFO))
        self.assertFalse(discovery.wants(decode(tuner_request(0x12345678))[1], INFO))
        storage = encode(TYPE_DISCOVER_REQUEST, [(TAG_DEVICE_TYPE, (5).to_bytes(4, 'big'))])
        self.assertFalse(discovery.wants(decode(storage)[1], INFO))


class ProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.info = INFO
        self.transport = await discovery.start_discovery('127.0.0.1', lambda _host: self.info, port=0)
        self.port = self.transport.get_extra_info('sockname')[1]
        self.client = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.client.setblocking(False)
        self.client.bind(('127.0.0.1', 0))

    async def asyncTearDown(self):
        self.client.close()
        self.transport.close()

    async def exchange(self, data: bytes) -> bytes | None:
        loop = asyncio.get_running_loop()
        await loop.sock_sendto(self.client, data, ('127.0.0.1', self.port))
        try:
            return await asyncio.wait_for(loop.sock_recv(self.client, 2048), 0.3)
        except TimeoutError:
            return None

    async def test_answers_a_tuner_request(self):
        reply = await self.exchange(tuner_request())
        self.assertEqual(decode(reply)[1][TAG_BASE_URL], b'http://192.0.2.10:5004')

    async def test_ignores_other_packets(self):
        self.assertIsNone(await self.exchange(INFO.reply()))  # a reply, not a request
        self.assertIsNone(await self.exchange(b'junk'))
        self.assertIsNone(await self.exchange(tuner_request(0x12345678)))  # another device

    async def test_no_reply_when_not_ready(self):
        self.info = None
        self.assertIsNone(await self.exchange(tuner_request()))

    async def test_no_reply_when_the_address_is_unknown(self):
        def fail(_host):
            raise OSError('no route')
        protocol = discovery.DiscoveryProtocol(fail)
        sent = []
        protocol.connection_made(SimpleNamespace(sendto=lambda data, addr: sent.append(addr)))
        protocol.datagram_received(tuner_request(), ('10.0.0.9', 65001))
        self.assertEqual(sent, [])

    async def test_port_in_use(self):
        with self.assertLogs('fetchtv_pvr.discovery', 'WARNING'):
            self.assertIsNone(await discovery.start_discovery('127.0.0.1', lambda _host: INFO, port=self.port))


class DiscoveryInfoTests(unittest.TestCase):
    def test_base_url_from_the_route_or_settings(self):
        fetch = SimpleNamespace(box=SimpleNamespace(terminal_id=TERMINAL_ID))
        settings = Settings.from_env({'ACTIVATION_CODE': 'c', 'PIN': 'p', 'PORT': '5004'})
        info = entry.discovery_info(settings, fetch)('127.0.0.1')
        self.assertEqual((info.base_url, info.tuner_count), ('http://127.0.0.1:5004', 2))
        configured = Settings.from_env({'ACTIVATION_CODE': 'c', 'PIN': 'p', 'BASE_URL': 'http://tv:5004'})
        self.assertEqual(entry.discovery_info(configured, fetch)('127.0.0.1').base_url, 'http://tv:5004')
        self.assertEqual(discovery.local_address_for('127.0.0.1'), '127.0.0.1')


if __name__ == '__main__':
    unittest.main()
