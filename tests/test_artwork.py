import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase, TestServer

from fetchtv_pvr.artwork import (DETAILS_MAX_AGE_SECONDS, ERROR_RETRY_SECONDS, NOT_FOUND_RETRY_SECONDS, Artwork,
                                 ArtworkError, Facts, Hint, choose, guide_hints, likeness, loose, normalise,
                                 parse_reference, programme_hint, shorter_queries, summarise, tmdb_link,
                                 without_prefix)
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


SHOW_DETAILS = {'id': 82728, 'name': 'Bluey', 'first_air_date': '2018-10-01', 'last_air_date': '2024-04-14',
                'overview': 'A blue heeler puppy.', 'tagline': '', 'genres': [{'id': 16, 'name': 'Animation'},
                                                                              {'id': 10762, 'name': 'Kids'}],
                'vote_average': 8.64, 'vote_count': 900, 'episode_run_time': [7], 'number_of_seasons': 3,
                'number_of_episodes': 154, 'networks': [{'name': 'ABC Kids'}], 'status': 'Returning Series'}


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


MOVIE_DETAILS = {'id': 12113, 'title': 'Body of Lies', 'release_date': '2008-10-10', 'runtime': 128,
                 'overview': 'A CIA agent.', 'genres': [{'id': 1, 'name': 'Thriller'}, {'id': 2, 'name': 'Drama'}]}


