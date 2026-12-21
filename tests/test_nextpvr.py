import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase

from fetchtv_pvr import fetch, nextpvr
from fetchtv_pvr.artwork import Facts
from fetchtv_pvr.config import Settings
from fetchtv_pvr.fetch import FetchService, now_ms
from fetchtv_pvr.ids import IdMap
from fetchtv_pvr.live import LiveManager
from fetchtv_pvr.nextpvr import NextPvr, Sessions
from fetchtv_pvr.web import create_app
from tests.fakes import FakeClient, epg, lineup_channel, row, series_tag
from tests.test_live import FakeBoxServer, collect, gop
from tests.test_playback import FakeBox, recording

PIN = '4321'
HOUR = 3_600_000


def md5(text: str) -> str:
    return hashlib.md5(text.encode(), usedforsecurity=False).hexdigest()


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.sessions = Sessions(PIN, self.clock)

    def login(self, pin=PIN, remote='192.0.2.5'):
        sid, salt = self.sessions.initiate('jellyfin', remote)
        return sid, self.sessions.login(sid, md5(f':{md5(pin)}:{salt}'), remote)

    def test_login_with_the_pin(self):
        sid, ok = self.login()
        self.assertTrue(ok)
        self.assertTrue(self.sessions.valid(sid))

    def test_wrong_pin_and_unknown_sessions(self):
        with self.assertLogs('fetchtv_pvr.nextpvr', 'WARNING'):
            sid, ok = self.login('0000')
        self.assertFalse(ok)
        self.assertFalse(self.sessions.valid(sid))
        self.assertFalse(self.sessions.valid(None))
        self.assertFalse(self.sessions.login('no-such-session', 'x', '192.0.2.5'))

    def test_repeated_wrong_pins_lock_the_address_out_for_a_while(self):
        with self.assertLogs('fetchtv_pvr.nextpvr', 'WARNING'):
            for _ in range(nextpvr.LOGIN_FAILURES):
                self.login('9999')
        self.assertFalse(self.login()[1])  # even the right PIN, for now
        self.assertTrue(self.login(remote='192.0.2.6')[1])  # other addresses are not affected
        self.clock.now += nextpvr.LOGIN_LOCKOUT_SECONDS
        self.assertTrue(self.login()[1])

    def test_failures_spread_out_in_time_do_not_lock_out(self):
        with self.assertLogs('fetchtv_pvr.nextpvr', 'WARNING'):
            for _ in range(nextpvr.LOGIN_FAILURES * 2):
                self.login('9999')
                self.clock.now += nextpvr.LOGIN_LOCKOUT_SECONDS
        self.assertTrue(self.login()[1])

    def test_idle_sessions_expire(self):
        sid, _ = self.login()
        self.clock.now += nextpvr.SESSION_IDLE_SECONDS + 1
        self.assertFalse(self.sessions.valid(sid))
        self.sessions.initiate('jellyfin', None)  # expired ones are dropped
        self.assertNotIn(sid, self.sessions._sessions)

    def test_the_number_of_sessions_is_limited(self):
        first, _ = self.login()
        for _ in range(nextpvr.MAX_SESSIONS):
            self.clock.now += 1
            self.sessions.initiate('jellyfin', None)
        self.assertNotIn(first, self.sessions._sessions)
        self.assertEqual(len(self.sessions._sessions), nextpvr.MAX_SESSIONS)


