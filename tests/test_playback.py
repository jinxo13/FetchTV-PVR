import unittest

import aiohttp
from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase

from fetchtv_pvr import playback
from fetchtv_pvr.playback import BoxStream, box_range, parse_range, serve_recording, skip_bytes
from fetchtv_pvr.ts import NULL_PID, PACKET_SIZE, Pat, iter_packets, packet_pid
from tests.tsdata import MULTIPLEX_PAT, packet, pat_packet

NULL = packet(NULL_PID)
PARTIAL = 92  # the box's reported size counts a partial packet at the end that it never sends


def recording(packets=40) -> bytes:
    """A recording's data: a PAT for the whole multiplex, then numbered video packets"""
    return pat_packet(MULTIPLEX_PAT) + b''.join(packet(515, i.to_bytes(2, 'big')) for i in range(packets - 1))


def box_answer(data: bytes, start: int, block_packets: int) -> bytes:
    """What the box sends from offset start: a null packet before each block of data"""
    block = block_packets * PACKET_SIZE
    rest = data[start:]
    return b''.join(NULL + rest[i:i + block] for i in range(0, len(rest), block)) or NULL


class FakeBox:
    def __init__(self, data: bytes):
        self.data = data
        self.growing = False  # still being recorded: no size, a null packet every few packets
        self.status = 206
        self.requests: list[str | None] = []

    async def handle(self, request: web.Request) -> web.StreamResponse:
        header = request.headers.get('Range')
        self.requests.append(header)
        if self.status != 206:
            return web.Response(status=self.status)
        start = int(header[6:-1]) if header else 0
        if start % PACKET_SIZE:
            return web.Response(status=206, body=b'\x00' * 1000)  # the box garbles unaligned starts
        body = box_answer(self.data, start, 3 if self.growing else 10 ** 6)
        if not header:
            body = NULL + body  # a plain request gets one more null packet
        response = web.StreamResponse(status=206 if header else 200)
        total = playback.IN_PROGRESS_SIZE if self.growing else len(self.data) + PACKET_SIZE + PARTIAL
        if header:
            response.headers['Content-Range'] = f'bytes {start}-{total - 1}/{total}'
        if not self.growing:
            response.content_length = len(body)
        await response.prepare(request)
        for i in range(0, len(body), 1000):  # chunks that split packets
            await response.write(body[i:i + 1000])
        return response


class HelperTests(unittest.TestCase):
    def test_box_range_starts_on_a_packet(self):
        self.assertEqual(box_range(0), ({'Range': 'bytes=0-'}, 0))
        self.assertEqual(box_range(1000), ({'Range': f'bytes={5 * PACKET_SIZE}-'}, 1000 - 5 * PACKET_SIZE))
        self.assertEqual(box_range(2 * PACKET_SIZE), ({'Range': f'bytes={2 * PACKET_SIZE}-'}, 0))

    def test_skip_bytes(self):
        self.assertEqual(skip_bytes(b'abcdef', 2), (b'cdef', 0))
        self.assertEqual(skip_bytes(b'ab', 5), (b'', 3))

    def test_parse_range(self):
        self.assertEqual(parse_range('bytes=10-'), (10, None))
        self.assertEqual(parse_range(' bytes=10-20 '), (10, 20))
        for header in (None, '', 'bytes=-500', 'bytes=20-10', 'bytes=1-2,4-5', 'items=1-2'):
            self.assertIsNone(parse_range(header), header)

    def test_box_stream_drops_null_packets_and_rewrites_the_pat(self):
        data = recording(10)
        answer = box_answer(data, 0, 3)
        stream = BoxStream(service_id=709)
        out = b''.join(stream.feed(answer[i:i + 100]) for i in range(0, len(answer), 100))
        self.assertEqual(len(out), len(data))
        self.assertEqual(out[PACKET_SIZE:], data[PACKET_SIZE:])
        self.assertEqual(Pat.parse(out[:PACKET_SIZE]).programs, [(709, 263)])
        self.assertNotIn(NULL_PID, [packet_pid(p) for p in iter_packets(out)])

    def test_box_stream_without_a_service_keeps_the_pat(self):
        data = recording(4)
        self.assertEqual(BoxStream().feed(box_answer(data, 0, 2)), data)


