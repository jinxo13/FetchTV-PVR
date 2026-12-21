"""Live TV: record the programme on now and stream the growing recording, chaining to the next programme.

One LiveChannel per channel is shared by all its viewers. When the last viewer leaves, the channel stops after
a short grace period, and the recordings it made are cancelled and deleted.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections import deque
from dataclasses import asdict
from pathlib import Path

import aiohttp
from pyfetchtv.api.json_objects.epg import Program

from fetchtv_pvr.fetch import (Booking, BookingFailed, BookingUnconfirmed, FetchService, NotSent, PendingBooking,
                               now_ms)
from fetchtv_pvr.lineup import LineupChannel
from fetchtv_pvr.playback import CONTENT_RANGE, BoxStream, box_range
from fetchtv_pvr.ts import (PACKET_SIZE, PAT_PID, ContinuityRestamper, DataStreamFilter, PacketAligner, Pat,
                            PatRewriter, PcrJoiner, packet_pid, parse_pmt, random_access,
                            single_service_pmt_pid, video_pid)

logger = logging.getLogger(__name__)

CHUNK_SIZE = 64 * 1024
VIEWER_QUEUE_CHUNKS = 256  # about 16 MB per viewer before a slow viewer is dropped
PLAYABLE_TIMEOUT = 15.0  # a new recording's URL returns 404 for 0.5-4 s; one the box never records stays 404
READ_TIMEOUT = 30.0
EDGE_STEP = 2048 * PACKET_SIZE
EDGE_PROBE_SECONDS = 0.35
SAVE_GRACE_SECONDS = 60
NEXT_LEAD_MS = 120_000  # book the next programme this long before it starts
STOP_RACE_SECONDS = 3.0  # the end of a file and the box's stop event can arrive in either order
STOPPED_DRAIN_SECONDS = 2.0  # once a recording has stopped, wait this long for its last data
RETRY_SECONDS = 15.0
NEXT_BOOKING_GRACE = 60.0  # how long viewers wait for the next programme once the current one has ended
BACKLOG_SECONDS = 6.0  # a viewer joining a running channel starts this far back: ffmpeg probes 5 s of a stream
MAX_BACKLOG_BYTES = 24 * 1024 * 1024
KEYFRAME_WAIT_SECONDS = 3.0  # a new viewer waits this long for a keyframe before starting at a PAT instead
SWEEP_SECONDS = 30.0  # how often recordings the box has not confirmed deleting are released again
STUCK_BACKOFF_SECONDS = 120.0  # no new channel is booked for this long after a booking the box never recorded


class LiveError(RuntimeError):
    pass


class NoProgramme(LiveError):
    pass


class _NotPlayableYet(Exception):
    """A new recording's URL returns 404 for its first few seconds"""


class TunersBusy(LiveError):
    pass


class NeverPlayable(LiveError):
    """The box took a booking but never recorded it: its tuners may be stuck"""


Start = tuple[int, bytes]  # where a viewer can start in some packets: an offset, and what to send before it


class Viewer:
    """One client's stream: whole packets, starting at a keyframe (or failing that a PAT)"""

    def __init__(self):
        self.queue: asyncio.Queue[bytes | None] = asyncio.Queue(VIEWER_QUEUE_CHUNKS)
        self.started = False
        self.closed = False
        self.created = time.monotonic()

    def offer(self, packets: bytes, start: Start | None) -> bool:
        """Queue packets (once started, all of them; before that, from start if given); False if the viewer is
        too slow and has been closed"""
        if self.closed:
            return False
        if not self.started:
            if start is None:
                return True
            offset, prefix = start
            packets = prefix + packets[offset:]
            self.started = True
        try:
            self.queue.put_nowait(packets)
        except asyncio.QueueFull:
            self.close()
            return False
        return True

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        while True:  # make room for the end marker
            try:
                self.queue.put_nowait(None)
                return
            except asyncio.QueueFull:
                self.queue.get_nowait()

    async def chunks(self):
        while True:
            chunk = await self.queue.get()
            if chunk is None:
                return
            yield chunk


def first_pat_offset(packets: bytes) -> int | None:
    for offset in range(0, len(packets) - PACKET_SIZE + 1, PACKET_SIZE):
        if packet_pid(packets[offset:offset + 3]) == PAT_PID:
            return offset
    return None