class SavedSessionTests(unittest.TestCase):
    """Logged-in sessions survive a restart"""

    def setUp(self):
        self.clock = Clock()
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name) / 'nextpvr-sessions.json'

    def sessions(self, pin=PIN) -> Sessions:
        return Sessions(pin, self.clock, self.path)

    def login(self, sessions: Sessions) -> str:
        sid, salt = sessions.initiate('jellyfin', '192.0.2.5')
        self.assertTrue(sessions.login(sid, md5(f':{md5(PIN)}:{salt}'), '192.0.2.5'))
        return sid

    def test_a_logged_in_session_is_valid_after_a_restart(self):
        first = self.sessions()
        sid = self.login(first)
        waiting, _ = first.initiate('not logged in', None)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        restarted = self.sessions()
        self.assertTrue(restarted.valid(sid))
        self.assertFalse(restarted.valid(waiting))
        self.assertNotIn(PIN, self.path.read_text())

    def test_use_is_written_down_now_and_then(self):
        first = self.sessions()
        sid = self.login(first)
        self.clock.now += nextpvr.SESSION_IDLE_SECONDS - 10
        self.assertTrue(first.valid(sid))  # long enough since the last save: saved again
        self.clock.now += 20
        self.assertTrue(self.sessions().valid(sid))  # still within the idle limit, as of that use

    def test_a_new_pin_logs_everyone_out(self):
        sid = self.login(self.sessions())
        with self.assertLogs('fetchtv_pvr.nextpvr', 'INFO'):
            self.assertFalse(self.sessions('2468').valid(sid))

    def test_expired_and_dropped_sessions_are_not_kept(self):
        first = self.sessions()
        old = self.login(first)
        self.clock.now += nextpvr.SESSION_IDLE_SECONDS + 1
        newer = self.login(first)  # logging in drops the expired one
        self.assertEqual(list(json.loads(self.path.read_text())['sessions']), [newer])
        self.assertFalse(self.sessions().valid(old))
        self.clock.now += 1
        with patch.object(nextpvr, 'MAX_SESSIONS', 1):
            first.initiate('another', None)  # the limit pushes the logged-in one out
        self.assertEqual(json.loads(self.path.read_text())['sessions'], {})

    def test_an_expired_saved_session_is_not_loaded(self):
        sid = self.login(self.sessions())
        self.clock.now += nextpvr.SESSION_IDLE_SECONDS + 1
        self.assertFalse(self.sessions().valid(sid))

    def test_an_unreadable_file_is_ignored(self):
        for text in ('not json', '{"pin": "x"}', '[1]'):
            self.path.write_text(text)
            with self.assertLogs('fetchtv_pvr.nextpvr', 'INFO'):
                self.assertFalse(self.sessions().valid('anything'))
        fingerprint = Sessions(PIN, self.clock)._fingerprint
        self.path.write_text(json.dumps({'pin': fingerprint, 'sessions': {'s': {'salt': 1}}}))
        with self.assertLogs('fetchtv_pvr.nextpvr', 'WARNING'):
            self.assertFalse(self.sessions().valid('s'))

    def test_a_failed_save_is_logged(self):
        self.path.mkdir()  # a directory where the file should be
        with self.assertLogs('fetchtv_pvr.nextpvr', 'WARNING'):
            sessions = self.sessions()
            sid = self.login(sessions)
        self.assertTrue(sessions.valid(sid))  # still logged in for now


class StubLive:
    def __init__(self):
        self.temporary: set[int] = set()
        self.http: aiohttp.ClientSession | None = None
        self.channels = []
        self.stuck = False
        self.unreleased_ids: set[int] = set()

    @property
    def temporary_ids(self):
        return set(self.temporary)


class StubArtwork:
    """Artwork.facts: the given facts for every title, and the hints it was asked with"""

    def __init__(self, facts):
        self.answer = facts
        self.asked = []

    def facts(self, title, hint):
        self.asked.append((title, hint))
        return self.answer