class MatchingTests(unittest.TestCase):
    def test_facts_genres(self):
        facts = Facts(movie=True, genres=('Thriller', 'drama'))
        self.assertEqual(facts.genres_with('Drama'), ['Drama', 'Movie', 'Thriller'])
        self.assertEqual(facts.genres_with(None), ['Movie', 'Thriller', 'drama'])
        self.assertEqual(Facts(genres=('Kids',)).genres_with('Children'), ['Children', 'Kids'])
        self.assertEqual(Facts().genres_with(''), [])

    def test_programme_hint(self):
        self.assertEqual(programme_hint('Drama', '2', '', 0, 30 * 60000), Hint('Drama', True, 30))
        self.assertEqual(programme_hint(None, '', '0', 0, 128 * 60000), Hint('', False, 128))
        self.assertEqual(programme_hint('News', None, None, None, None), Hint('News', False, 0))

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

    def test_likeness(self):
        self.assertEqual(likeness('Friends', 'Friends'), 100)
        self.assertEqual(likeness('Neighbours', 'The Neighbors'), 100)  # the loose comparison's clean-up
        self.assertEqual(likeness('Dangerman', 'Danger Man'), 100)
        self.assertGreater(likeness('Friends', 'Best Friends'), likeness('Friends', 'Thomas & Friends'))
        self.assertGreater(likeness('Friends', 'Thomas & Friends'), likeness('Friends', 'Seinfeld'))
        long_title = 'Lego Masters Grand Masters of The Galaxy'
        self.assertGreater(likeness(long_title, 'LEGO Masters'), likeness(long_title, 'Masters of the Universe'))
        self.assertEqual(likeness('', 'Friends'), 0)
        self.assertEqual(likeness('Friends', '!!'), 0)

    def test_shorter_queries(self):
        self.assertEqual(shorter_queries('Lego Masters Grand Masters of The Galaxy'),
                         ['Lego Masters Grand', 'Lego Masters'])
        self.assertEqual(shorter_queries("Agatha Christie's Murder On The Orient Express"),
                         ['Murder On The Orient Express', "Agatha Christie's Murder", "Agatha Christie's"])
        self.assertEqual(shorter_queries('Star Trek: Discovery'), ['Star Trek'])
        self.assertEqual(shorter_queries('Bluey'), [])
        self.assertEqual(shorter_queries(''), [])

    def test_summarise_a_show_and_a_movie(self):
        show = summarise('tv/82728', SHOW_DETAILS)
        self.assertEqual(show, {
            'tmdb': 'tv/82728', 'link': 'https://www.themoviedb.org/tv/82728', 'media': 'tv', 'name': 'Bluey',
            'year': '2018', 'tagline': '', 'overview': 'A blue heeler puppy.', 'genres': ['Animation', 'Kids'],
            'rating': 8.6, 'votes': 900, 'runtime': 7, 'seasons': 3, 'episodes': 154, 'networks': ['ABC Kids'],
            'status': 'Returning Series', 'first_aired': '2018-10-01', 'last_aired': '2024-04-14'})
        movie = summarise('movie/12113', {'title': 'Body of Lies', 'release_date': '2008-10-10', 'runtime': 128,
                                          'vote_average': 6.7, 'vote_count': 0, 'genres': [{'name': 'Thriller'}, {}],
                                          'number_of_seasons': 9, 'networks': [{'name': 'x'}]})
        self.assertEqual((movie['name'], movie['year'], movie['runtime'], movie['genres']),
                         ('Body of Lies', '2008', 128, ['Thriller']))
        self.assertEqual((movie['rating'], movie['seasons'], movie['episodes'], movie['networks']),
                         (None, None, None, []), 'no rating without votes; seasons and networks are for shows')
        self.assertIsNone(summarise('tv/1', {})['runtime'])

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

    async def test_search_ranks_the_likeliest_first(self):
        self.tmdb.results['Friends'] = [result('tv', 1, 'Thomas & Friends', popularity=50),
                                        result('tv', 2, 'Friends', popularity=40),
                                        result('movie', 3, 'Friends', popularity=60),
                                        {**result('tv', 4, 'Amis', popularity=1), 'original_name': 'Friends'}]
        found = await self.art.search('Friends')
        self.assertEqual([(r['tmdb'], r['match']) for r in found][:3], [('movie/3', 100), ('tv/2', 100), ('tv/4', 100)])
        self.assertEqual(found[-1]['tmdb'], 'tv/1')
        self.assertNotIn('_popularity', found[0])
        found = await self.art.search('Friends', Hint(episodic=True))  # the guide says a show: shows first on a tie
        self.assertEqual([r['tmdb'] for r in found][:3], ['tv/2', 'tv/4', 'movie/3'])
        self.assertEqual(self.tmdb.searches, ['Friends', 'Friends'])  # a close match: no shorter searches

    async def test_exact_matches_stay_at_the_top(self):
        self.tmdb.results['Neighbours'] = [result('tv', 1, 'Bad Neighbours', popularity=90),
                                           result('tv', 2, 'The Neighbors', popularity=80),
                                           result('movie', 3, 'Neighbours', popularity=1),
                                           result('tv', 4, 'Neighbours!', popularity=5)]
        # the guide says a show, and the shows are more popular: the exact titles still come first, strict ones
        # before the loose one, then the rest
        found = await self.art.search('Neighbours', Hint(episodic=True))
        self.assertEqual([r['tmdb'] for r in found], ['tv/4', 'movie/3', 'tv/2', 'tv/1'])
        self.assertEqual([r['match'] for r in found][:3], [100, 100, 100])

    async def test_search_tries_shorter_forms_when_nothing_is_close(self):
        title = 'Lego Masters Grand Masters of The Galaxy'
        self.tmdb.results[title] = [result('tv', 9, 'Masters of the Universe')]
        self.tmdb.results['Lego Masters'] = [result('tv', 5, 'LEGO Masters'),
                                             result('tv', 9, 'Masters of the Universe')]
        found = await self.art.search(title)
        self.assertEqual(self.tmdb.searches, [title, 'Lego Masters Grand', 'Lego Masters'])
        self.assertEqual([r['tmdb'] for r in found], ['tv/5', 'tv/9'])  # merged, each once, the likeliest first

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

    async def test_details_are_fetched_once_and_kept_for_a_while(self):
        self.tmdb.results['Bluey'] = [result('tv', 82728, 'Bluey')]
        self.tmdb.details['tv/82728'] = SHOW_DETAILS
        details = await self.art.details('Bluey', Hint(episodic=True))
        self.assertEqual((details['name'], details['seasons'], details['rating']), ('Bluey', 3, 8.6))
        self.assertEqual(details['fetched'], int(self.clock.now))
        calls = len(self.tmdb.auth)
        self.assertEqual(await self.art.details('BLUEY'), details)
        self.assertEqual(len(self.tmdb.auth), calls, 'kept, not asked again')
        reloaded = self.tmdb.artwork(self.path, clock=self.clock)
        reloaded.open()
        self.addAsyncCleanup(reloaded.close)
        self.assertEqual(await reloaded.details('Bluey'), details, 'kept on disk')
        self.tmdb.details['tv/82728'] = {**SHOW_DETAILS, 'number_of_seasons': 4}
        self.clock.now += DETAILS_MAX_AGE_SECONDS
        self.assertEqual((await self.art.details('Bluey'))['seasons'], 4, 'fetched again once old')

    async def test_details_fall_back_to_the_kept_copy_when_tmdb_fails(self):
        self.tmdb.results['Bluey'] = [result('tv', 82728, 'Bluey')]
        self.tmdb.details['tv/82728'] = SHOW_DETAILS
        kept = await self.art.details('Bluey')
        self.clock.now += DETAILS_MAX_AGE_SECONDS
        self.tmdb.fail = True
        self.assertEqual(await self.art.details('Bluey'), kept)
        (self.path / 'tv-82728-details.json').unlink()
        self.assertIsNone(await self.art.details('Bluey'), 'nothing kept and no answer')

    async def test_details_follow_a_correction(self):
        self.tmdb.results['Bluey'] = [result('tv', 82728, 'Bluey')]
        self.tmdb.details['tv/82728'] = SHOW_DETAILS
        self.tmdb.details['tv/1'] = {'id': 1, 'name': 'Other Bluey'}
        await self.art.details('Bluey')
        await self.art.set_match('Bluey', 'tv/1')
        self.assertEqual((await self.art.details('Bluey'))['name'], 'Other Bluey')

    async def test_no_details_without_a_match(self):
        self.assertIsNone(await self.art.details('Nothing Like It'))
        self.assertIsNone(await self.art.details('  '))
        self.assertIsNone(await self.art.details('10 News', Hint(genre='News')))
        self.assertEqual(self.tmdb.searches, ['Nothing Like It'])

    async def test_unreadable_details_are_fetched_again(self):
        self.tmdb.results['Bluey'] = [result('tv', 82728, 'Bluey')]
        self.tmdb.details['tv/82728'] = SHOW_DETAILS
        await self.art.details('Bluey')
        (self.path / 'tv-82728-details.json').write_text('not json')
        self.assertEqual((await self.art.details('Bluey'))['name'], 'Bluey')

    async def test_facts_use_only_what_is_kept(self):
        long_film, short = Hint('Drama', False, 130), Hint('Drama', False, 30)
        self.assertIsNone(self.art.facts('Body Of Lies', long_film), 'nothing looked up yet')
        self.assertEqual(self.tmdb.searches, [], 'and facts do not look it up')
        self.tmdb.results['Body Of Lies'] = [result('movie', 12113, 'Body of Lies', year='2008')]
        await self.art.image('Body Of Lies', 'poster', long_film)
        self.assertEqual(self.art.facts('Body Of Lies', long_film), Facts(movie=True, year=2008, backdrop=True))
        self.tmdb.details['movie/12113'] = MOVIE_DETAILS
        await self.art.details('Body Of Lies', long_film)
        self.assertEqual(self.art.facts('body of lies!', long_film),
                         Facts(movie=True, year=2008, genres=('Thriller', 'Drama'), overview='A CIA agent.',
                               backdrop=True))
        reloaded = self.tmdb.artwork(self.path, clock=self.clock)
        self.assertEqual(reloaded.facts('Body Of Lies', long_film).genres, ('Thriller', 'Drama'), 'kept on disk')
        self.assertIsNone(self.art.facts('Body Of Lies', short), 'too short for the movie it matched')
        self.assertIsNone(self.art.facts('Body Of Lies', Hint('Drama', True, 130)), 'an episode is not a movie')
        self.assertIsNone(self.art.facts('Body Of Lies', Hint('News', False, 130)))

    async def test_facts_of_a_show_and_of_corrections(self):
        self.tmdb.results['Bluey'] = [result('tv', 82728, 'Bluey', backdrop=None)]
        self.tmdb.details['tv/82728'] = SHOW_DETAILS
        await self.art.details('Bluey', Hint(episodic=True))
        episode = Hint('Children', True, 10)
        self.assertEqual(self.art.facts('Bluey', episode),
                         Facts(genres=('Animation', 'Kids'), overview='A blue heeler puppy.'))
        self.tmdb.details['movie/5'] = {**MOVIE_DETAILS, 'id': 5}
        await self.art.set_match('Bluey', 'movie/5')
        self.assertIsNone(self.art.facts('Bluey', episode), 'numbered: not a movie, even when chosen')
        short = self.art.facts('Bluey', Hint('Children', False, 10))
        self.assertEqual((short.movie, short.genres), (True, ()), 'the user chose a movie: details not fetched yet')
        await self.art.details('Bluey')
        self.assertEqual(self.art.facts('Bluey', Hint('Children', False, 10)).genres, ('Thriller', 'Drama'))
        self.art.set_none('Bluey')
        self.assertIsNone(self.art.facts('Bluey', episode))
        self.art.set_none('10 News')
        await self.art.set_match('10 News', 'tv/82728')
        self.assertIsNotNone(self.art.facts('10 News', Hint('News', False, 30)), 'a chosen match counts for news')

    async def test_prepare_looks_up_matches_and_details(self):
        self.tmdb.results['Bluey'] = [result('tv', 82728, 'Bluey')]
        self.tmdb.details['tv/82728'] = SHOW_DETAILS
        await self.art.prepare({'Bluey': Hint(episodic=True), '10 News': Hint('News'), 'Unknown': Hint()})
        self.assertEqual(self.tmdb.searches, ['Bluey', 'Unknown'])
        self.assertEqual(self.art.facts('Bluey', Hint(episodic=True)).genres, ('Animation', 'Kids'))
        calls = len(self.tmdb.auth)
        await self.art.prepare({'Bluey': Hint(episodic=True)})
        self.assertEqual(len(self.tmdb.auth), calls, 'kept: nothing asked again')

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
        self.api = NextPvr(settings, fetch, StubLive(), [lineup_channel()], ids=IdMap(None), sessions=self.sessions)
        return create_app(settings, fetch, StubLive(), [lineup_channel()], self.api, self.art)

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

    async def test_details(self):
        self.tmdb.results['Body Of Lies'] = [result('movie', 12113, 'Body of Lies')]
        self.tmdb.details['movie/12113'] = {'title': 'Body of Lies', 'release_date': '2008-10-10', 'runtime': 128}
        response = await self.client.get('/artwork/details', params={'title': 'Body Of Lies'})
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers['Cache-Control'], 'max-age=3600')
        body = await response.json()
        self.assertEqual((body['name'], body['media'], body['runtime']), ('Body of Lies', 'movie', 128))
        self.assertEqual((await self.client.get('/artwork/details', params={'title': '10 News'})).status, 404)
        self.assertEqual((await self.client.get('/artwork/details')).status, 404)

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

    async def test_guide_and_listings_carry_what_tmdb_says(self):
        self.tmdb.results['Body Of Lies'] = [result('movie', 12113, 'Body of Lies', year='2008')]
        self.tmdb.details['movie/12113'] = MOVIE_DETAILS
        await self.art.prepare({'Body Of Lies': Hint('Drama', False, 600)})
        body = await (await self.client.get('/guide.xml')).text()
        base = str(self.client.make_url('')).rstrip('/')
        self.assertIn('<date>2008</date>', body)
        self.assertIn('<category lang="en">Drama</category>\n  <category lang="en">Movie</category>\n'
                      '  <category lang="en">Thriller</category>\n', body)
        self.assertEqual(body.count('<category lang="en">Drama</category>'), 1)
        self.assertIn(f'<image type="backdrop" orient="L">{base}/artwork/landscape?title=Body+Of+Lies</image>', body)
        self.assertNotIn('<desc lang="en">A CIA agent.</desc>', body)  # the guide's own synopsis is kept
        self.assertEqual(body.count('<image '), 1)  # not for the news

        from fetchtv_pvr.nextpvr import md5_hex
        sid, salt = self.sessions.initiate('jellyfin', '127.0.0.1')
        self.sessions.login(sid, md5_hex(f':{md5_hex("1234")}:{salt}'), '127.0.0.1')
        await self.client.get('/service', params={'method': 'channel.list', 'sid': sid})
        with patch.object(self.api, 'recordings', return_value=[]):  # the stub box has none
            response = await self.client.get('/service', params={'method': 'channel.listings', 'channel_id': '1',
                                                                 'sid': sid})
        listing = (await response.json())['listings'][0]
        self.assertEqual((listing['name'], listing['genres'], listing['year']),
                         ('Body Of Lies', ['Drama', 'Movie', 'Thriller'], 2008))

    async def test_page_and_choices(self):
        self.tmdb.results['Body Of Lies'] = [result('tv', 1, 'Body Of Lies')]
        await self.client.get('/artwork/poster', params={'title': 'Body Of Lies'})
        response = await self.client.get('/artwork')
        page = await response.text()
        self.assertIn('Body Of Lies (2001)</a>', page)
        self.assertIn('themoviedb.org/tv/1', page)
        self.assertIn('data-title="Body Of Lies" data-tmdb="tv/1" data-chosen="">Search TMDB</button>', page)
        self.assertIn('<script src="/artwork/artwork.js" defer></script>', page)
        self.assertIn('not endorsed or certified by TMDB', page)
        self.assertIn('<a href="/artwork" aria-current="page">Artwork</a>', page)
        self.assertIn('<a href="/artwork">Artwork</a>', await (await self.client.get('/')).text())
        policy = response.headers['Content-Security-Policy']
        self.assertIn(f"img-src 'self' {self.art.images_origin};", policy)
        self.assertIn("script-src 'self'; connect-src 'self'", policy)
        script = await self.client.get('/artwork/artwork.js')
        self.assertEqual(script.headers['Content-Type'], 'text/javascript; charset=utf-8')
        self.assertIn('showModal', await script.text())

        self.tmdb.details['movie/12113'] = result('movie', 12113, 'Body of Lies', year='2008')
        response = await self.client.post('/artwork', data={'title': 'Body Of Lies', 'action': 'set', 'q': 'body',
                                                            'reference': 'movie/12113'}, allow_redirects=False)
        self.assertEqual((response.status, response.headers['Location']), (303, '/artwork?q=body'))
        page = await (await self.client.get('/artwork', params={'q': 'body'})).text()
        self.assertIn('Body of Lies (2008)</a> <small>(your choice)</small>', page)
        self.assertIn('data-tmdb="movie/12113" data-chosen="yes"', page)
        self.assertIn('<input type="hidden" name="q" value="body">', page)

        response = await self.client.post('/artwork', data={'title': 'Body Of Lies', 'action': 'none'},
                                          allow_redirects=False)
        self.assertEqual(response.headers['Location'], '/artwork')
        self.assertIsNone(self.art.entry('Body Of Lies')['tmdb'])
        await self.client.post('/artwork', data={'title': 'Body Of Lies', 'action': 'automatic'})
        self.assertIsNone(self.art.entry('Body Of Lies'))

    async def test_the_dialog_search(self):
        movie = {**result('movie', 12113, 'Body of Lies', year='2008', poster='/abc.jpg'),
                 'original_title': 'Corps de mensonges', 'overview': 'A CIA agent.'}
        person = {'media_type': 'person', 'id': 7, 'name': 'Someone'}
        self.tmdb.results['body lies'] = [movie, result('tv', 1, 'Body Of Lies', poster=None), person,
                                          result('tv', 9, 'Odd', poster='../x.jpg')]
        response = await self.client.get('/artwork/search.json', params={'q': 'body lies'})
        found = (await response.json())['results']
        self.assertEqual([r['tmdb'] for r in found], ['movie/12113', 'tv/1', 'tv/9'])
        self.assertEqual(found[0], {'tmdb': 'movie/12113', 'media': 'movie', 'name': 'Body of Lies', 'year': '2008',
                                    'original': 'Corps de mensonges', 'overview': 'A CIA agent.',
                                    'thumbnail': f'{self.tmdb.server.make_url("/img/")}w154/abc.jpg',
                                    'match': likeness('body lies', 'Body of Lies')})
        self.assertIsNone(found[1]['thumbnail'])
        self.assertIsNone(found[2]['thumbnail'])  # not a TMDB image path
        self.assertEqual((await (await self.client.get('/artwork/search.json')).json())['results'], [])
        self.tmdb.fail = True
        response = await self.client.get('/artwork/search.json', params={'q': 'x'})
        self.assertEqual((response.status, await response.json()), (502, {'error': 'TMDB answered HTTP 503'}))

    async def test_bad_choices(self):
        response = await self.client.post('/artwork', data={'title': 'X', 'action': 'set', 'reference': 'nope'})
        self.assertEqual(response.status, 400)
        self.assertIn('Give a TMDB link', await response.text())
        self.assertEqual((await self.client.post('/artwork', data={'title': '', 'action': 'none'})).status, 400)
        self.assertEqual((await self.client.post('/artwork', data={'title': 'X', 'action': 'odd'})).status, 400)
        response = await self.client.post('/artwork', data={'title': 'X', 'action': 'none'},
                                          headers={'Origin': 'http://elsewhere.example.lan'})
        self.assertEqual(response.status, 403)
        self.assertIsNone(self.art.entry('X'))