class _Piece:
    """Part of the stream that starts at a keyframe, with the PAT and PMT to send before it"""

    def __init__(self, arrived: float, prefix: bytes):
        self.arrived = arrived
        self.prefix = prefix
        self.data = bytearray()


class StartPoints:
    """
    Finds where viewers can start (a keyframe of the video, after copies of the latest PAT and PMT), and keeps the
    last few seconds of the stream from such a point for viewers who join later.

    A live stream arrives in real time, and players read seconds of it before they start (ffmpeg probes 5 s).
    A viewer joining a running channel gets the kept seconds at once instead of waiting for them, and nobody
    gets the undecodable part before a keyframe. The copies of the PAT and PMT carry the continuity counters of
    the ones last sent, so the next real ones follow on from them.
    """

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._pieces: deque[_Piece] = deque()
        self._size = 0
        self._pat: bytes | None = None
        self._pmt: bytes | None = None
        self._pmt_pid: int | None = None
        self.video_pid: int | None = None

    def feed(self, packets: bytes) -> Start | None:
        """Take the next packets; returns the first place in them where a viewer can start, if any"""
        now = self._clock()
        first: Start | None = None
        piece_start = 0
        view = memoryview(packets)
        for offset in range(0, len(packets) - PACKET_SIZE + 1, PACKET_SIZE):
            packet = view[offset:offset + PACKET_SIZE]
            pid = packet_pid(packet)
            if pid == PAT_PID and packet[1] & 0x40:
                self._read_pat(packet)
            elif pid == self._pmt_pid and packet[1] & 0x40:
                self._read_pmt(packet)
            elif pid == self.video_pid and random_access(packet) and self._pat and self._pmt:
                self._keep(packets[piece_start:offset])
                piece_start = offset
                prefix = self._pat + self._pmt
                self._pieces.append(_Piece(now, prefix))
                if first is None:
                    first = offset, prefix
        self._keep(packets[piece_start:])
        self._trim(now)
        return first

    def backlog(self) -> bytes:
        """The kept stream, for a viewer joining now (empty if none is kept)"""
        if not self._pieces:
            return b''
        return self._pieces[0].prefix + b''.join(bytes(piece.data) for piece in self._pieces)

    def _read_pat(self, packet: memoryview) -> None:
        pat = Pat.parse(packet)
        if pat is None:
            return
        self._pat = bytes(packet)
        pmt_pid = single_service_pmt_pid(pat)
        if pmt_pid != self._pmt_pid:
            self._pmt_pid, self._pmt, self.video_pid = pmt_pid, None, None

    def _read_pmt(self, packet: memoryview) -> None:
        streams = parse_pmt(packet)
        if streams is not None:
            self._pmt = bytes(packet)
            self.video_pid = video_pid(streams)

    def _keep(self, packets: bytes) -> None:
        if packets and self._pieces:
            self._pieces[-1].data += packets
            self._size += len(packets)

    def _trim(self, now: float) -> None:
        """Keep the newest piece that is at least BACKLOG_SECONDS old and those after it, within the size limit"""
        pieces = self._pieces
        while len(pieces) > 1 and (pieces[1].arrived <= now - BACKLOG_SECONDS or self._size > MAX_BACKLOG_BYTES):
            self._size -= len(pieces.popleft().data)
        if self._size > MAX_BACKLOG_BYTES:  # one keyframe interval bigger than the limit: keep nothing
            pieces.clear()
            self._size = 0


class _Output:
    """What is done to a channel's packets before viewers get them"""

    def __init__(self, rewriter: PatRewriter, joiner: PcrJoiner, restamper: ContinuityRestamper):
        self._rewriter = rewriter
        self._filter = DataStreamFilter()
        self._joiner = joiner
        self._restamper = restamper

    def start_join(self) -> None:
        self._joiner.start_join()
        self._restamper.start_join()

    def process(self, packets: bytes) -> bytes:
        packets = self._filter.process(self._rewriter.process(packets))
        return self._restamper.process(self._joiner.filter(packets))


