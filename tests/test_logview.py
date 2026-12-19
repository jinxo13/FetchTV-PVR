import tempfile
import unittest
from pathlib import Path

from aiohttp.test_utils import AioHTTPTestCase

from fetchtv_pvr import logview
from fetchtv_pvr.config import Settings
from fetchtv_pvr.web import create_app
from tests.test_web import StubFetch, StubLive, lineup_channel

LOG = """2026-01-02 10:00:00,001 INFO websocket: Websocket connected
2026-01-02 10:00:01,002 INFO fetchtv_pvr.fetch: Connected to box Lounge (T1)
2026-01-02 10:00:02,003 INFO fetchtv_pvr.fetch: Asking the box to record News on Seven (programme 42)
2026-01-02 10:00:03,004 INFO fetchtv_pvr.fetch: Box reports RECORDING_STARTED for recording 7 (programme 42)
2026-01-02 10:00:04,005 INFO fetchtv_pvr.live: Recording 7 on Seven playable after 4.0 s
2026-01-02 10:00:05,006 WARNING pyfetchtv.api.fetchtv_messages: FetchTv --> Received unknown message:
{'frag': 'MESSAGE', 'data': []}
2026-01-02 10:00:06,007 ERROR fetchtv_pvr.live: Live TV on Seven stopped
Traceback (most recent call last):
ValueError: <b>bad</b>
2026-01-02 10:00:07,008 INFO fetchtv_pvr.nextpvr: NextPVR channel.stream from 192.0.2.10
2026-01-02 10:00:08,009 INFO fetchtv_pvr.fetch: Box confirms deleting recordings [7]
2026-01-02 10:00:09,010 ERROR pyfetchtv.api.helpers.ws_message_handler: FetchTv --> Send message failed
2026-01-02 10:00:10,011 INFO fetchtv_pvr.artwork: Artwork for News: tv/1
2026-01-02 10:00:10,511 INFO fetchtv_pvr.web: Viewer of Seven connected (1 watching)
2026-01-02 10:00:11,012 INFO fetchtv_pvr: FetchTV-PVR 0.2.0 listening on port 5004
"""


def write_log(folder: str) -> Path:
    path = Path(folder) / 'logs' / 'fetchtv-pvr.log'
    path.parent.mkdir()
    path.write_text(LOG, encoding='utf-8')
    return path


class LogViewTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = write_log(folder.name)

    def test_entries_keep_following_lines(self):
        found = logview.entries(self.path)
        self.assertEqual(len(found), 13)
        self.assertEqual(found[5].message, "FetchTv --> Received unknown message:\n{'frag': 'MESSAGE', 'data': []}")
        self.assertTrue(found[6].message.endswith('ValueError: <b>bad</b>'))
        self.assertEqual((found[0].time, found[0].level, found[0].logger),
                         ('2026-01-02 10:00:00', 'INFO', 'websocket'))

    def test_kinds(self):
        kinds = [entry.kind for entry in logview.entries(self.path)]
        self.assertEqual(kinds, ['connection', 'connection', 'recordings', 'box', 'live', 'box', 'live', 'nextpvr',
                                 'recordings', 'connection', 'artwork', 'live', 'other'])

    def test_reading_only_the_end(self):
        found = logview.entries(self.path, read_bytes=120)
        self.assertEqual([entry.logger for entry in found], ['fetchtv_pvr'], 'the cut first line is dropped')

    def test_no_file(self):
        self.assertEqual(logview.entries(self.path.with_name('missing.log')), [])

    def test_choosing(self):
        found = logview.entries(self.path)
        self.assertEqual([e.time[-2:] for e in logview.chosen(found, 'ERROR')], ['09', '06'])
        self.assertEqual([e.time[-2:] for e in logview.chosen(found, 'WARNING', limit=2)], ['09', '06'])
        self.assertEqual([e.time[-2:] for e in logview.chosen(found, kind='box')], ['05', '03'])
        self.assertEqual([e.time[-2:] for e in logview.chosen(found, text='SEVEN')], ['10', '06', '04', '02'])
        self.assertEqual([e.time[-2:] for e in logview.chosen(found, text='ws_message')], ['09'], 'logger names too')
        self.assertTrue(logview.Entry('t', 'ODD', 'x', 'm').at_least('DEBUG'))
        self.assertFalse(logview.Entry('t', 'ODD', 'x', 'm').at_least('INFO'))


class LogPageTests(AioHTTPTestCase):
    async def get_application(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        write_log(folder.name)
        settings = Settings.from_env({'ACTIVATION_CODE': 'c', 'PIN': 'p', 'DATA_DIR': folder.name})
        return create_app(settings, StubFetch(), StubLive(), [lineup_channel()])

    async def page(self, query: str = '') -> str:
        response = await self.client.get('/logs' + query)
        self.assertEqual(response.status, 200)
        self.assertIn("form-action 'self'", response.headers['Content-Security-Policy'])
        return await response.text()

    async def test_default_page(self):
        page = await self.page()
        self.assertIn('2 errors', page)
        self.assertIn('1 warnings', page)
        self.assertIn('<a href="/logs?kind=box">', page)
        self.assertIn('ValueError: &lt;b&gt;bad&lt;/b&gt;', page)
        self.assertIn('<option value="INFO" selected>', page)
        self.assertIn('<a href="/">Info</a><a href="/logs" aria-current="page">Logs</a>', page)
        self.assertLess(page.index('listening on port'), page.index('Websocket connected'), 'newest first')

    async def test_filters(self):
        page = await self.page('?level=ERROR&kind=live&q=seven&limit=100')
        self.assertIn('Live TV on Seven stopped', page)
        self.assertNotIn('Send message failed</td>', page)
        self.assertIn('<option value="live" selected>', page)
        self.assertIn('value="seven"', page)
        self.assertIn('Nothing matches.', await self.page('?q=nothing-like-this'))

    async def test_bad_values_fall_back(self):
        page = await self.page('?level=LOUD&kind=nope&limit=7')
        self.assertIn('<option value="INFO" selected>', page)
        self.assertIn('<option value="" selected>Every kind', page)
        self.assertIn('<option value="500" selected>', page)

    async def test_index_links_to_it(self):
        page = await (await self.client.get('/')).text()
        self.assertIn('<a href="/logs">', page)
