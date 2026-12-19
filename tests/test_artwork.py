import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase, TestServer

from fetchtv_pvr.artwork import (ERROR_RETRY_SECONDS, NOT_FOUND_RETRY_SECONDS, Artwork, ArtworkError, Hint, choose,
                                 loose, without_prefix,
                                 guide_hints, normalise, parse_reference, tmdb_link)
from fetchtv_pvr.config import Settings
from fetchtv_pvr.guide import Guide
from fetchtv_pvr.web import create_app
from tests.fakes import epg, lineup_channel, row
from tests.test_web import StubFetch, StubLive

KEY = 'test-key'
TOKEN = 'eyJ.test-token'
HOUR_MS = 3600 * 1000


def result(media, number, title, popularity=1.0, poster='/p.jpg', backdrop='/b.jpg', year='2001'):
    name, date = ('name', 'first_air_date') if media == 'tv' else ('title', 'release_date')
    return {'media_type': media, 'id': number, name: title, date: f'{year}-01-01', 'popularity': popularity,
            'poster_path': poster, 'backdrop_path': backdrop}


class FakeTmdb:
    """TMDB's search, details and image servers"""

    def __init__(self):
        self.results: dict[str, list[dict]] = {}
        self.details: dict[str, dict] = {}
        self.fail = False
        self.searches: list[str] = []
        self.auth: list[tuple[str | None, str | None]] = []
        self.downloads: list[str] = []
        app = web.Application()
        app.router.add_get('/3/search/multi', self.search)
        app.router.add_get('/3/{media:tv|movie}/{id}', self.detail)
        app.router.add_get('/img/{size}/{name}', self.image)
        self.server = TestServer(app)

    def _check(self, request: web.Request) -> None:
        self.auth.append((request.query.get('api_key'), request.headers.get('Authorization')))
        if self.fail:
            raise web.HTTPServiceUnavailable()

    async def search(self, request: web.Request) -> web.Response:
        self._check(request)
        self.searches.append(request.query['query'])
        return web.json_response({'results': self.results.get(request.query['query'], [])})

    async def detail(self, request: web.Request) -> web.Response:
        self._check(request)
        item = self.details.get(f"{request.match_info['media']}/{request.match_info['id']}")
        if item is None:
            raise web.HTTPNotFound()
        return web.json_response(item)

    async def image(self, request: web.Request) -> web.Response:
        self.downloads.append(f"{request.match_info['size']}/{request.match_info['name']}")
        return web.Response(body=b'JPEG' + request.match_info['name'].encode(), content_type='image/jpeg')

    def artwork(self, folder: Path, key: str = KEY, clock=None) -> Artwork:
        options = {'clock': clock} if clock else {}
        return Artwork(key, folder, api_url=str(self.server.make_url('/3')),
                       images_url=str(self.server.make_url('/img/')), **options)


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