async def _next_chunk(content: aiohttp.StreamReader, stopped: asyncio.Event) -> bytes:
    """
    The next data of a recording, or b'' at its end. The box can leave the connection open for a while after a
    recording stops, so once it has stopped, data that does not come within STOPPED_DRAIN_SECONDS is not waited for.
    """
    read = asyncio.ensure_future(content.read(CHUNK_SIZE))
    stop = asyncio.ensure_future(stopped.wait())
    try:
        done, _ = await asyncio.wait({read, stop}, timeout=READ_TIMEOUT, return_when=asyncio.FIRST_COMPLETED)
        if read in done:
            return read.result()
        if not stopped.is_set():
            raise TimeoutError('No data from the recording')
        try:
            return await asyncio.wait_for(read, STOPPED_DRAIN_SECONDS)
        except TimeoutError:
            return b''
    finally:
        for task in (read, stop):  # never leave a read running when this returns or is cancelled
            task.cancel()


async def _written(http: aiohttp.ClientSession, url: str, offset: int) -> bool:
    """Beyond the written end Fetch returns 206 but trickles only null packets."""
    headers, _ = box_range(offset)
    try:
        async with http.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=EDGE_PROBE_SECONDS)) as response:
            if response.status in (404, 416):
                return False
            if response.status != 206:
                raise LiveError(f'Cannot seek live recording: HTTP {response.status}')
            reported = CONTENT_RANGE.fullmatch(response.headers.get('Content-Range', ''))
            if reported and int(reported[1]) != offset:
                raise LiveError('Incorrect recording range')
            stream = BoxStream()
            while chunk := await response.content.read(4096):
                if stream.feed(chunk):
                    return True
    except TimeoutError:
        return False
    except aiohttp.ClientError as error:
        raise LiveError('Could not probe live recording') from error
    return False


async def _live_offset(http: aiohttp.ClientSession, url: str) -> int:
    """Find the last readable block. The advertised file length is a 4 TiB placeholder."""
    low, high = 0, 16
    while await _written(http, url, high * EDGE_STEP):
        low, high = high, high * 2
        if high * EDGE_STEP >= 2 ** 42:
            raise LiveError('No end found for live recording')
    while high - low > 1:
        middle = (low + high) // 2
        if await _written(http, url, middle * EDGE_STEP):
            low = middle
        else:
            high = middle
    return low * EDGE_STEP


