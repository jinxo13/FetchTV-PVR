import dataclasses
import unittest
from types import SimpleNamespace

from aiohttp.test_utils import AioHTTPTestCase

from fetchtv_pvr.config import Settings
from fetchtv_pvr.fetch import BookingFailed
from fetchtv_pvr.guide import Guide
from fetchtv_pvr.live import NoProgramme, TunersBusy, Viewer
from fetchtv_pvr.discovery import device_id
from fetchtv_pvr.web import create_app, playlist_text
from tests.fakes import TERMINAL_ID, epg, lineup_channel, row

SETTINGS = Settings.from_env({'ACTIVATION_CODE': 'c', 'PIN': 'p', 'TZ': 'UTC'})
FAR_FUTURE = 10 ** 13


class StubFetch:
    def __init__(self):
        self.box = SimpleNamespace(terminal_id=TERMINAL_ID, label='Lounge <1>', is_in_standby=False,
                                   storage=SimpleNamespace(free_space=12.5),
                                   recordings=SimpleNamespace(active=[1]))
        self.connected = True
        self._guide = Guide(epg({'500001': [row(1, 'News & <b>', 0, FAR_FUTURE)]}))

    def guide(self):
        return self._guide


class StubLiveChannel:
    def __init__(self, channel):
        self.channel = channel
        self.viewer_count = 1
        self.programme = SimpleNamespace(title='News')
        self.bytes_sent = 2_000_000
        self.removed = []

    def remove_viewer(self, viewer):
        self.removed.append(viewer)


class StubLive:
    def __init__(self):
        self.error = None
        self.stuck = False
        self.unreleased_ids: set[int] = set()
        self.chunks = [b'a' * 188, b'b' * 188]
        self.watching = []

    async def watch(self, channel):
        if self.error:
            raise self.error
        viewer = Viewer()
        viewer.started = True
        for chunk in self.chunks:
            viewer.offer(chunk, None)
        viewer.close()
        live = StubLiveChannel(channel)
        self.watching.append(live)
        return live, viewer

    @property
    def channels(self):
        return self.watching