class ApiTests(AioHTTPTestCase):
    async def get_application(self):
        start = now_ms()
        self.start_s = start // 1000
        guide = epg({'500001': [row(1, 'Now', start - HOUR, start + HOUR, series_no='2', episode_no='3',
                                    episode_title='Pilot', rating=40),
                                row(2, 'Later', start + HOUR, start + 2 * HOUR, series_link='S9'),
                                row(3, 'Done', start - 3 * HOUR, start - HOUR)],
                     '700001': [row(4, 'Elsewhere', start, start + HOUR)]})
        self.client_fake = FakeClient(guide=guide)
        self.box_fake = self.client_fake.box
        self.service = FetchService(Settings.from_env({'ACTIVATION_CODE': 'c', 'PIN': 'p'}),
                                    client_factory=lambda: self.client_fake)
        await self.service.start()
        self.folder = tempfile.TemporaryDirectory()
        self.settings = Settings.from_env({'ACTIVATION_CODE': 'c', 'PIN': 'p', 'NEXTPVR': 'yes',
                                           'NEXTPVR_PIN': PIN, 'DATA_DIR': self.folder.name})
        self.live = StubLive()
        self.channels = [lineup_channel(), lineup_channel('30', 'Thirty', '70000001', 700001, None)]
        self.api = NextPvr(self.settings, self.service, self.live, self.channels)
        self.player = FakeBox(recording(20))
        app = create_app(self.settings, self.service, self.live, self.channels, self.api)
        app.router.add_get('/web/{disk}.mpg', self.player.handle)
        return app

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.live.http = aiohttp.ClientSession(auto_decompress=False)
        self.addAsyncCleanup(self.live.http.close)
        self.addCleanup(self.folder.cleanup)
        self.sid = await self.login()

    async def call(self, method, sid=True, **params):
        query = {'method': method, **({'sid': self.sid} if sid is True else ({'sid': sid} if sid else {})),
                 **{k: str(v) for k, v in params.items()}}
        async with self.client.get('/service', params=query) as response:
            self.assertEqual(response.status, 200)
            return await response.json()

    async def login(self):
        keys = await self.call('session.initiate', sid=None, ver='1.0', device='jellyfin')
        answer = await self.call('session.login', sid=keys['sid'], md5=md5(f":{md5(PIN)}:{keys['salt']}"))
        self.assertEqual(answer['stat'], 'ok')
        return keys['sid']

    def add(self, recording_id, program_id, **fields):
        fields.setdefault('dlna_url', str(self.server.make_url(f'/web/{recording_id}')))
        return self.box_fake.add_recording(recording_id, program_id, **fields)

    async def event_id(self, title, channel_number=1):
        listings = (await self.call('channel.listings', channel_id=channel_number))['listings']
        return next(item['id'] for item in listings if item['name'] == title)

    # ---- sessions ----
    async def test_sessions(self):
        self.assertEqual((await self.call('session.valid'))['stat'], 'ok')
        self.assertEqual((await self.call('session.valid', sid='nope'))['code'], 8)
        answer = await self.call('channel.list', sid='nope')
        self.assertEqual((answer['stat'], answer['code']), ('fail', 8))
        self.assertEqual((await self.call('channel.list', sid=None))['stat'], 'fail')
        with self.assertLogs('fetchtv_pvr.nextpvr', 'WARNING'):
            answer = await self.call('session.login', sid=self.sid, md5='0' * 32)
        self.assertEqual(answer['stat'], 'fail')

    async def test_calls_are_logged(self):
        with self.assertLogs('fetchtv_pvr.nextpvr', 'DEBUG') as logs:
            await self.call('recording.lastupdated')
            await self.call('recording.delete', recording_id=99999)
            await self.call('channel.list', sid='nope')
        self.assertIn("DEBUG:fetchtv_pvr.nextpvr:NextPVR recording.lastupdated {} from 127.0.0.1", logs.output)
        self.assertIn("INFO:fetchtv_pvr.nextpvr:NextPVR recording.delete {'recording_id': '99999'} from 127.0.0.1",
                      logs.output)
        self.assertIn('INFO:fetchtv_pvr.nextpvr:NextPVR channel.list from 127.0.0.1 refused: not logged in',
                      logs.output)
        with self.assertLogs('fetchtv_pvr.nextpvr', 'DEBUG') as logs:
            await self.login()
        self.assertFalse(any('md5' in line or PIN in line for line in logs.output), 'no login digest or PIN')

    async def test_unknown_method(self):
        answer = await self.call('system.space')
        self.assertEqual((answer['stat'], answer['msg']), ('fail', 'Unknown method system.space'))

    async def test_settings(self):
        settings = await self.call('setting.list')
        self.assertEqual(settings['nextPVRVersion'], nextpvr.API_VERSION)
        self.assertTrue(settings['showNewInGuide'])
        self.assertEqual(await self.call('setting.get', key='/Settings/General/ArtworkFromSchedulesDirect'),
                         {'stat': 'ok', 'value': 'false'})  # no TMDB artwork here
        self.assertEqual(await self.call('setting.get', key='/Settings/General/Other'), {'stat': 'ok', 'value': ''})

    # ---- channels and guide ----
    async def test_channels(self):
        channels = (await self.call('channel.list'))['channels']
        self.assertEqual(channels[0], {'channelId': 1, 'channelNumber': 20, 'channelMinor': 0,
                                       'channelNumberFormated': '20', 'channelType': 1, 'channelName': 'ABC TV HD',
                                       'channelDetails': 'ABC TV HD', 'channelIcon': True})
        self.assertEqual((channels[1]['channelId'], channels[1]['channelNumber']), (2, 30))

    async def test_channel_icon_redirects_to_the_logo(self):
        await self.call('channel.list')
        async with self.client.get('/service', params={'method': 'channel.icon', 'channel_id': '1'},
                                   allow_redirects=False) as response:
            self.assertEqual((response.status, response.headers['Location']), (302, 'http://logo'))
        async with self.client.get('/service', params={'method': 'channel.icon', 'channel_id': '99'}) as response:
            self.assertEqual(response.status, 404)
        async with self.client.get('/service', params={'method': 'channel.show.artwork', 'name': 'x'}) as response:
            self.assertEqual(response.status, 404)

    async def test_listings(self):
        await self.call('channel.list')
        listings = (await self.call('channel.listings', channel_id=1))['listings']
        self.assertEqual([item['name'] for item in listings], ['Done', 'Now', 'Later'])
        now = listings[1]
        self.assertEqual((now['subtitle'], now['season'], now['episode'], now['rating'], now['genres']),
                         ('Pilot', 2, 3, 'PG', ['Drama']))
        self.assertEqual((now['description'], now['end'] - now['start']), ('A synopsis', 7200))
        window = await self.call('channel.listings', channel_id=1, start=self.start_s, end=self.start_s + 60)
        self.assertEqual([item['name'] for item in window['listings']], ['Now'])

    async def test_listings_show_what_is_scheduled(self):
        await self.call('channel.list')
        self.add(500, 2, future=True)
        later = next(i for i in (await self.call('channel.listings', channel_id=1))['listings']
                     if i['name'] == 'Later')
        self.assertEqual(later['recordingStatus'], 'pending')
        self.assertEqual(later['recordingId'], self.api.ids.number('recording', 500))

    async def test_listings_errors(self):
        self.assertEqual((await self.call('channel.listings', channel_id=99))['msg'], 'Unknown channel')
        await self.call('channel.list')
        self.client_fake.epg = {}
        self.service._guide = None
        self.assertEqual((await self.call('channel.listings', channel_id=1))['msg'], 'The guide has not loaded yet')

    # ---- recordings ----
    async def test_cancelled_live_prebooking_does_not_reappear_as_failed(self):
        self.add(501, 2, future=True, size=0, record_start=now_ms() + HOUR)
        self.box_fake.delete_reply = False  # no file was ever made
        self.assertEqual(await self.service.release([fetch.Booking(501, '2', '', owned=True)]), [])
        self.box_fake.recordings.future.pop(501)
        self.box_fake.recordings.items[501].record_start = now_ms() - 1
        self.assertEqual((await self.call('recording.list'))['recordings'], [])

    async def test_recording_list_and_filters(self):
        self.add(101, 1, future=False, name='Ready', season='2', episode='5', episode_title='Five')
        self.add(102, 2, future=True, name='Pending')
        self.add(103, 1, future=False, active=True, name='Recording')
        self.add(104, 1, future=False, name='Empty', size=0)
        self.add(105, 1, future=False, name='Deleted on the box', pending_delete=True)
        self.add(106, 2, future=False, name='Cancelled', record_start=now_ms() + HOUR)
        self.add(107, 1, future=False, name='Live TV')
        self.live.temporary.add(107)
        self.service.deleted.add(108)
        self.add(108, 1, future=False, name='Deleted here')

        async def names(**params):
            return sorted(r['name'] for r in (await self.call('recording.list', **params))['recordings'])
        self.assertEqual(await names(filter='ready'), ['Ready'])  # not until it has finished
        self.assertEqual(await names(filter='pending'), ['Pending'])
        self.assertEqual(await names(filter='recording'), ['Recording'])
        self.assertEqual(await names(filter='failed'), ['Empty'])
        self.assertEqual(await names(), ['Empty', 'Pending', 'Ready', 'Recording'])
        number = self.api.ids.number('recording', 101)
        self.assertEqual(await names(recording_id=number), ['Ready'])
        self.assertEqual(await names(recording_id=9999), [])

    async def test_recording_fields(self):
        self.box_fake.recordings.series.append(series_tag('S9'))
        self.add(101, 1, future=False, name='Drama', season='2', episode='5', episode_title='Five', series_id='S9',
                 channel_id='50000001', view_count=1)
        await self.call('channel.list')
        item = (await self.call('recording.list'))['recordings'][0]
        self.assertEqual((item['name'], item['subtitle'], item['season'], item['episode']), ('Drama', 'Five', 2, 5))
        self.assertEqual((item['startTime'], item['duration'], item['prePadding'], item['postPadding']),
                         (1000, 3600, 3, 5))
        self.assertEqual((item['status'], item['channelId'], item['played'], item['file']),
                         ('ready', 1, True, '101.ts'))
        self.assertEqual((item['recurring'], item['recurringParent']), (True, self.api.ids.number('recurring', 'S9')))

    async def test_tmdb_facts_in_listings_and_recordings(self):
        movie = StubArtwork(Facts(movie=True, year=2008, genres=('Thriller', 'drama'), overview='A CIA agent.'))
        guide = self.service.guide()
        now = next(p for p in guide.programmes(500001) if p.title == 'Now')
        item = self.api.listing_json(self.channels[0], now, {}, movie)
        self.assertEqual((item['genres'], item['year'], item['description']),
                         (['Drama', 'Movie', 'Thriller'], 2008, 'A synopsis'))  # the guide's own text first
        self.assertEqual(movie.asked[0][1].episodic, True)
        with patch.object(type(now), 'synopsis', property(lambda _self: '')):
            self.assertEqual(self.api.listing_json(self.channels[0], now, {}, movie)['description'], 'A CIA agent.')
        plain = self.api.listing_json(self.channels[0], now, {}, StubArtwork(None))
        self.assertEqual((plain['genres'], 'year' in plain, plain['description']), (['Drama'], False, 'A synopsis'))

        self.add(101, 1, future=False, name='Body Of Lies', description='')
        recording = self.api.recordings()[0]
        item = self.api.recording_json(recording, movie)
        self.assertEqual((item['genres'], item['year'], item['desc']),
                         (['Movie', 'Thriller', 'drama'], 2008, 'A CIA agent.'))
        self.assertEqual(movie.asked[-1][0], 'Body Of Lies')
        self.assertEqual((movie.asked[-1][1].episodic, movie.asked[-1][1].minutes), (False, 60))
        plain = self.api.recording_json(recording)
        self.assertEqual((plain['genres'], 'year' in plain), ([], False))

    async def test_a_recording_on_another_id_of_a_lineup_channel_uses_the_lineup_channel(self):
        self.box_fake.dvb_channels['50000009'] = SimpleNamespace(epg_id=500001)
        self.add(101, 1, future=False, channel_id='50000009')
        self.add(102, 1, future=False, channel_id='80000001')  # not in the lineup at all
        await self.call('channel.list')
        items = {r['id']: r['channelId'] for r in (await self.call('recording.list'))['recordings']}
        self.assertEqual(items[self.api.ids.number('recording', 101)], 1)
        self.assertNotIn(items[self.api.ids.number('recording', 102)], (1, 2))

    async def test_last_updated(self):
        self.service.changed_at = 1234
        self.assertEqual(await self.call('recording.lastupdated', ignore_resume='true'),
                         {'stat': 'ok', 'last_update': 1234})

    async def test_record_inside_player_keeps_stream_and_recording(self):
        await self.call('channel.list')
        event = await self.event_id('Now')
        server = FakeBoxServer()
        await server.server.start_server()
        self.addAsyncCleanup(server.server.close)
        manager = LiveManager(self.service, 2, 0, Path(self.folder.name) / 'state.json')
        await manager.open()
        self.addAsyncCleanup(manager.close)
        self.api.live = manager
        recording_id = self.box_fake.next_id + 1
        server.hold_open.add(recording_id)
        server.files[recording_id] = gop(0)
        with patch.object(self.service, '_recording_url', return_value=server.url(recording_id)):
            channel, viewer = await manager.watch(self.channels[0])
            await collect(viewer, len(gop(0)))
            result = await self.call('recording.save', event_id=event, pre_padding=0, post_padding=0)
        self.assertEqual(result['stat'], 'ok')
        self.assertEqual(self.api.ids.key('recording', result['id']), str(recording_id))
        self.assertEqual(len(self.box_fake.booked), 1)
        self.assertFalse(viewer.closed)
        channel._publish(gop(1))
        self.assertEqual(await collect(viewer, len(gop(1))), gop(1))
        await manager.stop(channel)
        self.assertEqual((self.box_fake.cancelled, self.box_fake.deleted), ([], []))

    async def test_schedule_a_programme(self):
        await self.call('channel.list')
        answer = await self.call('recording.save', event_id=await self.event_id('Later'), pre_padding=2,
                                 post_padding=7)
        self.assertEqual(answer['stat'], 'ok')
        params = self.box_fake.booked[0]
        self.assertEqual((params.program_id, params.lead_time_min, params.lag_time_min), (2, 2, 7))
        self.assertEqual(self.api.ids.key('recording', answer['id']), str(self.box_fake.next_id))

    async def test_schedule_errors(self):
        await self.call('channel.list')
        self.assertEqual((await self.call('recording.save', event_id=999))['msg'], 'Unknown programme')
        self.assertEqual((await self.call('recording.save', name='x', channel=1))['msg'],
                         'Only programmes from the guide can be recorded')
        done = await self.event_id('Done')
        self.assertEqual((await self.call('recording.save', event_id=done))['msg'], 'That programme has finished')
        self.box_fake.reply = self.box_fake.reply_failure
        answer = await self.call('recording.save', event_id=await self.event_id('Later'))
        self.assertIn('refused', answer['msg'])

    async def test_changing_a_scheduled_recording(self):
        self.add(102, 2, future=True)
        number = self.api.ids.number('recording', 102)
        self.assertEqual((await self.call('recording.save', recording_id=number, event_id=1))['stat'], 'ok')
        self.assertEqual((await self.call('recording.save', recording_id=999))['msg'], 'Unknown recording')
        self.assertEqual(self.box_fake.booked, [])

    async def test_delete_a_recording(self):
        self.add(101, 1, future=False)
        await self.call('recording.list')
        answer = await self.call('recording.delete', recording_id=self.api.ids.number('recording', 101))
        self.assertEqual(answer['stat'], 'ok')
        self.assertEqual(self.box_fake.deleted, [101])
        self.assertEqual((await self.call('recording.list'))['recordings'], [])
        self.assertEqual((await self.call('recording.delete', recording_id=999))['msg'], 'Unknown recording')

    async def test_a_delete_the_box_does_not_take(self):
        self.add(101, 1, future=False)
        await self.call('recording.list')
        with patch.object(self.service, 'remove_for_user', return_value=False):
            answer = await self.call('recording.delete', recording_id=self.api.ids.number('recording', 101))
        self.assertEqual(answer['msg'], 'The recording could not be removed')

    async def test_a_delete_not_sent_is_reported_and_the_recording_stays(self):
        self.add(101, 1, future=False)
        await self.call('recording.list')
        self.box_fake.connected = False
        answer = await self.call('recording.delete', recording_id=self.api.ids.number('recording', 101))
        self.assertIn('the connection to Fetch is down', answer['msg'])
        self.assertEqual(len((await self.call('recording.list'))['recordings']), 1)

    # ---- series ----
    async def test_series_padding_in_minutes(self):
        for lead, lag, expected in [(3000, 5000, (3, 5)), ('1000', 12000, (1, 12)),
                                    (3, 5, (3, 5)), (None, 0, (0, 0))]:
            with self.subTest(lead=lead, lag=lag):
                self.box_fake.recordings.series[:] = [series_tag('S9', lead_time=lead, lag_time=lag)]
                item, = (await self.call('recording.recurring.list'))['recurrings']
                self.assertEqual((item['prePadding'], item['postPadding']), expected)
                self.assertIsNone(item['days'])

    async def test_series(self):
        await self.call('channel.list')
        answer = await self.call('recording.recurring.save', event_id=await self.event_id('Later'),
                                 recurring_type=2, pre_padding=1, post_padding=2, keep=4)
        self.assertEqual(answer['stat'], 'ok')
        params = self.box_fake.series_booked[0]
        self.assertEqual((params.series_link, params.lead_time_min, params.num_episodes_to_keep), ('S9', 1, 4))
        recurrings = (await self.call('recording.recurring.list'))['recurrings']
        self.assertEqual([(r['id'], r['name'], r['channelId'], r['days']) for r in recurrings],
                         [(answer['id'], 'Drama', 1, None)])
        self.assertEqual((await self.call('recording.recurring.save', recurring_id=answer['id'],
                                          recurring_type=2))['stat'], 'ok')
        self.assertEqual((await self.call('recording.recurring.delete', recurring_id=answer['id']))['stat'], 'ok')
        self.assertEqual(self.box_fake.series_cancelled, [('2', 'S9')])
        self.assertEqual((await self.call('recording.recurring.list'))['recurrings'], [])

    async def test_series_errors(self):
        await self.call('channel.list')
        later = await self.event_id('Later')
        self.assertIn('own channel', (await self.call('recording.recurring.save', event_id=later,
                                                      keyword="title like 'x'"))['msg'])
        self.assertIn('own channel', (await self.call('recording.recurring.save', event_id=later,
                                                      recurring_type=3))['msg'])
        self.assertEqual((await self.call('recording.recurring.save', event_id=999))['msg'], 'Unknown programme')
        not_series = await self.event_id('Now')
        self.assertIn('not part of a series', (await self.call('recording.recurring.save',
                                                               event_id=not_series))['msg'])
        self.assertEqual((await self.call('recording.recurring.save', recurring_id=77))['msg'], 'Unknown series')
        self.assertEqual((await self.call('recording.recurring.delete', recurring_id=77))['msg'], 'Unknown series')
        self.box_fake.series_reply = False
        with patch.object(fetch, 'SERIES_TIMEOUT', 0.05):
            answer = await self.call('recording.recurring.save', event_id=later)
        self.assertEqual(answer['msg'], 'The box did not confirm the series')

    async def test_cancelling_a_series_the_box_does_not_confirm(self):
        self.box_fake.recordings.series.append(series_tag('S9'))
        number = self.api.ids.number('recurring', 'S9')
        self.box_fake.series_reply = False
        with patch.object(fetch, 'SERIES_TIMEOUT', 0.05):
            answer = await self.call('recording.recurring.delete', recurring_id=number)
        self.assertEqual(answer['msg'], 'The box did not confirm cancelling the series')

    async def test_series_changes_not_sent_are_reported(self):
        await self.call('channel.list')
        later = await self.event_id('Later')  # of the series S9
        self.box_fake.connected = False
        answer = await self.call('recording.recurring.save', event_id=later, recurring_type=2)
        self.assertIn('Could not record the series', answer['msg'])
        self.box_fake.recordings.series.append(series_tag('S9'))
        answer = await self.call('recording.recurring.delete', recurring_id=self.api.ids.number('recurring', 'S9'))
        self.assertIn('Could not cancel the series', answer['msg'])
        self.assertEqual(self.service._waiters, [])

    async def test_a_series_is_cancelled_with_one_of_its_programmes(self):
        self.box_fake.recordings.series.append(series_tag('S9'))
        self.add(102, 77, future=True, series_id='S9')
        self.assertEqual(self.api.series_program_id('S9'), '77')
        self.box_fake.recordings.future.clear()
        self.assertEqual(self.api.series_program_id('S9'), '2')  # from the guide
        self.assertEqual(self.api.series_program_id('nothing'), '')

    # ---- streams ----
    async def test_live_needs_a_session(self):
        async with self.client.get('/live', params={'channeloid': '1'}) as response:
            self.assertEqual(response.status, 401)

    async def test_play_a_recording(self):
        self.add(101, 1, future=False)
        await self.call('recording.list')
        number = self.api.ids.number('recording', 101)
        async with self.client.get('/live', params={'recording': number, 'sid': self.sid}) as response:
            body = await response.read()
            self.assertEqual((response.status, len(body)), (200, len(self.player.data)))
        self.add(102, 2, future=True)
        async with self.client.get('/live', params={'recording': self.api.ids.number('recording', 102),
                                                    'sid': self.sid}) as response:
            self.assertEqual(response.status, 404)  # not recorded yet

    async def test_live_channels(self):
        await self.call('channel.list')
        watched = []

        async def send_live(request, channel):
            watched.append(channel.name)
            return web.Response(text='live')
        with patch('fetchtv_pvr.web.send_live', send_live):
            for params in ({'channeloid': '2'}, {'channel': '20'}):
                async with self.client.get('/live', params={**params, 'sid': self.sid}) as response:
                    self.assertEqual(await response.text(), 'live')
            async with self.client.get('/live', params={'channeloid': '9', 'sid': self.sid}) as response:
                self.assertEqual(response.status, 404)
        self.assertEqual(watched, ['Thirty', 'ABC TV HD'])

    async def test_ids_are_saved(self):
        await self.call('channel.list')
        self.assertTrue((Path(self.folder.name) / 'nextpvr-ids.json').is_file())
        again = IdMap(Path(self.folder.name) / 'nextpvr-ids.json')
        self.assertEqual(again.key('channel', 1), '50000001')


