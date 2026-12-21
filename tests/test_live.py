import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestServer

from fetchtv_pvr import live
from fetchtv_pvr.guide import Guide
from fetchtv_pvr.fetch import Booking, BookingFailed, FetchError, PendingBooking, now_ms
from fetchtv_pvr.live import LiveError, LiveManager, NoProgramme, StartPoints, TunersBusy, Viewer, first_pat_offset
from fetchtv_pvr.ts import PACKET_SIZE, Pat, iter_packets, packet_pid, read_pcr
from tests.fakes import FakeFetch, epg, lineup_channel, row
from tests.tsdata import MULTIPLEX_PAT, keyframe_packet, packet, pat_packet, pcr_packet, pmt_packet

MINUTE = 60_000
NULL_PACKET = packet(0x1FFF)
BOX_BLOCK_PACKETS = 4


def box_answer(data: bytes) -> bytes:
    """data as the box sends it: a null packet before each block (it adds one about every 1 MiB while
    recording; this fake adds one every few packets)"""
    block = BOX_BLOCK_PACKETS * PACKET_SIZE
    return b''.join(NULL_PACKET + data[i:i + block] for i in range(0, len(data), block)) or NULL_PACKET


def stream_of(*parts: bytes) -> bytes:
    return b''.join(parts)


class FakeBoxServer:
    """Serves recordings like the box's DLNA server: 404 until playable, Range requests, early ends"""

    def __init__(self):
        self.files: dict[int, bytes] = {}
        self.not_found: dict[int, int] = {}  # 404s to send before the file is playable
        self.cut_at: dict[int, int] = {}  # end the first response early at this byte
        self.hold_open: set[int] = set()  # keep the connection open after the data, as the box can
        self.requests: list[tuple[int, str]] = []
        app = web.Application()
        app.router.add_get('/rec/{id}.mpg', self.handle)
        self.server = TestServer(app)

    async def handle(self, request: web.Request) -> web.StreamResponse:
        recording_id = int(request.match_info['id'])
        self.requests.append((recording_id, request.headers.get('Range', '')))
        if self.not_found.get(recording_id, 0) > 0:
            self.not_found[recording_id] -= 1
            return web.Response(status=404)
        data = self.files.get(recording_id, b'')
        start = int(request.headers['Range'][6:-1]) if 'Range' in request.headers else 0
        end = self.cut_at.pop(recording_id, len(data)) if not start else len(data)
        response = web.StreamResponse(status=206 if start else 200)
        await response.prepare(request)
        await response.write(box_answer(data[start:end]))
        if recording_id in self.hold_open:
            await asyncio.sleep(30)
        return response

    def url(self, recording_id: int) -> str:
        return str(self.server.make_url(f'/rec/{recording_id}.mpg'))


def two_programme_guide(first_end_ms: int) -> Guide:
    return Guide(epg({'500001': [row(1, 'First', now_ms() - MINUTE, first_end_ms),
                                 row(2, 'Second', first_end_ms, first_end_ms + 60 * MINUTE)]}))


async def collect(viewer: Viewer, until_bytes: int, seconds: float = 5.0) -> bytes:
    received = b''

    async def read():
        nonlocal received
        async for chunk in viewer.chunks():
            received += chunk
            if len(received) >= until_bytes:
                return
    await asyncio.wait_for(read(), seconds)
    return received


class LiveTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.box = FakeBoxServer()
        await self.box.server.start_server()
        self.folder = tempfile.TemporaryDirectory()
        self.state_file = Path(self.folder.name) / 'state.json'
        self.fetch = FakeFetch(two_programme_guide(now_ms() + 10 * MINUTE), self.box.url)
        self.manager = LiveManager(self.fetch, tuner_count=2, idle_seconds=0, state_file=self.state_file)
        await self.manager.open()
        for name, value in (('STOP_RACE_SECONDS', 0.05), ('RETRY_SECONDS', 0.05)):
            patcher = patch.object(live, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def asyncTearDown(self):
        await self.manager.close()
        await self.box.server.close()
        self.folder.cleanup()


class StreamTests(LiveTestCase):
    async def test_saved_channel_stays_warm_for_player_reconnect(self):
        self.box.files[1] = gop(0)
        self.box.hold_open.add(1)
        channel, viewer = await self.manager.watch(lineup_channel())
        await collect(viewer, len(gop(0)))
        self.fetch.on_keep(1)
        self.assertFalse(viewer.closed)
        self.assertNotIn(1, self.manager.temporary_ids)
        channel.remove_viewer(viewer)
        await asyncio.sleep(0.05)  # normal idle timeout is zero in these tests
        same, second = await self.manager.watch(lineup_channel())
        self.assertIs(same, channel)
        self.assertEqual(await collect(second, len(gop(0))), gop(0))
        self.assertEqual(len(self.box.requests), 1)

    async def test_cold_tune_skips_old_footage_and_null_packets_beyond_end(self):
        with patch.object(live, 'EDGE_STEP', 6 * PACKET_SIZE):
            self.box.files[1] = gop(0) * 39 + gop(1)
            existing = Booking(1, '1', self.box.url(1), owned=False)
            with patch.object(self.fetch, 'book', return_value=existing):
                _, viewer = await self.manager.watch(lineup_channel())
                self.assertEqual(await collect(viewer, len(gop(1))), gop(1))
            self.assertEqual(self.box.requests[-1], (1, f'bytes={39 * len(gop(0))}-'))
            self.assertNotIn((1, 'bytes=0-'), self.box.requests)

    async def test_viewer_gets_the_rewritten_stream_from_a_pat(self):
        self.box.not_found[1] = 2
        self.box.files[1] = stream_of(packet(515, b'before'), pat_packet(MULTIPLEX_PAT), packet(515, b'video'))
        with self.assertLogs('fetchtv_pvr.live', 'INFO') as logs:
            channel, viewer = await self.manager.watch(lineup_channel())
            received = await collect(viewer, 2 * PACKET_SIZE)
        self.assertTrue(any('Recording 1 on ABC TV HD playable after' in line for line in logs.output))
        self.assertEqual(Pat.parse(received[:PACKET_SIZE]).programs, [(709, 263)])
        self.assertEqual(received[PACKET_SIZE:], packet(515, b'video'))
        self.assertEqual(channel.programme.title, 'First')
        self.assertEqual(json.loads(self.state_file.read_text())['recordings'],
                         [{'recording_id': 1, 'program_id': '1'}])
        self.assertEqual([r for r in self.box.requests if r[0] == 1][:3], [(1, 'bytes=0-')] * 3)

    async def test_viewers_start_at_a_keyframe_and_later_ones_get_the_backlog(self):
        self.box.hold_open.add(1)
        self.box.files[1] = stream_of(pat_packet(SERVICE_PAT), packet(515, b'mid-picture'), gop(0), gop(1))
        channel, first = await self.manager.watch(lineup_channel())
        received = await collect(first, 2 * len(gop(0)))
        self.assertEqual(received, gop(0) + gop(1))
        _, second = await self.manager.watch(lineup_channel())
        self.assertEqual(await collect(second, 2 * len(gop(0)), seconds=0.5), gop(0) + gop(1))
        self.assertEqual(channel.viewer_count, 2)

    async def test_a_viewer_starts_at_a_pat_when_no_keyframe_comes(self):
        self.box.hold_open.add(1)
        no_keyframes = stream_of(pat_packet(SERVICE_PAT), pmt_packet(263, 709, SERVICE_PMT), packet(515, b'v'))
        self.box.files[1] = no_keyframes
        with patch.object(live, 'KEYFRAME_WAIT_SECONDS', 0):
            _, viewer = await self.manager.watch(lineup_channel())
            self.assertEqual(await collect(viewer, len(no_keyframes)), no_keyframes)

    async def test_early_end_resumes_with_a_range_request(self):
        data = stream_of(pat_packet(MULTIPLEX_PAT), *(packet(515, bytes([i])) for i in range(10)))
        self.box.files[1] = data
        self.box.cut_at[1] = 5 * PACKET_SIZE + 17  # not on a packet boundary
        _, viewer = await self.manager.watch(lineup_channel())
        received = await collect(viewer, len(data))
        self.assertEqual(received[PACKET_SIZE:], data[PACKET_SIZE:])  # nothing lost or repeated at the resume
        # from the last whole packet read (the box's null packets are not counted)
        self.assertIn((1, f'bytes={5 * PACKET_SIZE}-'), self.box.requests)

    async def test_next_programme_is_joined_by_pcr(self):
        self.fetch._guide = two_programme_guide(now_ms() + 1000)  # the next one is due: book it at once
        self.box.files[1] = stream_of(pat_packet(MULTIPLEX_PAT), pcr_packet(2310, 1000), packet(515, b'one'),
                                      pcr_packet(2310, 2000))
        self.box.files[2] = stream_of(pat_packet(MULTIPLEX_PAT), pcr_packet(2310, 1500), packet(515, b'overlap'),
                                      pcr_packet(2310, 2500), packet(515, b'two'))
        channel, viewer = await self.manager.watch(lineup_channel())
        first = await collect(viewer, 4 * PACKET_SIZE)
        self.assertEqual(read_pcr(first[-PACKET_SIZE:]), 2000)
        self.fetch.stopped_event(1).set()
        second = await collect(viewer, 2 * PACKET_SIZE)
        self.assertEqual(read_pcr(second[:PACKET_SIZE]), 2500)
        self.assertEqual(second[PACKET_SIZE:], packet(515, b'two', continuity=1))  # follows on from 'one'
        self.assertEqual([title for title, _ in self.fetch.booked], ['First', 'Second'])
        self.assertEqual(channel.programme.title, 'Second')
        for _ in range(50):
            if self.fetch.released:
                break
            await asyncio.sleep(0.02)
        self.assertEqual(self.fetch.released, [1])  # the finished recording is deleted straight away

    async def test_the_next_booking_is_retried_while_fetch_reconnects(self):
        self.fetch._guide = two_programme_guide(now_ms() + 1000)
        self.box.files[1] = stream_of(pat_packet(MULTIPLEX_PAT), pcr_packet(2310, 1000))
        self.box.files[2] = stream_of(pat_packet(MULTIPLEX_PAT), pcr_packet(2310, 2000), packet(515, b'two'))
        with self.assertLogs('fetchtv_pvr.live', 'WARNING') as logs:
            _, viewer = await self.manager.watch(lineup_channel())
            self.fetch.not_sent_next = 1
            await collect(viewer, 2 * PACKET_SIZE)
            self.fetch.stopped_event(1).set()
            second = await collect(viewer, 2 * PACKET_SIZE, seconds=2)
        self.assertEqual(read_pcr(second[:PACKET_SIZE]), 2000)
        self.assertEqual([title for title, _ in self.fetch.booked], ['First', 'Second'])
        self.assertTrue(any('connection to Fetch is down; retrying' in line for line in logs.output))

    async def test_connection_held_open_after_the_recording_stops(self):
        self.fetch._guide = two_programme_guide(now_ms() + 1000)
        self.box.files[1] = stream_of(pat_packet(MULTIPLEX_PAT), pcr_packet(2310, 1000))
        self.box.hold_open.add(1)
        self.box.files[2] = stream_of(pat_packet(MULTIPLEX_PAT), pcr_packet(2310, 2000), packet(515, b'two'))
        _, viewer = await self.manager.watch(lineup_channel())
        await collect(viewer, 2 * PACKET_SIZE)
        self.fetch.stopped_event(1).set()
        with patch.object(live, 'STOPPED_DRAIN_SECONDS', 0.1):
            second = await collect(viewer, 2 * PACKET_SIZE, seconds=2)
        self.assertEqual(read_pcr(second[:PACKET_SIZE]), 2000)

    async def test_a_silent_connection_is_reopened(self):
        self.box.files[1] = pat_packet(MULTIPLEX_PAT)
        self.box.hold_open.add(1)
        with patch.object(live, 'READ_TIMEOUT', 0.1):
            _, viewer = await self.manager.watch(lineup_channel())
            await collect(viewer, PACKET_SIZE)
            for _ in range(100):
                if len([r for r in self.box.requests if r[0] == 1]) >= 2:
                    break
                await asyncio.sleep(0.02)
        requests = [r for r in self.box.requests if r[0] == 1][:2]
        self.assertEqual(requests, [(1, 'bytes=0-'), (1, f'bytes={PACKET_SIZE}-')])

    async def test_next_booking_retries_then_gives_up(self):
        self.fetch._guide = two_programme_guide(now_ms() + 1000)
        self.box.files[1] = pat_packet(MULTIPLEX_PAT)
        self.fetch.stopped_event(1).set()
        self.fetch.fail_next = 0
        _, viewer = await self.manager.watch(lineup_channel())
        self.fetch.fail_next = 1000
        with patch.object(live, 'NEXT_BOOKING_GRACE', 0.2), self.assertLogs('fetchtv_pvr.live', 'ERROR'):
            received = await collect(viewer, 10 ** 9, seconds=5)
        self.assertEqual(Pat.parse(received[:PACKET_SIZE]).programs, [(709, 263)])  # then the stream ended
        await asyncio.sleep(0.05)
        self.assertEqual(self.manager.channels, [])
        self.assertEqual(self.fetch.released, [1])

    async def test_a_booking_never_recorded_holds_off_new_channels(self):
        self.box.not_found[1] = 1000
        with patch.object(live, 'PLAYABLE_TIMEOUT', 0.1), self.assertLogs('fetchtv_pvr.live', 'WARNING'):
            _, viewer = await self.manager.watch(lineup_channel())
            self.assertEqual(await collect(viewer, 1), b'')
        await asyncio.sleep(0.05)
        self.assertTrue(self.manager.stuck)
        with self.assertRaises(TunersBusy):
            await self.manager.watch(lineup_channel(number='30', channel_id='other'))
        self.assertEqual(len(self.fetch.booked), 1, 'nothing more booked')
        self.manager.stuck_until = 0
        self.assertFalse(self.manager.stuck)

    async def test_http_error_stops_the_channel(self):
        self.box.not_found[1] = 1000
        with patch.object(live, 'PLAYABLE_TIMEOUT', 0.1), self.assertLogs('fetchtv_pvr.live', 'ERROR'):
            _, viewer = await self.manager.watch(lineup_channel())
            self.assertEqual(await collect(viewer, 1), b'')
        await asyncio.sleep(0.05)
        self.assertEqual(self.manager.channels, [])


class ManagerTests(LiveTestCase):
    async def test_viewers_share_a_channel_and_it_stops_when_idle(self):
        self.box.files[1] = pat_packet(MULTIPLEX_PAT) * 3
        first, second = await asyncio.gather(self.manager.watch(lineup_channel()),
                                             self.manager.watch(lineup_channel()))
        self.assertIs(first[0], second[0])
        self.assertEqual(first[0].viewer_count, 2)
        self.assertEqual(len(self.fetch.booked), 1)
        first[0].remove_viewer(first[1])
        self.assertEqual(self.manager.channels, [first[0]])
        first[0].remove_viewer(second[1])
        await asyncio.sleep(0.1)
        self.assertEqual(self.manager.channels, [])
        self.assertEqual(self.fetch.released, [1])
        self.assertEqual(json.loads(self.state_file.read_text())['recordings'], [])

    async def test_a_returning_viewer_cancels_the_idle_stop(self):
        self.manager.idle_seconds = 0.2
        self.box.files[1] = pat_packet(MULTIPLEX_PAT)
        channel, viewer = await self.manager.watch(lineup_channel())
        channel.remove_viewer(viewer)
        again, _ = await self.manager.watch(lineup_channel())
        await asyncio.sleep(0.3)
        self.assertIs(again, channel)
        self.assertEqual(self.manager.channels, [channel])

    def record_order(self, release_seconds: float = 0.0) -> list[str]:
        """Note bookings and releases in order (releases taking a while, as the box's do)"""
        order: list[str] = []
        book, release = self.fetch.book, self.fetch.release

        async def booking(channel, programme, **kwargs):
            result = await book(channel, programme, **kwargs)
            order.append(f'book {result.recording_id}')
            return result

        async def releasing(bookings):
            await asyncio.sleep(release_seconds)
            left = await release(bookings)
            order.extend(f'release {b.recording_id}' for b in bookings)
            return left

        self.fetch.book, self.fetch.release = booking, releasing
        return order

    async def test_an_idle_channel_gives_its_tuner_to_a_new_one(self):
        self.manager.idle_seconds = 60
        order = self.record_order(release_seconds=0.05)
        first, viewer = await self.manager.watch(lineup_channel())
        first.remove_viewer(viewer)
        self.assertTrue(first.idle)
        second, _ = await self.manager.watch(lineup_channel(number='30', channel_id='other'))
        self.assertEqual(self.manager.channels, [second])
        self.assertEqual(order, ['book 1', 'release 1', 'book 2'])

    async def test_channels_in_use_or_starting_keep_their_tuners(self):
        self.manager.tuner_count = 3
        await self.manager.watch(lineup_channel())
        starting = await self.manager._start(lineup_channel(number='30', channel_id='other'))  # no viewer yet
        self.assertFalse(starting.idle)
        await self.manager.watch(lineup_channel(number='40', channel_id='third'))
        self.assertEqual(len(self.manager.channels), 3)
        self.assertEqual(self.fetch.released, [])

    async def test_a_channel_starts_again_only_once_its_release_is_done(self):
        order = self.record_order(release_seconds=0.05)
        first, viewer = await self.manager.watch(lineup_channel())
        first.remove_viewer(viewer)
        stopping = asyncio.ensure_future(self.manager.stop(first))
        await asyncio.sleep(0)
        again, _ = await self.manager.watch(lineup_channel())
        await stopping
        self.assertIsNot(again, first)
        self.assertEqual(order, ['book 1', 'release 1', 'book 2'])
        await self.manager.stop(first)  # stopping a stopped channel again is harmless
        self.assertEqual(order.count('release 1'), 1)

    async def test_tuner_limit(self):
        self.manager.tuner_count = 1
        await self.manager.watch(lineup_channel())
        with self.assertRaises(TunersBusy):
            await self.manager.watch(lineup_channel(number='30', channel_id='other'))

    async def test_no_programme_in_the_guide(self):
        self.fetch._guide = Guide(epg({}))
        with self.assertRaises(NoProgramme):
            await self.manager.watch(lineup_channel())
        self.fetch._guide = None
        with self.assertRaises(NoProgramme):
            await self.manager.watch(lineup_channel())
        self.assertEqual(self.manager.channels, [])

    async def test_leftover_recordings_are_released_at_start(self):
        self.state_file.write_text(json.dumps({'recordings': [{'recording_id': 9, 'program_id': '3'}]}))
        manager = LiveManager(self.fetch, 2, 0, self.state_file)
        await manager.open()
        await manager.close()
        self.assertEqual(self.fetch.released, [9])
        self.assertEqual(json.loads(self.state_file.read_text())['recordings'], [])

    def saved(self) -> list[int]:
        return [r['recording_id'] for r in json.loads(self.state_file.read_text())['recordings']]

    async def test_an_unconfirmed_release_is_kept_and_released_again(self):
        self.fetch.not_deleting.add(1)
        channel, viewer = await self.manager.watch(lineup_channel())
        channel.remove_viewer(viewer)
        await asyncio.sleep(0.1)
        self.assertEqual((self.manager.unreleased_ids, self.saved(), self.manager.temporary_ids), ({1}, [1], {1}))
        self.fetch.connected = False
        await self.manager.sweep()
        self.assertEqual(self.fetch.released, [1], 'nothing sent while not connected')
        self.fetch.connected = True
        await self.manager.sweep()
        self.assertEqual(self.manager.unreleased_ids, {1}, 'still not confirmed')
        self.fetch.not_deleting.clear()
        await self.manager.sweep()
        self.assertEqual((self.fetch.released, self.manager.unreleased_ids, self.saved()), ([1, 1, 1], set(), []))

    async def test_a_failed_release_is_kept(self):
        async def broken(_bookings):
            raise FetchError('Not connected')
        self.fetch.release = broken
        channel, _ = await self.manager.watch(lineup_channel())
        with self.assertLogs('fetchtv_pvr.live', 'ERROR'):
            await self.manager.stop(channel)
        self.assertEqual((self.manager.unreleased_ids, self.saved()), ({1}, [1]))

    async def test_the_sweep_runs_by_itself(self):
        manager = LiveManager(self.fetch, 2, 0, self.state_file)
        await manager.open(sweep_seconds=0.01)
        self.fetch.not_deleting.add(9)
        await manager.release([Booking(9, '3', 'u', owned=True)])
        self.fetch.not_deleting.clear()
        for _ in range(100):
            if not manager.unreleased_ids:
                break
            await asyncio.sleep(0.01)
        await manager.close()
        self.assertEqual(manager.unreleased_ids, set())

    async def test_a_broken_sweep_is_logged_and_goes_on(self):
        manager = LiveManager(self.fetch, 2, 0, self.state_file)
        calls = []

        async def broken():
            calls.append(1)
            raise FetchError('Not connected')
        manager.sweep = broken
        with self.assertLogs('fetchtv_pvr.live', 'ERROR'):
            await manager.open(sweep_seconds=0.01)
            await asyncio.sleep(0.05)
        await manager.close()
        self.assertGreater(len(calls), 1)

    async def test_reusing_a_recording_being_released_makes_it_live_tvs_again(self):
        self.fetch.not_deleting.add(1)
        channel, _ = await self.manager.watch(lineup_channel())
        await self.manager.stop(channel)
        reused = Booking(1, '1', 'u', owned=False)  # the box still records it: book() found it as existing
        self.assertEqual(self.manager.claim(reused), Booking(1, '1', 'u', owned=True))
        self.assertEqual(self.manager.unreleased_ids, set())
        users = Booking(5, '7', 'u', owned=False)
        self.assertIs(self.manager.claim(users), users, "the user's own recording stays theirs")

    async def test_exit_while_next_booking_is_in_flight(self):
        self.fetch._guide = two_programme_guide(now_ms() + MINUTE)
        sent, confirm = asyncio.Event(), asyncio.Event()
        real_book = self.fetch.book

        async def delayed(channel, programme, **kwargs):
            booking = await real_book(channel, programme, **kwargs)
            if booking.program_id == '2':
                sent.set()
                await confirm.wait()
            return booking

        self.fetch.book = delayed
        channel, _ = await self.manager.watch(lineup_channel())
        await asyncio.wait_for(sent.wait(), 2)
        stopping = asyncio.create_task(self.manager.stop(channel))
        try:
            await asyncio.sleep(0.05)
            self.assertFalse(stopping.done())
            state = json.loads(self.state_file.read_text())
            self.assertEqual([item['program_id'] for item in state['pending']], ['2'])
        finally:
            confirm.set()
            await asyncio.wait_for(stopping, 2)
        self.assertCountEqual(self.fetch.released, [1, 2])
        self.assertEqual(json.loads(self.state_file.read_text()), {'recordings': [], 'pending': []})

    async def test_unconfirmed_next_booking_found_on_exit(self):
        channel, _ = await self.manager.watch(lineup_channel())
        self.fetch.unconfirmed_next = 1
        following = self.fetch.guide().programmes(500001)[1]
        with self.assertRaises(BookingFailed):
            await channel._book(following)
        self.fetch.late['2'] = 77
        await self.manager.stop(channel)
        self.assertEqual(self.fetch.released, [1, 77])
        self.assertEqual(json.loads(self.state_file.read_text())['pending'], [])

    async def test_unconfirmed_request_survives_restart_and_is_reconciled(self):
        self.fetch.unconfirmed_next = 1
        with self.assertRaises(BookingFailed):
            await self.manager.watch(lineup_channel())
        self.fetch.late['1'] = 54
        restarted = LiveManager(self.fetch, 2, 0, self.state_file)
        await restarted.open()
        await restarted.close()
        self.assertEqual(self.fetch.released, [54])
        self.assertEqual(json.loads(self.state_file.read_text())['pending'], [])

    async def test_rejected_request_does_not_leave_an_intent(self):
        self.fetch.fail_next = 1
        with self.assertRaises(BookingFailed):
            await self.manager.watch(lineup_channel())
        self.assertEqual(json.loads(self.state_file.read_text())['pending'], [])

    async def test_kept_live_recording_not_released_on_restart(self):
        self.manager.track(Booking(47, '2', 'u', owned=True))
        self.fetch.on_keep(47)
        self.assertEqual(self.saved(), [])

    async def test_a_booking_the_box_takes_late_is_removed(self):
        self.fetch.unconfirmed_next = 1
        with self.assertRaises(BookingFailed):
            await self.manager.watch(lineup_channel())
        program_id = self.fetch.guide().at(500001, now_ms()).program_id
        await self.manager.sweep()
        self.assertEqual(self.fetch.released, [], 'not taken yet')
        self.fetch.late[str(program_id)] = 77
        with self.assertLogs('fetchtv_pvr.live', 'WARNING'):
            await self.manager.sweep()
        self.assertEqual((self.fetch.released, self.manager.unreleased_ids), ([77], set()))
        await self.manager.sweep()
        self.assertEqual(self.fetch.released, [77], 'looked for once only')

    async def test_a_late_booking_is_looked_for_until_its_programme_ends(self):
        self.manager._late['3'] = PendingBooking('3', 'x', 'box', 0, now_ms() - 1, [])
        self.fetch.late['3'] = 77
        await self.manager.sweep()
        self.assertEqual((self.fetch.released, self.manager._late), ([], {}))

    async def test_a_late_booking_that_live_tv_booked_again_is_left_alone(self):
        self.fetch.unconfirmed_next = 1
        with self.assertRaises(BookingFailed):
            await self.manager.watch(lineup_channel())
        program_id = str(self.fetch.guide().at(500001, now_ms()).program_id)
        channel, _ = await self.manager.watch(lineup_channel())  # booked properly this time: recording 1
        self.assertEqual(self.manager._late, {}, 'booked: no longer looked for')
        self.manager._late[program_id] = PendingBooking(program_id, 'x', 'box', 0, now_ms() + 60_000, [])
        self.fetch.late[program_id] = 1
        await self.manager.sweep()
        self.assertEqual((self.fetch.released, self.manager._late), ([], {}))
        self.assertEqual(self.manager.channels, [channel])

    async def test_unconfirmed_leftovers_stay_in_the_state_file(self):
        self.state_file.write_text(json.dumps({'recordings': [{'recording_id': 9, 'program_id': '3'}]}))
        self.fetch.not_deleting.add(9)
        manager = LiveManager(self.fetch, 2, 0, self.state_file)
        await manager.open()
        self.assertEqual((manager.unreleased_ids, self.saved()), ({9}, [9]))
        await manager.close()

    async def test_unreadable_state_is_ignored(self):
        self.state_file.write_text('{not json')
        manager = LiveManager(self.fetch, 2, 0, self.state_file)
        with self.assertLogs('fetchtv_pvr.live', 'WARNING'):
            await manager.open()
        await manager.close()
        self.assertEqual(self.fetch.released, [])


SERVICE_PAT = [(709, 263)]  # as the channel rewrites it
SERVICE_PMT = [(0x1B, 515), (0x03, 652)]


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def gop(number: int, frames: int = 3) -> bytes:
    """One keyframe interval: PAT, PMT, a keyframe, other video and audio"""
    return stream_of(pat_packet(SERVICE_PAT, continuity=number), pmt_packet(263, 709, SERVICE_PMT, continuity=number),
                     keyframe_packet(515, bytes([number])), *(packet(652 if i % 2 else 515) for i in range(frames)))


class StartPointTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.starts = StartPoints(self.clock)

    def test_a_start_is_a_keyframe_after_the_latest_pat_and_pmt(self):
        self.assertIsNone(self.starts.feed(packet(515) + keyframe_packet(515)))  # no PAT or PMT seen yet
        data = gop(4)
        offset, prefix = self.starts.feed(data)
        self.assertEqual(offset, 2 * PACKET_SIZE)
        self.assertEqual(prefix, data[:2 * PACKET_SIZE])
        self.assertEqual(self.starts.video_pid, 515)
        self.assertEqual(self.starts.backlog(), data)

    def test_backlog_starts_at_the_newest_keyframe_old_enough(self):
        for number in range(8):  # one keyframe interval a second
            self.starts.feed(gop(number))
            self.clock.now += 1
        backlog = self.starts.backlog()
        # the last feed was at 1007; the newest piece at least 6 s old arrived at 1001
        self.assertEqual(backlog, gop(1)[:2 * PACKET_SIZE] + b''.join(gop(n) for n in range(1, 8))[2 * PACKET_SIZE:])

    def test_backlog_is_kept_within_its_size_limit(self):
        with patch.object(live, 'MAX_BACKLOG_BYTES', 3 * len(gop(0))):
            for number in range(5):
                self.starts.feed(gop(number))
            self.assertEqual(self.starts.backlog(), b''.join(gop(n) for n in range(2, 5)))
            self.starts.feed(packet(515) * 20)  # one long keyframe interval: nothing is kept
            self.assertEqual(self.starts.backlog(), b'')

    def test_no_video_means_no_starts(self):
        data = stream_of(pat_packet(SERVICE_PAT), pmt_packet(263, 709, [(0x03, 652)]), keyframe_packet(652))
        self.assertIsNone(self.starts.feed(data))
        self.assertIsNone(self.starts.video_pid)
        self.assertEqual(self.starts.backlog(), b'')

    def test_a_new_service_forgets_the_video(self):
        self.starts.feed(gop(0))
        self.starts.feed(pat_packet([(710, 264)]))
        self.assertIsNone(self.starts.video_pid)


class ViewerTests(unittest.IsolatedAsyncioTestCase):
    async def test_starts_where_it_is_told_after_its_prefix(self):
        viewer = Viewer()
        self.assertTrue(viewer.offer(packet(515), None))
        self.assertTrue(viewer.queue.empty())
        data = packet(515) + keyframe_packet(515)
        viewer.offer(data, (PACKET_SIZE, b'prefix'))
        self.assertEqual(viewer.queue.get_nowait(), b'prefix' + keyframe_packet(515))
        viewer.offer(packet(1), (0, b'ignored once started'))
        self.assertEqual(viewer.queue.get_nowait(), packet(1))

    async def test_slow_viewer_is_closed(self):
        with patch.object(live, 'VIEWER_QUEUE_CHUNKS', 2):
            viewer = Viewer()
        viewer.started = True
        self.assertTrue(viewer.offer(b'a', None))
        self.assertTrue(viewer.offer(b'b', None))
        self.assertFalse(viewer.offer(b'c', None))
        self.assertTrue(viewer.closed)
        self.assertFalse(viewer.offer(b'd', None))
        self.assertEqual([chunk async for chunk in viewer.chunks()], [b'b'])
        viewer.close()  # closing twice is harmless

    async def test_first_pat_offset(self):
        self.assertIsNone(first_pat_offset(packet(515) * 2))
        self.assertEqual(first_pat_offset(packet(515) + pat_packet(MULTIPLEX_PAT)), PACKET_SIZE)
        self.assertEqual([packet_pid(p) for p in iter_packets(packet(1) + packet(2))], [1, 2])

    async def test_live_error_is_a_runtime_error(self):
        self.assertTrue(issubclass(LiveError, RuntimeError))


if __name__ == '__main__':
    unittest.main()