class PrepareTests(AioHTTPTestCase):
    async def get_application(self):
        self.tmdb = FakeTmdb()
        await self.tmdb.server.start_server()
        self.tmdb.results['Body Of Lies'] = [result('movie', 12113, 'Body of Lies', year='2008')]
        self.tmdb.details['movie/12113'] = MOVIE_DETAILS
        self.folder = tempfile.TemporaryDirectory()
        self.art = self.tmdb.artwork(Path(self.folder.name))
        self.art.open()
        fetch = StubFetch()
        fetch.changed_at = 1
        fetch.box.recordings = SimpleNamespace(active=[], items={})
        fetch._guide = Guide(epg({'500001': [row(1, 'Body Of Lies', 0, 10 ** 13),
                                             row(2, '10 News', 10 ** 13, 10 ** 13 + HOUR_MS, genre='News')]}))
        settings = Settings.from_env({'ACTIVATION_CODE': 'c', 'PIN': 'p', 'TZ': 'UTC', 'TMDB_API_KEY': KEY,
                                      'DATA_DIR': self.folder.name})
        return create_app(settings, fetch, StubLive(), [lineup_channel()], None, self.art, prepare=True)

    async def asyncTearDown(self):
        await super().asyncTearDown()
        await self.art.close()
        await self.tmdb.server.close()
        self.folder.cleanup()

    async def test_the_guide_titles_are_looked_up_in_the_background(self):
        for _ in range(200):
            if self.art.facts('Body Of Lies', Hint('Drama', False, 600)) is not None and len(self.tmdb.auth) >= 2:
                break
            await asyncio.sleep(0.01)
        self.assertEqual(self.tmdb.searches, ['Body Of Lies'], 'not the news')
        body = await (await self.client.get('/guide.xml')).text()
        self.assertIn('<category lang="en">Movie</category>', body)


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