class WebTests(AioHTTPTestCase):
    async def get_application(self):
        self.fetch = StubFetch()
        self.live = StubLive()
        channels = [lineup_channel(), lineup_channel(number='7.1', name='Seven & Co', channel_id='7')]
        return create_app(SETTINGS, self.fetch, self.live, channels)

    async def test_discover(self):
        response = await self.client.get('/discover.json')
        data = await response.json()
        base = str(self.client.make_url('')).rstrip('/')
        self.assertEqual((data['BaseURL'], data['LineupURL']), (base, f'{base}/lineup.json'))
        self.assertEqual((data['TunerCount'], data['DeviceID']), (2, device_id(TERMINAL_ID)))
        self.assertRegex(data['DeviceID'], r'^[0-9A-F]{8}$')

    async def test_lineup(self):
        data = await (await self.client.get('/lineup.json')).json()
        self.assertEqual([(c['GuideNumber'], c['GuideName'], c['HD']) for c in data],
                         [('20', 'ABC TV HD', 1), ('7.1', 'Seven & Co', 1)])
        self.assertTrue(data[1]['URL'].endswith('/auto/v7.1'))
        status = await (await self.client.get('/lineup_status.json')).json()
        self.assertEqual(status['ScanInProgress'], 0)
        self.assertEqual((await self.client.post('/lineup.post')).status, 200)

    async def test_device_xml(self):
        text = await (await self.client.get('/device.xml')).text()
        self.assertIn(f'<UDN>uuid:{device_id(TERMINAL_ID)}</UDN>', text)

    async def test_stream(self):
        response = await self.client.get('/auto/v20')
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers['Content-Type'], 'video/mp2t')
        self.assertEqual(await response.read(), b'a' * 188 + b'b' * 188)
        self.assertEqual(len(self.live.watching[0].removed), 1)
        self.assertEqual((await self.client.get('/tuner0/v7.1')).status, 200)

    async def test_stream_errors(self):
        self.assertEqual((await self.client.get('/auto/v99')).status, 404)
        self.assertEqual((await self.client.get('/auto/vabc')).status, 404)
        self.assertEqual((await self.client.head('/auto/v20')).status, 405)
        for error, code in ((TunersBusy('busy'), '805'), (BookingFailed('no'), '805'), (NoProgramme('none'), '807')):
            self.live.error = error
            with self.assertLogs('fetchtv_pvr.web', 'WARNING'):
                response = await self.client.get('/auto/v20')
            self.assertEqual(response.status, 503)
            self.assertTrue(response.headers['X-HDHomeRun-Error'].startswith(code))

    async def test_channel_playlist(self):
        response = await self.client.get('/play/7.1.m3u')
        self.assertEqual(response.status, 200)
        self.assertEqual(response.content_type, 'audio/x-mpegurl')
        self.assertEqual(response.headers['Content-Disposition'], 'attachment; filename="7.1 Seven  Co.m3u"')
        base = str(self.client.make_url('')).rstrip('/')
        self.assertEqual(await response.text(),
                         '#EXTM3U\n#EXTINF:-1 tvg-chno="7.1" tvg-name="Seven & Co" tvg-logo="http://logo",'
                         f'7.1 Seven & Co\n{base}/auto/v7.1\n')
        self.assertEqual((await self.client.get('/play/99.m3u')).status, 404)
        self.assertEqual(self.live.watching, [])  # a playlist starts nothing

    async def test_all_playlist(self):
        response = await self.client.get('/playlist.m3u')
        self.assertEqual(response.headers['Content-Disposition'], 'attachment; filename="channels.m3u"')
        lines = (await response.text()).splitlines()
        self.assertEqual(lines[0], '#EXTM3U')
        self.assertEqual([line.rsplit('/', 1)[1] for line in lines[2::2]], ['v20', 'v7.1'])

    def test_playlist_text_keeps_one_line_per_entry(self):
        channel = dataclasses.replace(lineup_channel(name='Odd "name"\nhere'), logo_url='')
        self.assertEqual(playlist_text('http://tv.example.lan', [channel]),
                         "#EXTM3U\n#EXTINF:-1 tvg-chno=\"20\" tvg-name=\"Odd 'name' here\",20 Odd 'name' here\n"
                         'http://tv.example.lan/auto/v20\n')

    async def test_guide(self):
        response = await self.client.get('/guide.xml')
        self.assertEqual(response.content_type, 'application/xml')
        body = await response.text()
        self.assertIn('<title lang="en">News &amp; &lt;b&gt;</title>', body)
        self.assertIn('<channel id="7.1">', body)
        again = await (await self.client.get('/xmltv.xml')).text()
        self.assertEqual(again, body)
        self.fetch._guide = None
        self.assertEqual((await self.client.get('/guide.xml')).status, 503)

    async def test_status_health_and_index(self):
        await self.client.get('/auto/v20')
        status = await (await self.client.get('/status.json')).json()
        self.assertEqual(status['live'][0], {'number': '20', 'name': 'ABC TV HD', 'viewers': 1, 'programme': 'News',
                                             'megabytes_sent': 2.0})
        self.assertEqual((status['channels'], status['guide_programmes']), (2, 1))
        self.assertEqual((await self.client.get('/health')).status, 200)
        response = await self.client.get('/')
        page = await response.text()
        self.assertIn('Lounge &lt;1&gt;', page)
        self.assertIn('Seven &amp; Co', page)
        self.assertIn('<a href="/play/7.1.m3u"', page)
        self.assertRegex(page, r'<h1>[^<]* <small class="version">FetchTV-PVR v\d+\.\d+\.\d+</small></h1>')
        self.assertIn('<a href="/playlist.m3u">', page)
        self.assertIn("default-src 'none'", response.headers['Content-Security-Policy'])
        self.assertEqual(response.headers['X-Frame-Options'], 'DENY')
        self.assertNotIn('tuners may be stuck', page)
        self.fetch.connected = False
        self.assertEqual((await self.client.get('/health')).status, 503)

    async def test_status_warns_of_stuck_tuners_and_recordings_not_deleted(self):
        self.live.stuck = True
        self.live.unreleased_ids = {12, 5}
        status = await (await self.client.get('/status.json')).json()
        self.assertEqual((status['tuners_stuck'], status['awaiting_delete']), (True, [5, 12]))
        page = await (await self.client.get('/')).text()
        self.assertIn('its tuners may be stuck', page)
        self.assertIn('the box has not confirmed deleting:</b> 5, 12.', page)


