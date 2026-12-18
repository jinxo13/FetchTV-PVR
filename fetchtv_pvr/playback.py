"""Playing the box's recordings: an HTTP proxy for its DLNA files, and reading them exactly.

The box's answers need care (tested 18 Dec 2026):

- Each answer starts with a null packet, and while a file is still being recorded the box puts another null
  packet before each block it sends (about every 1 MiB, and after each wait for new data). The broadcasts
  themselves carry no null packets. With the null packets dropped, an answer from offset B (a multiple of
  188) is the file's data from B onwards, byte for byte.
- A Range that does not start on a packet boundary gets garbled data.
- It only sends whole 188-byte packets, then closes the connection: a bounded range is cut short, and the
  partial packet that ends most files is never sent, though the reported size counts it.

So the box is always asked for an open-ended range from a packet boundary, its null packets are dropped, and
offsets and sizes count only the data. Each PAT is rewritten to list only the recording's service, in place.
"""
from __future__ import annotations

import logging
import re

import aiohttp
from aiohttp import web

from fetchtv_pvr.ts import NULL_PID, PACKET_SIZE, SYNC_BYTE, PatRewriter, packet_pid

logger = logging.getLogger(__name__)

CHUNK_SIZE = 64 * 1024
TS_CONTENT_TYPE = 'video/mp2t'
RANGE = re.compile(r'bytes=(\d{1,15})-(\d{0,15})')
CONTENT_RANGE = re.compile(r'bytes (\d+)-(\d+)/(\d+|\*)')
IN_PROGRESS_SIZE = 4398046510080  # the size the box reports for a recording it is still making


def box_range(offset: int) -> tuple[dict[str, str], int]:
    """The Range header for reading the box's file from a data offset, and how many data bytes to drop first"""
    aligned = offset - offset % PACKET_SIZE
    return {'Range': f'bytes={aligned}-'}, offset - aligned


def skip_bytes(data: bytes, skip: int) -> tuple[bytes, int]:
    """data less its first skip bytes, and how many are still to skip"""
    cut = min(skip, len(data))
    return data[cut:], skip - cut


class BoxStream:
    """Turns the box's answer (starting on a packet boundary) into the file's data: whole packets, without the
    box's null packets, and with each PAT rewritten to the one service if service_id is given"""

    def __init__(self, service_id: int | None = None):
        self._rewriter = PatRewriter(service_id)
        self._buffer = bytearray()

    def feed(self, data: bytes) -> bytes:
        self._buffer += data
        whole = len(self._buffer) - len(self._buffer) % PACKET_SIZE
        if not whole:
            return b''
        packets = memoryview(bytes(self._buffer[:whole]))
        del self._buffer[:whole]
        kept = b''.join(packets[i:i + PACKET_SIZE] for i in range(0, whole, PACKET_SIZE)
                        if packets[i] != SYNC_BYTE or packet_pid(packets[i:i + 3]) != NULL_PID)
        return self._rewriter.process(kept)


def parse_range(header: str | None) -> tuple[int, int | None] | None:
    """(first, last) of a single 'bytes=first-[last]' range, or None for none or one not supported"""
    match = RANGE.fullmatch((header or '').strip())
    if not match:
        return None
    first = int(match.group(1))
    last = int(match.group(2)) if match.group(2) else None
    if last is not None and last < first:
        return None
    return first, last


def _total(response: aiohttp.ClientResponse, offset: int) -> int | None:
    """The file's full size from the box's answer, or None while it is still being recorded"""
    match = CONTENT_RANGE.fullmatch(response.headers.get('Content-Range', ''))
    if match:
        total = None if match.group(3) == '*' else int(match.group(3))
    elif response.content_length is not None:
        total = offset + response.content_length
    else:
        total = None
    if total in (None, IN_PROGRESS_SIZE):
        return None
    # less the final partial packet, which is never sent, and the packet the leading null packet stands for
    return max(0, total - total % PACKET_SIZE - PACKET_SIZE)


async def serve_recording(request: web.Request, http: aiohttp.ClientSession, url: str,
                          service_id: int | None) -> web.StreamResponse:
    """Send a recording from the box, honouring a Range header"""
    wanted = parse_range(request.headers.get('Range'))
    first, last = wanted if wanted else (0, None)
    headers, skip = box_range(first)
    start = first - skip
    timeout = aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=60)
    response: web.StreamResponse | None = None
    try:
        async with http.get(url, headers=headers, timeout=timeout) as upstream:
            _check(upstream, start)
            response = _response(first, last, _total(upstream, start), wanted is not None)
            await response.prepare(request)
            await _copy(upstream, response, BoxStream(service_id), skip, response.content_length)
            await response.write_eof()
    except (TimeoutError, aiohttp.ClientError) as error:
        logger.info('Reading %s stopped: %s', url, error or type(error).__name__)
        if response is None:
            raise web.HTTPBadGateway(text='The box did not send the recording') from None
    except ConnectionResetError:
        logger.debug('Viewer of %s went away', url)
    return response if response is not None else web.Response(status=499)


def _check(upstream: aiohttp.ClientResponse, first: int) -> None:
    """Turn the box's refusals into the reply for the client"""
    if upstream.status == 404:
        raise web.HTTPNotFound(text='The box does not have this recording')
    if upstream.status == 416 or (first and upstream.status == 200):
        raise web.HTTPRequestRangeNotSatisfiable()
    if upstream.status not in (200, 206):
        raise web.HTTPBadGateway(text=f'The box answered HTTP {upstream.status}')


def _response(first: int, last: int | None, total: int | None, ranged: bool) -> web.StreamResponse:
    """The reply's status and headers. A recording still being made has no size yet: its ranges say what the box
    says, the in-progress size, and the reply has no length."""
    headers = {'Content-Type': TS_CONTENT_TYPE, 'Accept-Ranges': 'bytes', 'Cache-Control': 'no-cache'}
    if total is not None and first >= total:
        raise web.HTTPRequestRangeNotSatisfiable(headers={'Content-Range': f'bytes */{total}'})
    if total is not None:
        last = total - 1 if last is None else min(last, total - 1)
    response = web.StreamResponse(status=206 if ranged else 200, headers=headers)
    if ranged:
        size = total if total is not None else IN_PROGRESS_SIZE
        response.headers['Content-Range'] = f'bytes {first}-{size - 1 if last is None else last}/{size}'
    if last is not None:
        response.content_length = last - first + 1
    return response


async def _copy(upstream: aiohttp.ClientResponse, response: web.StreamResponse, stream: BoxStream,
                skip: int, remaining: int | None) -> None:
    """Send the file's data from the box's answer, less skip bytes at the start, at most remaining bytes"""
    async for chunk in upstream.content.iter_chunked(CHUNK_SIZE):
        data, skip = skip_bytes(stream.feed(chunk), skip)
        if remaining is not None:
            data = data[:remaining]
            remaining -= len(data)
        if data:
            await response.write(data)
        if remaining == 0:
            return