class MatchingTests(unittest.TestCase):
    def test_normalise(self):
        self.assertEqual(normalise('Kath & Kim'), 'kath and kim')
        self.assertEqual(normalise("  Grey's  Anatomy! "), 'grey s anatomy')
        self.assertEqual(normalise('Amélie'), 'amelie')
        self.assertEqual(normalise(''), '')

    def test_parse_reference(self):
        self.assertEqual(parse_reference('https://www.themoviedb.org/tv/1234-some-show?language=en'), ('tv', 1234))
        self.assertEqual(parse_reference('movie/55'), ('movie', 55))
        self.assertEqual(parse_reference('TV/7'), ('tv', 7))
        self.assertIsNone(parse_reference('https://example.lan/person/3'))
        self.assertIsNone(parse_reference(''))

    def test_choose_exact_matches_only(self):
        results = [result('tv', 1, 'Kath & Kim Again'), result('person', 2, 'Kath & Kim')]
        self.assertIsNone(choose('Kath & Kim', results, Hint()))
        self.assertEqual(choose('kath and kim', [*results, result('tv', 3, 'Kath & Kim')], Hint())['id'], 3)

    def test_loose_comparison(self):
        self.assertEqual(loose("Daniel Tiger's Neighbourhood"), loose("Daniel Tiger's Neighborhood"))
        self.assertEqual(loose('Big Fat Quiz Of The Year'), loose('The Big Fat Quiz of the Year'))
        self.assertEqual(loose('Dangerman'), loose('Danger Man'))
        self.assertEqual(loose('The'), 'the')
        self.assertNotEqual(loose('Four Corners'), loose('For Corners'))

    def test_choose_falls_back_to_the_loose_comparison(self):
        exact = result('tv', 1, 'Danger Man')
        self.assertEqual(choose('Dangerman', [exact], Hint())['id'], 1)
        results = [result('tv', 2, 'The Office', popularity=99), result('tv', 3, 'Office', popularity=1)]
        self.assertEqual(choose('Office', results, Hint())['id'], 3)  # an exact match beats a loose one
        self.assertIsNone(choose('', [result('tv', 4, '')], Hint()))
        old_film = [result('movie', 5, 'The Common Cause')]
        self.assertIsNone(choose('Common Cause', old_film, Hint(minutes=30)))
        self.assertEqual(choose('Common Cause', old_film, Hint(minutes=90))['id'], 5)

    def test_without_prefix(self):
        self.assertEqual(without_prefix("Agatha Christie's Murder On The Orient Express"),
                         'Murder On The Orient Express')
        self.assertEqual(without_prefix("Agatha Christie\u2019s Murder On The Orient Express"),
                         'Murder On The Orient Express')
        self.assertIsNone(without_prefix("Dan Snow's Greatest Discoveries"))  # too short to stand alone
        self.assertIsNone(without_prefix('Bluey'))
        self.assertIsNone(without_prefix("Doctor Who: The Doctor's Wife Returns Again"))  # not a prefix
        self.assertIsNone(without_prefix(''))

    def test_choose_follows_the_hint_then_pictures_then_popularity(self):
        results = [result('tv', 1, 'Rocketman', popularity=50), result('movie', 2, 'Rocketman', popularity=5)]
        self.assertEqual(choose('Rocketman', results, Hint(minutes=120))['id'], 2)
        self.assertEqual(choose('Rocketman', results, Hint(episodic=True, minutes=120))['id'], 1)
        self.assertEqual(choose('Rocketman', results, Hint())['id'], 1)
        results.append(result('tv', 3, 'Rocketman', popularity=99, poster=None))
        self.assertEqual(choose('Rocketman', results, Hint())['id'], 1)
        self.assertEqual(choose('Rocketman', [result('movie', 4, 'Other', year='1999') | {'original_title':
                                                                                           'Rocketman'}],
                                Hint())['id'], 4)

    def test_hints(self):
        self.assertTrue(Hint('News').skipped)
        self.assertFalse(Hint('Drama').skipped)
        self.assertEqual((Hint(episodic=True).media, Hint(minutes=90).media, Hint(minutes=30).media),
                         ('tv', 'movie', None))
        self.assertEqual(Hint('Drama', minutes=30).merge(Hint('', True, 60)), Hint('Drama', True, 60))

    def test_guide_hints(self):
        guide = Guide(epg({'1': [row(1, 'Body Of Lies', 0, 2 * HOUR_MS, genre='Action & Adventure'),
                                 row(2, '10 News', 2 * HOUR_MS, 3 * HOUR_MS, genre='News'),
                                 row(3, 'Bluey', 3 * HOUR_MS, 4 * HOUR_MS, episode_no='4')]}))
        recording = SimpleNamespace(name='Octopussy', season=None, episode='', program_start=0,
                                    program_end=2 * HOUR_MS)
        hints = guide_hints(guide, [recording])
        self.assertEqual(hints['body of lies'], Hint('Action & Adventure', False, 120))
        self.assertTrue(hints['10 news'].skipped)
        self.assertEqual(hints['bluey'].media, 'tv')
        self.assertEqual(hints['octopussy'].media, 'movie')
        self.assertEqual(guide_hints(None, []), {})

    def test_tmdb_link(self):
        self.assertEqual(tmdb_link({'tmdb': 'tv/5'}), 'https://www.themoviedb.org/tv/5')
        self.assertIsNone(tmdb_link({'tmdb': None}))


class ArtworkTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmdb = FakeTmdb()
        await self.tmdb.server.start_server()
        self.folder = tempfile.TemporaryDirectory()
        self.path = Path(self.folder.name) / 'artwork'
        self.clock = Clock()
        self.art = self.tmdb.artwork(self.path, clock=self.clock)
        self.art.open()

    async def asyncTearDown(self):
        await self.art.close()
        await self.tmdb.server.close()
        self.folder.cleanup()

    async def test_looks_up_once_and_keeps_the_images(self):
        self.tmdb.results['Bluey'] = [result('tv', 82728, 'Bluey')]
        poster = await self.art.image('Bluey', 'poster', Hint(episodic=True))
        self.assertEqual(poster.read_bytes(), b'JPEGp.jpg')
        self.assertEqual(poster.name, 'tv-82728-poster.jpg')
        landscape = await self.art.image('BLUEY!', 'landscape')
        self.assertEqual(landscape.read_bytes(), b'JPEGb.jpg')
        await self.art.image('Bluey', 'poster')
        self.assertEqual(self.tmdb.searches, ['Bluey'])
        self.assertEqual(self.tmdb.downloads, ['w500/p.jpg', 'w780/b.jpg'])
        self.assertEqual(self.tmdb.auth[0], (KEY, None))
        entry = self.art.entry('bluey')
        self.assertEqual((entry['tmdb'], entry['name'], entry['year'], entry['source']),
                         ('tv/82728', 'Bluey', '2001', 'search'))
        saved = json.loads((self.path / 'index.json').read_text())
        self.assertEqual(saved['bluey']['tmdb'], 'tv/82728')
        reloaded = self.tmdb.artwork(self.path)
        self.assertEqual(reloaded.entry('Bluey')['tmdb'], 'tv/82728')

    async def test_not_found_is_remembered_then_tried_again(self):
        self.assertIsNone(await self.art.image('Nothing Like It', 'poster'))
        self.assertIsNone(await self.art.image('Nothing Like It', 'poster'))
        self.assertEqual(len(self.tmdb.searches), 1)
        self.assertIsNone(self.art.entry('Nothing Like It')['tmdb'])
        self.clock.now += NOT_FOUND_RETRY_SECONDS
        self.tmdb.results['Nothing Like It'] = [result('movie', 9, 'Nothing Like It')]
        self.assertIsNotNone(await self.art.image('Nothing Like It', 'poster'))
        self.assertEqual(len(self.tmdb.searches), 2)

    async def test_a_possessive_prefix_is_tried_without(self):
        self.tmdb.results['Murder On The Orient Express'] = [result('movie', 392044, 'Murder on the Orient Express')]
        self.assertIsNotNone(await self.art.image("Agatha Christie's Murder On The Orient Express", 'poster'))
        self.assertEqual(self.tmdb.searches, ["Agatha Christie's Murder On The Orient Express",
                                              'Murder On The Orient Express'])

    async def test_titles_an_older_matcher_missed_are_looked_up_again(self):
        self.assertIsNone(await self.art.image('Dangerman', 'poster'))
        self.art.entry('Dangerman').pop('matcher')
        self.tmdb.results['Dangerman'] = [result('tv', 5, 'Danger Man')]
        self.assertIsNotNone(await self.art.image('Dangerman', 'poster'))
        self.assertEqual(self.tmdb.searches, ['Dangerman', 'Dangerman'])

    async def test_a_match_without_that_picture(self):
        self.tmdb.results['Plain'] = [result('tv', 3, 'Plain', backdrop=None)]
        self.assertIsNone(await self.art.image('Plain', 'landscape'))
        self.assertIsNotNone(await self.art.image('Plain', 'poster'))

    async def test_errors_wait_before_asking_again(self):
        self.tmdb.fail = True
        with self.assertLogs('fetchtv_pvr.artwork', 'INFO'):
            self.assertIsNone(await self.art.image('Bluey', 'poster'))
        self.assertIsNone(self.art.entry('Bluey'))
        self.tmdb.fail = False
        self.tmdb.results['Bluey'] = [result('tv', 1, 'Bluey')]
        self.assertIsNone(await self.art.image('Bluey', 'poster'))
        self.clock.now += ERROR_RETRY_SECONDS
        self.assertIsNotNone(await self.art.image('Bluey', 'poster'))

    async def test_skipped_and_empty_titles_are_not_looked_up(self):
        self.assertIsNone(await self.art.image('10 News', 'poster', Hint('News')))
        self.assertIsNone(await self.art.image('!!', 'poster'))
        self.assertIsNone(await self.art.image('Bluey', 'banner'))
        self.assertEqual(self.tmdb.searches, [])

    async def test_corrections(self):
        self.tmdb.results['Rocketman'] = [result('tv', 1, 'Rocketman')]
        await self.art.image('Rocketman', 'poster')
        self.tmdb.details['movie/2'] = result('movie', 2, 'Rocketman', poster='/r.jpg') | {'media_type': None}
        entry = await self.art.set_match('Rocketman', 'https://www.themoviedb.org/movie/2-rocketman')
        self.assertEqual((entry['tmdb'], entry['source']), ('movie/2', 'user'))
        self.assertEqual((await self.art.image('Rocketman', 'poster')).read_bytes(), b'JPEGr.jpg')
        self.art.set_none('Rocketman')
        self.assertIsNone(await self.art.image('Rocketman', 'poster'))
        self.clock.now += NOT_FOUND_RETRY_SECONDS * 2
        self.assertIsNone(await self.art.image('Rocketman', 'poster'))  # a choice of the user's never expires
        self.art.forget('Rocketman')
        self.assertIsNone(self.art.entry('Rocketman'))
        self.assertEqual((await self.art.image('Rocketman', 'poster')).name, 'tv-1-poster.jpg')
        self.assertEqual(len(self.tmdb.searches), 2)
        with self.assertRaises(ArtworkError):
            await self.art.set_match('Rocketman', 'not a link')
        with self.assertRaises(ArtworkError):
            await self.art.set_match('Rocketman', 'tv/999')  # TMDB does not have it
        self.art.forget('Never Seen')

    async def test_a_correction_overrides_a_skipped_genre(self):
        self.tmdb.details['tv/5'] = result('tv', 5, 'Speedweek')
        await self.art.set_match('Speedweek', 'tv/5')
        self.assertIsNotNone(await self.art.image('Speedweek', 'poster', Hint('Sports')))

    async def test_a_read_access_token_is_sent_as_a_bearer(self):
        art = self.tmdb.artwork(Path(self.folder.name) / 'other', key=TOKEN)
        art.open()
        await art.image('Anything', 'poster')
        await art.close()
        self.assertEqual(self.tmdb.auth[-1], (None, f'Bearer {TOKEN}'))

    async def test_unreadable_index_is_ignored(self):
        self.path.mkdir(parents=True, exist_ok=True)
        (self.path / 'index.json').write_text('{not json')
        with self.assertLogs('fetchtv_pvr.artwork', 'WARNING'):
            art = self.tmdb.artwork(self.path)
        self.assertEqual(art.entries(), [])

    async def test_not_open(self):
        art = self.tmdb.artwork(Path(self.folder.name) / 'closed')
        with self.assertLogs('fetchtv_pvr.artwork', 'INFO'):
            self.assertIsNone(await art.image('Bluey', 'poster'))