class ConfiguredBaseUrlTests(AioHTTPTestCase):
    async def get_application(self):
        settings = Settings.from_env({'ACTIVATION_CODE': 'c', 'PIN': 'p', 'BASE_URL': 'http://tv.local:5004'})
        return create_app(settings, StubFetch(), StubLive(), [lineup_channel()])

    async def test_base_url_from_settings(self):
        data = await (await self.client.get('/discover.json')).json()
        self.assertEqual(data['BaseURL'], 'http://tv.local:5004')
        lineup = await (await self.client.get('/lineup.json')).json()
        self.assertEqual(lineup[0]['URL'], 'http://tv.local:5004/auto/v20')


class ForwardedTests(AioHTTPTestCase):
    trusted = '127.0.0.0/8'

    async def get_application(self):
        settings = Settings.from_env({'ACTIVATION_CODE': 'c', 'PIN': 'p', 'TRUSTED_PROXIES': self.trusted})
        return create_app(settings, StubFetch(), StubLive(), [lineup_channel()])

    async def base_url(self, **headers) -> str:
        return (await (await self.client.get('/discover.json', headers=headers)).json())['BaseURL']

    async def test_headers_from_a_trusted_proxy(self):
        self.assertEqual(await self.base_url(**{'X-Forwarded-Proto': 'https', 'X-Forwarded-Host': 'pvr.example.lan'}),
                         'https://pvr.example.lan')
        self.assertEqual(await self.base_url(**{'X-Forwarded-Proto': 'HTTPS, http',
                                                'X-Forwarded-Host': 'pvr.example.lan:8443, inner'}),
                         'https://pvr.example.lan:8443')

    async def test_bad_values_are_ignored(self):
        direct = await self.base_url()
        self.assertEqual(await self.base_url(**{'X-Forwarded-Proto': 'javascript',
                                                'X-Forwarded-Host': 'evil"><script>'}), direct)
        self.assertTrue(direct.startswith('http://127.0.0.1:'))


    async def test_status_page_gives_media_servers_the_direct_address(self):
        headers = {'X-Forwarded-Proto': 'https', 'X-Forwarded-Host': 'pvr.example.lan'}
        page = await (await self.client.get('/', headers=headers)).text()
        self.assertIn('<code>http://127.0.0.1:5004</code>', page)
        self.assertNotIn('pvr.example.lan', page)


class UntrustedForwardedTests(ForwardedTests):
    trusted = '10.0.0.0/8'

    async def test_headers_from_a_trusted_proxy(self):
        self.assertTrue((await self.base_url(**{'X-Forwarded-Proto': 'https', 'X-Forwarded-Host': 'x'}))
                        .startswith('http://127.0.0.1:'))

    async def test_status_page_gives_media_servers_the_direct_address(self):
        page = await (await self.client.get('/', headers={'X-Forwarded-Host': 'pvr.example.lan'})).text()
        self.assertNotIn('pvr.example.lan', page)
        self.assertIn('<code>http://127.0.0.1:', page)


class ProxyCheckTests(unittest.TestCase):
    def test_remote_that_is_not_an_address(self):
        from fetchtv_pvr import web
        settings = Settings.from_env({'ACTIVATION_CODE': 'c', 'PIN': 'p', 'TRUSTED_PROXIES': '10.0.0.0/8'})
        for remote in (None, 'unix-socket'):
            request = SimpleNamespace(app={web.SETTINGS: settings}, remote=remote)
            self.assertFalse(web._from_trusted_proxy(request))

    def test_tuner_url_without_a_local_address(self):
        from fetchtv_pvr import web
        settings = Settings.from_env({'ACTIVATION_CODE': 'c', 'PIN': 'p', 'TRUSTED_PROXIES': '10.0.0.0/8'})
        for transport in (None, SimpleNamespace(get_extra_info=lambda _name: None)):
            request = SimpleNamespace(app={web.SETTINGS: settings}, remote='10.0.0.2', transport=transport,
                                      scheme='http', host='h:1', headers={'X-Forwarded-Host': 'pvr'})
            self.assertEqual(web.tuner_url(request), 'http://pvr')
        ipv6 = SimpleNamespace(app={web.SETTINGS: settings}, remote='10.0.0.2', scheme='http', host='h', headers={},
                               transport=SimpleNamespace(get_extra_info=lambda _name: ('fd00::5', 5004, 0, 0)))
        self.assertEqual(web.tuner_url(ipv6), 'http://[fd00::5]:5004')


if __name__ == '__main__':
    unittest.main()