class LiveChannel:
    def __init__(self, manager: LiveManager, channel: LineupChannel):
        self.channel = channel
        self._manager = manager
        self._fetch = manager.fetch
        self._viewers: set[Viewer] = set()
        self._bookings: list[Booking] = []
        self._task: asyncio.Task | None = None
        self._idle_timer: asyncio.TimerHandle | None = None
        self.programme: Program | None = None
        self.started_at = time.time()
        self.bytes_sent = 0
        self._starts = StartPoints()
        self.saved_until = 0.0

    @property
    def viewer_count(self) -> int:
        return len(self._viewers)

    @property
    def idle(self) -> bool:
        """Its viewers have all left, and it is waiting out its grace period"""
        return self._idle_timer is not None

    async def start(self) -> None:
        guide = self._fetch.guide()
        programme = guide.at(self.channel.epg_id, now_ms()) if guide else None
        if programme is None:
            raise NoProgramme(f'No programme in the guide for {self.channel.name} now')
        booking = await self._book(programme)
        self._task = asyncio.create_task(self._run(programme, booking), name=f'live {self.channel.number}')

    def add_viewer(self) -> Viewer:
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None
        viewer = Viewer()
        backlog = self._starts.backlog()
        if backlog:
            viewer.offer(backlog, (0, b''))
        self._viewers.add(viewer)
        return viewer

    def remove_viewer(self, viewer: Viewer) -> None:
        viewer.close()
        self._viewers.discard(viewer)
        if not self._viewers and self._idle_timer is None:
            delay = max(self._manager.idle_seconds, self.saved_until - time.monotonic())
            self._idle_timer = asyncio.get_running_loop().call_later(
                delay, lambda: self._manager.background(self._manager.stop(self)))

    async def stop(self) -> None:
        if self._idle_timer is not None:
            self._idle_timer.cancel()
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        for viewer in self._viewers:
            viewer.close()
        self._viewers.clear()
        await self._release(self._bookings)
        await self._manager.reconcile_pending()

    # ---- recordings ----
    async def _book(self, programme: Program) -> Booking:
        booking = await self._manager.book(self.channel, programme)
        self._bookings.append(booking)
        return booking

    async def _finish_next(self, programme: Program) -> Booking:
        # Cancelling a viewer cannot unsend a booking. Finish registering its result
        # before stop() walks the channel's bookings, even during a stream timeout.
        task = asyncio.create_task(self._book(programme))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await asyncio.gather(task, return_exceptions=True)
            raise

    async def _release(self, bookings: list[Booking]) -> None:
        bookings = list(bookings)
        for booking in bookings:
            if booking in self._bookings:
                self._bookings.remove(booking)
        await self._manager.release(bookings)

    async def _book_next(self, programme: Program) -> tuple[Program, Booking]:
        """Book the programme after this one shortly before it starts, retrying while tuners are busy"""
        guide = self._fetch.guide()
        following = guide.after(self.channel.epg_id, programme) if guide else None
        start = following.start if following else programme.end
        await asyncio.sleep(max(0.0, (start - NEXT_LEAD_MS - now_ms()) / 1000))
        while True:
            if following is None:  # the guide ran out: take whatever is on when this one ends
                guide = self._fetch.guide()
                following = guide.at(self.channel.epg_id, max(now_ms(), programme.end)) if guide else None
            if following is not None:
                try:
                    return following, await self._finish_next(following)
                except (BookingFailed, NotSent) as error:  # NotSent: Fetch is reconnecting
                    logger.warning('%s; retrying', error)
            await asyncio.sleep(RETRY_SECONDS)

    # ---- streaming ----
    async def _run(self, programme: Program, booking: Booking) -> None:
        output = _Output(PatRewriter(self.channel.service_id), PcrJoiner(), ContinuityRestamper())
        next_task: asyncio.Task | None = None
        joining_live = not booking.owned
        try:
            while True:
                self.programme = programme
                next_task = asyncio.create_task(self._book_next(programme))
                await self._stream(booking, output, joining_live)
                joining_live = False
                try:
                    programme, next_booking = await asyncio.wait_for(next_task, NEXT_BOOKING_GRACE)
                except TimeoutError:
                    raise LiveError(f'Could not record the next programme on {self.channel.name}') from None
                finished, booking = booking, next_booking
                output.start_join()
                self._manager.background(self._release([finished]))  # it has stopped: free its disk space
        except asyncio.CancelledError:
            raise
        except Exception as error:
            if isinstance(error, NeverPlayable):
                self._manager.note_stuck()
            logger.exception('Live TV on %s stopped', self.channel.name)
            self._manager.background(self._manager.stop(self))
        finally:
            if next_task is not None:
                next_task.cancel()
                await asyncio.gather(next_task, return_exceptions=True)

    async def _stream(self, booking: Booking, output: _Output, joining_live: bool) -> None:
        """Only seek on initial tune. Programme joins need the overlap from the start."""
        aligner = PacketAligner()
        first = True

        def send(chunk: bytes) -> None:
            nonlocal first
            if first:
                first = False
                logger.info('Recording %s on %s playable after %.1f s', booking.recording_id, self.channel.name,
                            time.monotonic() - asked)
            packets = aligner.feed(chunk)
            if packets:
                self._publish(output.process(packets))

        asked = time.monotonic()
        offset = await _live_offset(self._manager.http, booking.url) if joining_live else 0
        if joining_live:
            logger.info('Joining live recording %s at byte %d', booking.recording_id, offset)
        playable_deadline = asked + PLAYABLE_TIMEOUT
        stopped = self._fetch.stopped_event(booking.recording_id)
        while True:
            try:
                offset = await self._read(booking, offset, send, stopped)
            except _NotPlayableYet:
                if time.monotonic() >= playable_deadline:
                    raise NeverPlayable(f'Recording {booking.recording_id} never became playable') from None
                await asyncio.sleep(0.5)
                continue
            if await self._finished(stopped):
                logger.info('Recording %s ended after %d bytes', booking.recording_id, offset)
                return
            logger.info('Recording %s ended early at %d bytes; continuing', booking.recording_id, offset)
            await asyncio.sleep(1)

    async def _read(self, booking: Booking, offset: int, send, stopped: asyncio.Event) -> int:
        """Read the recording from offset (whole packets of data) until the connection ends; returns the new
        offset. The box's null packets are dropped, so offsets count only the recording's data."""
        headers, _ = box_range(offset)
        stream = BoxStream()
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=10)
        try:
            async with self._manager.http.get(booking.url, headers=headers, timeout=timeout) as response:
                if response.status == 404 and offset == 0:
                    raise _NotPlayableYet
                if response.status not in (200, 206):
                    raise LiveError(f'Recording {booking.recording_id} returned HTTP {response.status}')
                while chunk := await _next_chunk(response.content, stopped):
                    data = stream.feed(chunk)
                    if data:
                        offset += len(data)
                        send(data)
        except (TimeoutError, aiohttp.ClientError) as error:
            logger.info('Reading recording %s at %d: %s', booking.recording_id, offset, error or type(error))
        return offset

    @staticmethod
    async def _finished(stopped: asyncio.Event) -> bool:
        try:
            await asyncio.wait_for(stopped.wait(), STOP_RACE_SECONDS)
        except TimeoutError:
            return False
        return True

    def _publish(self, packets: bytes) -> None:
        if not packets:
            return
        self.bytes_sent += len(packets)
        start = self._starts.feed(packets)
        too_slow = [viewer for viewer in self._viewers
                    if not viewer.offer(packets, self._start_for(viewer, packets, start))]
        for viewer in too_slow:
            logger.warning('A viewer of %s fell too far behind and was disconnected', self.channel.name)
            self._viewers.discard(viewer)

    def _start_for(self, viewer: Viewer, packets: bytes, keyframe: Start | None) -> Start | None:
        """Where a viewer not yet started starts in the packets being sent: at a keyframe; at a PAT if the video
        cannot be found or no keyframe came within KEYFRAME_WAIT_SECONDS"""
        if viewer.started or keyframe is not None:
            return keyframe
        if self._starts.video_pid is None or time.monotonic() - viewer.created >= KEYFRAME_WAIT_SECONDS:
            offset = first_pat_offset(packets)
            return None if offset is None else (offset, b'')
        return None