class ArtworkWebTests(AioHTTPTestCase):
    async def get_application(self):
        self.tmdb = FakeTmdb()
        await self.tmdb.server.start_server()
        self.folder = tempfile.TemporaryDirectory()
        self.art = self.tmdb.artwork(Path(self.folder.name))
        self.art.open()
        fetch = StubFetch()
        fetch.changed_at = 1
        fetch.box.recordings = SimpleNamespace(active=[], items={})
        fetch._guide = Guide(epg({'500001': [row(1, 'Body Of Lies', 0, 10 ** 13),
                                             row(2, '10 News', 10 ** 13, 10 ** 13 + HOUR_MS, genre='News')]}))
        self.fetch = fetch
        settings = Settings.from_env({'ACTIVATION_CODE': 'c', 'PIN': 'p', 'TZ': 'UTC', 'NEXTPVR': 'yes',
                                      'NEXTPVR_PIN': '1234', 'TMDB_API_KEY': KEY, 'DATA_DIR': self.folder.name})
        from fetchtv_pvr.ids import IdMap
        from fetchtv_pvr.nextpvr import NextPvr, Sessions
        self.sessions = Sessions('1234')
        api = NextPvr(settings, fetch, StubLive(), [lineup_channel()], ids=IdMap(None), sessions=self.sessions)
        return create_app(settings, fetch, StubLive(), [lineup_channel()], api, self.art)

    async def asyncTearDown(self):
        await super().asyncTearDown()
        await self.art.close()
        await self.tmdb.server.close()
        self.folder.cleanup()

    async def test_pictures(self):
        self.tmdb.results['Body Of Lies'] = [result('movie', 12113, 'Body of Lies')]
        response = await self.client.get('/artwork/poster', params={'title': 'Body Of Lies'})
        self.assertEqual(response.status, 200)
        self.assertEqual(await response.read(), b'JPEGp.jpg')
        self.assertEqual(response.headers['Cache-Control'], 'max-age=86400')
        response = await self.client.get('/service', params={'method': 'channel.show.artwork', 'prefer': 'landscape',
                                                             'name': 'Body Of Lies'})
        self.assertEqual(await response.read(), b'JPEGb.jpg')
        response = await self.client.get('/service', params={'method': 'channel.show.artwork', 'name': 'Body Of Lies'})
        self.assertEqual(await response.read(), b'JPEGp.jpg')
        self.assertEqual((await self.client.get('/artwork/poster', params={'title': '10 News'})).status, 404)
        self.assertEqual((await self.client.get('/artwork/poster')).status, 404)
        self.assertEqual((await self.client.get('/artwork/banner', params={'title': 'x'})).status, 404)
        self.assertEqual(self.tmdb.searches, ['Body Of Lies'])

    async def test_a_recording_without_a_wide_picture_gets_its_poster(self):
        self.tmdb.results['Plain'] = [result('tv', 3, 'Plain', backdrop=None)]
        response = await self.client.get('/service', params={'method': 'channel.show.artwork', 'prefer': 'landscape',
                                                             'name': 'Plain'})
        self.assertEqual(await response.read(), b'JPEGp.jpg')
        self.assertEqual((await self.client.get('/artwork/landscape', params={'title': 'Plain'})).status, 404)

    async def test_the_plugin_is_told_to_ask_for_guide_pictures(self):
        from fetchtv_pvr.nextpvr import md5_hex
        sid, salt = self.sessions.initiate('jellyfin', '127.0.0.1')
        self.sessions.login(sid, md5_hex(f':{md5_hex("1234")}:{salt}'), '127.0.0.1')
        response = await self.client.get('/service', params={
            'method': 'setting.get', 'key': '/Settings/General/ArtworkFromSchedulesDirect', 'sid': sid})
        self.assertEqual((await response.json())['value'], 'true')

    async def test_guide_icons(self):
        body = await (await self.client.get('/guide.xml')).text()
        base = str(self.client.make_url('')).rstrip('/')
        self.assertIn(f'<icon src="{base}/artwork/poster?title=Body+Of+Lies" />', body)
        self.assertEqual(body.count('/artwork/poster'), 1)  # not for the news

    async def test_page_and_corrections(self):
        self.tmdb.results['Body Of Lies'] = [result('tv', 1, 'Body Of Lies')]
        await self.client.get('/artwork/poster', params={'title': 'Body Of Lies'})
        page = await (await self.client.get('/artwork')).text()
        self.assertIn('Body Of Lies (2001)</a>', page)
        self.assertIn('themoviedb.org/tv/1', page)
        self.assertIn('not endorsed or certified by TMDB', page)
        self.assertIn('see and correct the matches', await (await self.client.get('/')).text())

        self.tmdb.details['movie/12113'] = result('movie', 12113, 'Body of Lies', year='2008')
        response = await self.client.post('/artwork', data={'title': 'Body Of Lies', 'action': 'set',
                                                            'reference': 'https://www.themoviedb.org/movie/12113'},
                                          allow_redirects=False)
        self.assertEqual((response.status, response.headers['Location']), (303, '/artwork?q=Body+Of+Lies'))
        page = await (await self.client.get('/artwork', params={'q': 'body'})).text()
        self.assertIn('Body of Lies (2008)</a> <small>(your choice)</small>', page)

        await self.client.post('/artwork', data={'title': 'Body Of Lies', 'action': 'none'})
        self.assertIsNone(self.art.entry('Body Of Lies')['tmdb'])
        await self.client.post('/artwork', data={'title': 'Body Of Lies', 'action': 'search'})
        self.assertIsNone(self.art.entry('Body Of Lies'))

    async def test_searching_tmdb_from_the_page(self):
        self.tmdb.results['Body Of Lies'] = [result('tv', 1, 'Body Of Lies')]
        await self.client.get('/artwork/poster', params={'title': 'Body Of Lies'})
        page = await (await self.client.get('/artwork')).text()
        self.assertIn('href="/artwork/search?title=Body+Of+Lies">Find on TMDB</a>', page)

        movie = {**result('movie', 12113, 'Body of Lies', year='2008', poster='/abc.jpg'),
                 'original_title': 'Corps de mensonges', 'overview': 'A CIA agent <b>tracks</b> ' + 'x ' * 200}
        person = {'media_type': 'person', 'id': 7, 'name': 'Someone'}
        self.tmdb.results['body lies'] = [movie, result('tv', 1, 'Body Of Lies', poster=None), person,
                                          {**result('tv', 9, 'Odd', poster='../x.jpg')}]
        response = await self.client.get('/artwork/search', params={'title': 'Body Of Lies', 'q': 'body lies'})
        self.assertEqual(response.status, 200)
        page = await response.text()
        policy = response.headers['Content-Security-Policy']
        self.assertIn(f"img-src 'self' {self.art.images_origin};", policy)
        self.assertIn(f'src="{self.tmdb.server.make_url("/img/")}w154/abc.jpg"', page)
        self.assertNotIn('../x.jpg', page)
        self.assertIn('Body of Lies (2008)</a> <small>Movie</small><br><small>Corps de mensonges</small>', page)
        self.assertIn('A CIA agent &lt;b&gt;tracks&lt;/b&gt;', page)
        self.assertIn('…', page)
        self.assertNotIn('Someone', page)
        self.assertIn('name="reference" value="movie/12113"', page)
        self.assertIn('<b>In use</b>', page)  # the current match, tv/1
        self.assertEqual(page.count('value="set">Use this'), 2)

        self.tmdb.details['movie/12113'] = movie
        await self.client.post('/artwork', data={'title': 'Body Of Lies', 'action': 'set', 'reference': 'movie/12113'})
        self.assertEqual(self.art.entry('Body Of Lies')['tmdb'], 'movie/12113')

    async def test_searching_tmdb_without_a_query_or_an_answer(self):
        response = await self.client.get('/artwork/search', params={'title': ' '}, allow_redirects=False)
        self.assertEqual((response.status, response.headers['Location']), (303, '/artwork'))
        page = await (await self.client.get('/artwork/search', params={'title': 'Nothing Like It'})).text()
        self.assertIn('Nothing found', page)
        self.assertEqual(self.tmdb.searches, ['Nothing Like It'])  # the title itself when no query is given
        self.tmdb.fail = True
        page = await (await self.client.get('/artwork/search', params={'title': 'X'})).text()
        self.assertIn('TMDB answered HTTP 503', page)
        self.assertEqual(await self.art.search('  '), [])

    async def test_bad_corrections(self):
        response = await self.client.post('/artwork', data={'title': 'X', 'action': 'set', 'reference': 'nope'})
        self.assertEqual(response.status, 400)
        self.assertIn('Give a TMDB link', await response.text())
        self.assertEqual((await self.client.post('/artwork', data={'title': '', 'action': 'none'})).status, 400)
        self.assertEqual((await self.client.post('/artwork', data={'title': 'X', 'action': 'odd'})).status, 400)
        response = await self.client.post('/artwork', data={'title': 'X', 'action': 'none'},
                                          headers={'Origin': 'http://elsewhere.example.lan'})
        self.assertEqual(response.status, 403)
        self.assertIsNone(self.art.entry('X'))


class NoArtworkTests(AioHTTPTestCase):
    async def get_application(self):
        settings = Settings.from_env({'ACTIVATION_CODE': 'c', 'PIN': 'p', 'TZ': 'UTC'})
        return create_app(settings, StubFetch(), StubLive(), [lineup_channel()])

    async def test_no_artwork_without_a_key(self):
        self.assertEqual((await self.client.get('/artwork')).status, 404)
        self.assertEqual((await self.client.get('/artwork/poster', params={'title': 'News'})).status, 404)
        self.assertNotIn('/artwork/', await (await self.client.get('/guide.xml')).text())
        self.assertNotIn('TMDB', await (await self.client.get('/')).text())


if __name__ == '__main__':
    unittest.main()