class ModeTests(AioHTTPTestCase):
    """Only the front ends that are switched on answer"""

    async def get_application(self):
        settings = Settings.from_env({'ACTIVATION_CODE': 'c', 'PIN': 'p', 'HDHOMERUN': 'no', 'NEXTPVR': 'yes'})
        fetch_stub = SimpleNamespace(box=SimpleNamespace(terminal_id='t', label='Lounge', is_in_standby=False,
                                                         storage=SimpleNamespace(free_space=1),
                                                         recordings=SimpleNamespace(active=[])),
                                     connected=True, guide=lambda: None)
        live = StubLive()
        api = NextPvr(settings, fetch_stub, live, [], ids=IdMap(None), sessions=Sessions(PIN))
        return create_app(settings, fetch_stub, live, [], api)

    async def test_only_nextpvr(self):
        for path, status in (('/discover.json', 404), ('/lineup.json', 404), ('/guide.xml', 404),
                             ('/playlist.m3u', 404), ('/service?method=session.initiate', 200), ('/health', 200)):
            async with self.client.get(path) as response:
                self.assertEqual(response.status, status, path)
        async with self.client.get('/') as response:
            page = await response.text()
        self.assertIn('NextPVR mode', page)
        self.assertNotIn('HDHomeRun tuner', page)
        self.assertNotIn('playlist.m3u', page)


if __name__ == '__main__':
    unittest.main()