class LiveManager:
    """Starts, shares and stops live channels within the tuner limit"""

    def __init__(self, fetch: FetchService, tuner_count: int, idle_seconds: int, state_file: Path):
        self.fetch = fetch
        self.tuner_count = tuner_count
        self.idle_seconds = idle_seconds
        self._state_file = state_file
        self._channels: dict[str, LiveChannel] = {}
        self._starting: dict[str, asyncio.Future] = {}
        self._stopping: dict[str, asyncio.Future] = {}  # channels whose recordings are being released
        self._owned: dict[int, Booking] = {}  # recordings made here, saved so a crash does not leave them
        self._unreleased: dict[int, Booking] = {}  # owned ones no channel uses that the box has not confirmed deleting
        self._late: dict[str, PendingBooking] = {}
        self._reconcile_lock = asyncio.Lock()
        self.fetch.on_keep = self._keep_recording
        self._tasks: set[asyncio.Task] = set()
        self._sweeper: asyncio.Task | None = None
        self.stuck_until = 0.0  # monotonic time until which no new channel is booked
        self.http: aiohttp.ClientSession | None = None

    def background(self, coroutine) -> asyncio.Task:
        """Run a coroutine without waiting for it, keeping a reference until it is done"""
        task = asyncio.ensure_future(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def open(self, sweep_seconds: float = SWEEP_SECONDS) -> None:
        self.http = aiohttp.ClientSession(auto_decompress=False)
        await self._release_leftovers()
        self._sweeper = asyncio.create_task(self._sweep_every(sweep_seconds), name='live sweep')

    async def close(self) -> None:
        if self._sweeper is not None:
            self._sweeper.cancel()
            await asyncio.gather(self._sweeper, return_exceptions=True)
        while self._channels:
            await self.stop(next(iter(self._channels.values())))
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        if self.http is not None:
            await self.http.close()

    @property
    def channels(self) -> list[LiveChannel]:
        return list(self._channels.values())

    @property
    def unreleased_ids(self) -> set[int]:
        """Recordings live TV has let go of that the box has not confirmed deleting yet"""
        return set(self._unreleased)

    @property
    def stuck(self) -> bool:
        """A recent booking was taken but never recorded: no new channel is booked for a while"""
        return time.monotonic() < self.stuck_until

    def note_stuck(self) -> None:
        self.stuck_until = time.monotonic() + STUCK_BACKOFF_SECONDS
        logger.warning('The box took a booking but never recorded it; its tuners may be stuck (restarting the box '
                       'clears that). No new channel is booked for %d s', STUCK_BACKOFF_SECONDS)

    @property
    def temporary_ids(self) -> set[int]:
        """The recordings live TV made for itself (deleted when nobody watches)"""
        return set(self._owned)

    async def watch(self, channel: LineupChannel) -> tuple[LiveChannel, Viewer]:
        """A viewer of a channel, starting the channel if needed"""
        live = self._channels.get(channel.channel_id)
        if live is None:
            pending = self._starting.get(channel.channel_id)
            if pending is None:
                pending = asyncio.ensure_future(self._start(channel))
                self._starting[channel.channel_id] = pending
                pending.add_done_callback(lambda _: self._starting.pop(channel.channel_id, None))
            live = await asyncio.shield(pending)
        return live, live.add_viewer()

    async def _start(self, channel: LineupChannel) -> LiveChannel:
        if self.stuck:
            raise TunersBusy('The box took a recent booking but never recorded it; its tuners may be stuck')
        await self._free_tuners()
        if len(self._channels) + len(self._starting) > self.tuner_count:
            raise TunersBusy(f'All {self.tuner_count} tuners are in use')
        live = LiveChannel(self, channel)
        await live.start()
        self._channels[channel.channel_id] = live
        return live

    async def _free_tuners(self) -> None:
        """
        Before booking another channel, stop the channels nobody is watching and wait for every release.

        The box takes a booking only while it has a tuner for that multiplex (while it is awake and recording
        something itself it may have only two), and sometimes accepts one it then never records. A channel
        kept for a returning viewer must not take the tuner a viewer is asking for now, and a channel being
        stopped must be gone (its recording deleted) before the same programme is booked again.
        """
        idle = [live for live in self._channels.values() if live.idle]
        for live in idle:
            self._begin_stop(live)
        if self._stopping:
            await asyncio.gather(*(asyncio.shield(task) for task in self._stopping.values()),
                                 return_exceptions=True)

    def _begin_stop(self, live: LiveChannel) -> asyncio.Future | None:
        """Take a channel off the running list and start releasing it; None if it was not running"""
        channel_id = live.channel.channel_id
        if self._channels.get(channel_id) is not live:
            return None
        del self._channels[channel_id]
        logger.info('Stopping live TV on %s', live.channel.name)
        task = self.background(live.stop())
        self._stopping[channel_id] = task
        task.add_done_callback(lambda done: self._stopping.pop(channel_id, None)
                               if self._stopping.get(channel_id) is done else None)
        return task

    async def stop(self, live: LiveChannel) -> None:
        task = self._begin_stop(live) or self._stopping.get(live.channel.channel_id)
        if task is not None:
            await asyncio.shield(task)
        else:
            await live.stop()

    # ---- releasing recordings, and those left behind ----
    async def release(self, bookings: list[Booking]) -> None:
        """Release recordings no channel uses any more. Those the box has not confirmed deleting stay tracked (and
        in the state file) and are released again by the sweep."""
        try:
            left = await self.fetch.release(bookings)
        except Exception:
            logger.exception('Could not release recordings %s', [b.recording_id for b in bookings])
            left = [b for b in bookings if b.owned]
        for booking in bookings:
            if booking in left:
                self._unreleased[booking.recording_id] = booking
            else:
                self._unreleased.pop(booking.recording_id, None)
                self.untrack(booking)

    def _keep_recording(self, recording_id: int) -> None:
        """A live recording saved by the user must survive a restart too."""
        for live in self._channels.values():
            if live._bookings and live._bookings[0].recording_id == recording_id:
                # The player can close its HTTP connection after Record. Keep its
                # current reader warm for a reconnect, still evictable by _free_tuners.
                live.saved_until = time.monotonic() + SAVE_GRACE_SECONDS
        self._unreleased.pop(recording_id, None)
        self._owned.pop(recording_id, None)
        for key, request in self._late.copy().items():
            if request.recording_id == recording_id:
                del self._late[key]
        self.save_state()

    def _remember(self, request: PendingBooking) -> None:
        self._late[request.program_id] = request
        self.save_state()

    async def book(self, channel: LineupChannel, programme: Program) -> Booking:
        """Exclude sweeps while an in-flight booking is moving from pending to owned."""
        async with self._reconcile_lock:
            key = str(programme.program_id)
            previous = self._late.get(key)
            try:
                booking = await self.fetch.book(channel, programme, pending=self._remember)
            except BookingUnconfirmed:
                raise  # the next sweep will refresh the schedule
            except (NotSent, BookingFailed):
                if previous is None:
                    self._late.pop(key, None)
                else:
                    self._late[key] = previous
                self.save_state()
                raise
            booking = self.claim(booking)
            self.track(booking)
            return booking

    def claim(self, booking: Booking) -> Booking:
        """Reuse a live booking only when ownership is established."""
        key = booking.program_id
        request = self._late.get(key)
        if booking.owned:
            self._late.pop(key, None)
            return booking
        mine = self._unreleased.pop(booking.recording_id, None)
        if mine is None and (not request or self.fetch.pending_match(request) != booking.recording_id):
            return booking
        self._late.pop(key, None)
        logger.info('Reusing recording %s made by live TV', booking.recording_id)
        return Booking(booking.recording_id, key, booking.url, owned=True)

    async def reconcile_pending(self) -> None:
        """Check for a missing reply at viewer exit, without waiting for the next sweep."""
        if self._late:
            await self.sweep()

    async def sweep(self) -> None:
        """Release again what the box has not confirmed deleting, and any booking it took late."""
        if not self.fetch.connected:
            return
        async with self._reconcile_lock:
            await self._find_late()
            if self._unreleased:
                await self.release(list(self._unreleased.values()))

    async def _find_late(self) -> None:
        for key, request in self._late.copy().items():
            if request.until < now_ms():
                del self._late[key]
                self.save_state()
                continue
            recording_id = await self.fetch.late_recording(request)
            if self._late.get(key) is not request or recording_id is None:
                continue
            del self._late[key]
            if recording_id not in self._owned:
                logger.warning('Releasing late live booking %s for programme %s', recording_id, key)
                booking = Booking(recording_id, key, '', owned=True)
                self._owned[recording_id] = booking
                self._unreleased[recording_id] = booking
            self.save_state()

    async def _sweep_every(self, seconds: float) -> None:
        while True:
            await asyncio.sleep(seconds)
            try:
                await self.sweep()
            except Exception:
                logger.exception('Could not release recordings')

    # ---- recordings left behind by a crash ----
    def track(self, booking: Booking) -> None:
        if booking.owned:
            self._owned[booking.recording_id] = booking
            self.save_state()

    def untrack(self, booking: Booking) -> None:
        if self._owned.pop(booking.recording_id, None) is not None:
            self.save_state()

    def save_state(self) -> None:
        owned = [{'recording_id': b.recording_id, 'program_id': b.program_id} for b in self._owned.values()]
        self._state_file.parent.mkdir(parents=True, exist_ok=True)
        temporary = self._state_file.with_suffix('.tmp')
        pending = [asdict(request) for request in self._late.values()]
        temporary.write_text(json.dumps({'recordings': owned, 'pending': pending}), encoding='utf-8')
        os.replace(temporary, self._state_file)

    async def _release_leftovers(self) -> None:
        try:
            state = json.loads(self._state_file.read_text(encoding='utf-8'))
            pending = [PendingBooking(**row) for row in state.get('pending', [])]
            leftovers = [Booking(int(r['recording_id']), str(r['program_id']), '', owned=True)
                         for r in state.get('recordings', [])]
        except FileNotFoundError:
            return
        except (OSError, ValueError, KeyError, TypeError):
            logger.warning('Ignoring unreadable %s', self._state_file)
            return
        self._late.update((request.program_id, request) for request in pending)
        for booking in leftovers:
            self._owned[booking.recording_id] = booking
        if leftovers:
            logger.info('Removing %d recordings left by a previous run', len(leftovers))
            await self.release(leftovers)
        if pending:
            await self.sweep()
        self.save_state()