class ServeTests(AioHTTPTestCase):
    async def get_application(self):
        self.data = recording(60)
        self.box = FakeBox(self.data)
        app = web.Application()
        app.router.add_get('/web/1.mpg', self.box.handle)
        app.router.add_get('/play', self.play)
        return app

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.http = aiohttp.ClientSession(auto_decompress=False)
        self.addAsyncCleanup(self.http.close)

    async def play(self, request):
        return await serve_recording(request, self.http, str(self.server.make_url('/web/1.mpg')), 709)

    async def get(self, range_header=None):
        headers = {'Range': range_header} if range_header else {}
        async with self.client.get('/play', headers=headers) as response:
            return response.status, response.headers, await response.read()

    def expected(self, start, end=None):
        """The recording's bytes as clients should get them (the PAT rewritten)"""
        clean = BoxStream(709).feed(self.data)
        return clean[start:end]

    async def test_whole_recording(self):
        status, headers, body = await self.get()
        self.assertEqual(status, 200)
        self.assertEqual(body, self.expected(0))
        self.assertEqual(int(headers['Content-Length']), len(self.data))
        self.assertEqual((headers['Accept-Ranges'], headers['Content-Type']), ('bytes', 'video/mp2t'))
        self.assertEqual(self.box.requests, ['bytes=0-'])  # never a plain request: it has an extra packet

    async def test_open_range_from_inside_a_packet(self):
        status, headers, body = await self.get('bytes=1000-')
        self.assertEqual(status, 206)
        self.assertEqual(body, self.expected(1000))
        self.assertEqual(headers['Content-Range'], f'bytes 1000-{len(self.data) - 1}/{len(self.data)}')
        self.assertEqual(self.box.requests, [f'bytes={5 * PACKET_SIZE}-'])

    async def test_bounded_range(self):
        status, headers, body = await self.get('bytes=400-2999')
        self.assertEqual((status, body), (206, self.expected(400, 3000)))
        self.assertEqual(headers['Content-Length'], '2600')
        self.assertEqual(headers['Content-Range'], f'bytes 400-2999/{len(self.data)}')

    async def test_range_past_the_end_is_cut_to_the_size(self):
        status, _, body = await self.get(f'bytes=100-{10 ** 9}')
        self.assertEqual((status, body), (206, self.expected(100)))

    async def test_range_starting_past_the_end(self):
        status, headers, _ = await self.get(f'bytes={len(self.data)}-')
        self.assertEqual(status, 416)
        self.assertEqual(headers['Content-Range'], f'bytes */{len(self.data)}')

    async def test_growing_recording(self):
        self.box.growing = True
        status, headers, body = await self.get()
        self.assertEqual((status, body), (200, self.expected(0)))
        self.assertNotIn('Content-Length', headers)
        status, headers, body = await self.get('bytes=2000-')
        self.assertEqual((status, body), (206, self.expected(2000)))
        size = playback.IN_PROGRESS_SIZE
        self.assertEqual(headers['Content-Range'], f'bytes 2000-{size - 1}/{size}')

    async def test_bounded_range_of_a_growing_recording(self):
        self.box.growing = True
        status, headers, body = await self.get('bytes=0-999')
        self.assertEqual((status, body, headers['Content-Length']), (206, self.expected(0, 1000), '1000'))

    async def test_the_box_has_no_such_file(self):
        self.box.status = 404
        self.assertEqual((await self.get())[0], 404)

    async def test_the_box_fails(self):
        self.box.status = 500
        self.assertEqual((await self.get())[0], 502)

    async def test_the_box_cannot_be_reached(self):
        async def unreachable(request):
            return await serve_recording(request, self.http, 'http://127.0.0.1:9/web/1.mpg', 709)
        self.app.router._frozen = False
        self.app.router.add_get('/unreachable', unreachable)
        async with self.client.get('/unreachable') as response:
            self.assertEqual(response.status, 502)


if __name__ == '__main__':
    unittest.main()
