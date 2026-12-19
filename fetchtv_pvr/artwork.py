"""Show and movie artwork from TMDB for the guide and the recordings.

Fetch's guide and the box carry no programme images, so a title is looked up on TMDB the first time a client
asks for its picture. The match (or the lack of one) and the images are kept in the artwork folder, and the
user can correct a match from the /artwork page: a correction is kept for good.

Matching is strict: a TMDB show or movie whose title is the programme's title, letter for letter once case,
accents and punctuation are set aside. Failing that, a looser comparison also sets aside a leading 'The', the
spaces between words ('Dangerman', 'Danger Man') and British spellings ('Neighbourhood', 'Neighborhood'). A title
with a possessive prefix ("Agatha Christie's Murder On The Orient Express") that matches nothing is looked up
again without it. When both a show and a movie match, the programme's own details decide: season or episode
numbers mean a show, a long programme without them a movie.

The search on the artwork page is fuzzy instead (RapidFuzz): TMDB's results are scored 0-100 against the words
searched for and the likeliest come first, always after the exact matches (strict, then loose). When none is
close, shorter forms of the title are searched as well.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
from rapidfuzz import fuzz

logger = logging.getLogger(__name__)

TMDB_API = 'https://api.themoviedb.org/3'
TMDB_IMAGES = 'https://image.tmdb.org/t/p/'
TMDB_SITE = 'https://www.themoviedb.org'
KINDS = {'poster': ('poster_path', 'w500'), 'landscape': ('backdrop_path', 'w780')}
THUMBNAIL_SIZE = 'w154'  # posters shown on the artwork page's search results
IMAGE_PATH = re.compile(r'/[A-Za-z0-9_-]+\.(?:jpg|jpeg|png|webp)')
SKIP_GENRES = frozenset({'news', 'sports'})  # generic titles ("10 News", "NBL"): a match would be a guess
MOVIE_MINUTES = 75  # a programme this long without season or episode numbers is probably a movie
NOT_FOUND_RETRY_SECONDS = 30 * 86400  # look again for a title TMDB did not have
ERROR_RETRY_SECONDS = 3600  # after TMDB failed to answer, do not ask about that title again for this long
LOOKUPS_AT_ONCE = 4
MATCHER = 2  # raised when matching improves: titles not found by an older matcher are looked up again
# British spellings TMDB usually has in American form; both sides of a comparison are spelt the American way
SPELLINGS = {'neighbour': 'neighbor', 'neighbours': 'neighbors', 'neighbourhood': 'neighborhood',
             'colour': 'color', 'colours': 'colors', 'favourite': 'favorite', 'favourites': 'favorites',
             'honour': 'honor', 'harbour': 'harbor', 'behaviour': 'behavior', 'humour': 'humor',
             'flavour': 'flavor', 'flavours': 'flavors', 'labour': 'labor', 'armour': 'armor', 'rumour': 'rumor',
             'rumours': 'rumors', 'parlour': 'parlor', 'centre': 'center', 'theatre': 'theater', 'metre': 'meter',
             'mum': 'mom', 'jewellery': 'jewelry', 'grey': 'gray', 'pyjamas': 'pajamas', 'defence': 'defense',
             'offence': 'offense', 'programme': 'program', 'travelling': 'traveling', 'traveller': 'traveler',
             'travellers': 'travelers'}
LIKELY_MATCH = 85  # a fuzzy score (0-100) this high needs no searches for shorter forms of the title
SHORTER_WORDS = (3, 2)  # the shorter forms: the title's first words
MEDIA_PREFERENCE = 3  # added to the score of a result of the kind the guide's details point to, for ordering
PREFIX_REST_WORDS = 3  # what is left after a possessive prefix must be this long to be looked up on its own
DETAILS_MAX_AGE_SECONDS = 7 * 86400  # a show's details (seasons, rating) are fetched again after this long
MOVIE_GENRE = 'Movie'  # the genre that makes Jellyfin file a programme under movies (NextPVR and XMLTV alike)
REFERENCE = re.compile(r'(?:themoviedb\.org/)?(tv|movie)/(\d+)', re.IGNORECASE)


class ArtworkError(Exception):
    """TMDB could not be asked, or refused (the message never holds the API key)"""


def normalise(title: str) -> str:
    """A title as compared: lower case, no accents or punctuation, '&' as 'and', single spaces"""
    text = unicodedata.normalize('NFKD', title or '').encode('ascii', 'ignore').decode().casefold()
    text = text.replace('&', ' and ')
    return ' '.join(re.sub(r'[^a-z0-9]+', ' ', text).split())


@dataclass(frozen=True)
class Hint:
    """What the guide or the recording says about a title"""
    genre: str = ''
    episodic: bool = False  # it has a season or an episode number
    minutes: int = 0

    @property
    def skipped(self) -> bool:
        return self.genre.casefold() in SKIP_GENRES

    @property
    def media(self) -> str | None:
        """'tv' or 'movie' when the details point one way, else None"""
        if self.episodic:
            return 'tv'
        if self.minutes >= MOVIE_MINUTES:
            return 'movie'
        return None

    def merge(self, other: Hint) -> Hint:
        return Hint(self.genre or other.genre, self.episodic or other.episodic, max(self.minutes, other.minutes))


def programme_hint(genre, season, episode, start_ms, end_ms) -> Hint:
    """What one guide programme or recording says about its title"""
    minutes = max(0, ((end_ms or 0) - (start_ms or 0)) // 60000)
    return Hint(genre or '', bool(_positive(season) or _positive(episode)), minutes)


@dataclass(frozen=True)
class Facts:
    """What the saved TMDB match and details say about one programme, for the guide and the NextPVR API"""
    movie: bool = False
    year: int | None = None  # a movie's release year
    genres: tuple[str, ...] = ()  # TMDB's genres of the show or movie
    overview: str = ''  # TMDB's description of the whole show or movie
    backdrop: bool = False  # TMDB has a wide picture of it

    def genres_with(self, own: str | None) -> list[str]:
        """The programme's own genre, 'Movie' for a movie, then TMDB's genres, each once"""
        found: list[str] = []
        for genre in (own, MOVIE_GENRE if self.movie else None, *self.genres):
            if genre and genre.casefold() not in {g.casefold() for g in found}:
                found.append(genre)
        return found


def loose_words(title: str) -> list[str]:
    """A title's words as loosely compared: normalised, American spelling, no leading 'the'"""
    words = [SPELLINGS.get(word, word) for word in normalise(title).split()]
    if words[:1] == ['the'] and len(words) > 1:
        words = words[1:]
    return words


def loose(title: str) -> str:
    """A title as compared when nothing matches exactly: no leading 'the', American spelling, no spaces"""
    return ''.join(loose_words(title))


def likeness(query: str, name: str) -> int:
    """How well a TMDB name fits the words searched for, 0-100: the mean of a plain and a word-set comparison
    (a short name inside a long guide title still scores well, a longer name with the same words less), or the
    plain comparison without spaces ('Dangerman', 'Danger Man') if higher"""
    wanted, other = loose_words(query), loose_words(name)
    if not wanted or not other:
        return 0
    spaced, joined = ' '.join(wanted), ' '.join(other)
    mixed = (fuzz.ratio(spaced, joined) + fuzz.token_set_ratio(spaced, joined)) / 2
    return round(max(mixed, fuzz.ratio(''.join(wanted), ''.join(other))))


def _exactness(query: str, item: dict) -> int:
    """2 when a TMDB result's title is the query letter for letter (case, accents and punctuation aside), 1 when
    equal in the loose comparison, else 0: exact matches always come first in a search"""
    titles = _titles(item) - {''}
    if normalise(query) in titles:
        return 2
    return 1 if loose(query) in {loose(title) for title in titles} else 0


def shorter_queries(title: str) -> list[str]:
    """Shorter forms of a title to search for as well: without a possessive prefix, before a colon or dash, and
    its first few words"""
    text = (title or '').strip()
    forms = [without_prefix(text) or '', re.split(r':| - ', text, maxsplit=1)[0]]
    words = text.split()
    forms += [' '.join(words[:count]) for count in SHORTER_WORDS if len(words) > count]
    seen = {normalise(text)}
    shorter = []
    for form in forms:
        key = normalise(form)
        if key and key not in seen:
            seen.add(key)
            shorter.append(form.strip())
    return shorter


def without_prefix(title: str) -> str | None:
    """'Murder On The Orient Express' from "Agatha Christie's Murder On The Orient Express", if long enough"""
    text = (title or '').strip().replace('\u2019', "'")
    mark = text.find("'s ")
    if mark <= 0 or ':' in text[:mark] or "'" in text[:mark]:
        return None
    rest = text[mark + 3:].strip()
    return rest if len(normalise(rest).split()) >= PREFIX_REST_WORDS else None


def parse_reference(text: str) -> tuple[str, int] | None:
    """('tv' or 'movie', id) from a TMDB link (https://www.themoviedb.org/tv/1234-name) or 'tv/1234'"""
    match = REFERENCE.search(text or '')
    return (match.group(1).lower(), int(match.group(2))) if match else None


def _year(item: dict) -> str:
    return (item.get('first_air_date') or item.get('release_date') or '')[:4]


def _titles(item: dict) -> set[str]:
    return {normalise(item.get(field) or '') for field in ('name', 'title', 'original_name', 'original_title')}


def choose(title: str, results: list[dict], hint: Hint) -> dict | None:
    """The search result that is this title: exact matches only, the hinted kind first, then the most popular"""
    shows = [r for r in results if r.get('media_type') in ('tv', 'movie')]
    wanted = normalise(title)
    if not wanted:
        return None
    matches = [r for r in shows if wanted in _titles(r)]
    if not matches:  # a loose match on a movie needs a programme that looks like one ('Common Cause', 1919)
        wanted = loose(title)
        matches = [r for r in shows if wanted in {loose(t) for t in _titles(r)}
                   and (r.get('media_type') == 'tv' or hint.media == 'movie')]
    if not matches:
        return None
    kind = hint.media
    return max(matches, key=lambda r: (r.get('media_type') == kind, bool(r.get('poster_path')),
                                       r.get('popularity') or 0))


class Artwork:
    """Looks titles up on TMDB and keeps the matches and images in a folder"""

    def __init__(self, api_key: str, folder: Path, clock=time.time, api_url: str = TMDB_API,
                 images_url: str = TMDB_IMAGES):
        self._key = api_key
        self._api = api_url
        self._images = images_url
        self._folder = folder
        self._index_path = folder / 'index.json'
        self._clock = clock
        self._http: aiohttp.ClientSession | None = None
        self._entries: dict[str, dict] = {}
        self._failed: dict[str, float] = {}  # title key: when TMDB last failed to answer about it
        self._locks: dict[str, asyncio.Lock] = {}
        self._calls = asyncio.Semaphore(LOOKUPS_AT_ONCE)
        self._details: dict[str, dict | None] = {}  # reference: the details kept on disk, as last read or written
        self._load()

    def open(self) -> None:
        """Start the HTTP session (inside the event loop)"""
        self._http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20))

    async def close(self) -> None:
        if self._http is not None:
            await self._http.close()

    # ---- the saved matches ----
    def _load(self) -> None:
        try:
            data = json.loads(self._index_path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as error:
            logger.warning('Ignoring the artwork index %s: %s', self._index_path, error)
            return
        if isinstance(data, dict):
            self._entries = {k: v for k, v in data.items() if isinstance(v, dict)}

    def _save(self) -> None:
        self._folder.mkdir(parents=True, exist_ok=True)
        temporary = self._index_path.with_suffix('.tmp')
        temporary.write_text(json.dumps(self._entries, indent=1, sort_keys=True), encoding='utf-8')
        os.replace(temporary, self._index_path)

    def entries(self) -> list[dict]:
        """Every title looked up or corrected, by title"""
        return sorted(({'key': key, **entry} for key, entry in self._entries.items()),
                      key=lambda e: normalise(e.get('title', '')))

    def entry(self, title: str) -> dict | None:
        return self._entries.get(normalise(title))

    # ---- images ----
    async def image(self, title: str, kind: str, hint: Hint | None = None) -> Path | None:
        """The saved image file of a title ('poster' or 'landscape'), looking it up first if needed"""
        key = normalise(title)
        hint = hint or Hint()
        if not key or kind not in KINDS:
            return None
        if hint.skipped and (self._entries.get(key) or {}).get('source') != 'user':
            return None
        entry = await self._match(key, title, hint)
        path = (entry or {}).get(KINDS[kind][0])
        if not path:
            return None
        file = self._folder / f"{entry['tmdb'].replace('/', '-')}-{kind}{Path(path).suffix or '.jpg'}"
        if not file.exists():
            try:
                await self._download(self._images + KINDS[kind][1] + path, file)
            except ArtworkError as error:
                logger.info('Could not fetch the %s of %s: %s', kind, title, error)
                return None
        return file

    # ---- details ----
    async def details(self, title: str, hint: Hint | None = None) -> dict | None:
        """What TMDB says about a title's show or movie (see summarise), kept for DETAILS_MAX_AGE_SECONDS; the
        last copy kept when TMDB does not answer, or None when the title has no match"""
        key = normalise(title)
        hint = hint or Hint()
        if not key or (hint.skipped and (self._entries.get(key) or {}).get('source') != 'user'):
            return None
        entry = await self._match(key, title, hint)
        reference = (entry or {}).get('tmdb')
        if not reference:
            return None
        file = self._details_file(reference)
        kept = self._read_details(file)
        if kept and kept.get('tmdb') == reference and self._clock() - kept.get('fetched', 0) < DETAILS_MAX_AGE_SECONDS:
            return kept
        async with self._locks.setdefault('details:' + reference, asyncio.Lock()):
            again = self._read_details(file)
            if again is not kept and again and self._clock() - again.get('fetched', 0) < DETAILS_MAX_AGE_SECONDS:
                return again  # another request fetched them meanwhile
            try:
                item = await self._get(f'/{reference}', {})
            except ArtworkError as error:
                logger.info('Could not fetch the details of %s: %s', title, error)
                return kept if kept and kept.get('tmdb') == reference else None
            details = {**summarise(reference, item), 'fetched': int(self._clock())}
            self._folder.mkdir(parents=True, exist_ok=True)
            temporary = file.with_suffix('.tmp')
            temporary.write_text(json.dumps(details, indent=1, sort_keys=True), encoding='utf-8')
            os.replace(temporary, file)
            self._details[reference] = details
            return details

    def facts(self, title: str, hint: Hint) -> Facts | None:
        """What the saved match and details say about one programme (hint: the programme's own details), without
        asking TMDB: None without a match, and for a programme that does not look like the movie it matched"""
        entry = self._entries.get(normalise(title)) or {}
        reference = entry.get('tmdb')
        chosen = entry.get('source') == 'user'
        if not reference or (hint.skipped and not chosen):
            return None
        movie = reference.startswith('movie/')
        if movie and (hint.episodic or (hint.minutes < MOVIE_MINUTES and not chosen)):
            return None  # a short or numbered programme with a movie's title: likely a different thing
        details = self._kept_details(reference)
        year = str(entry.get('year') or '')
        return Facts(movie=movie, year=int(year) if movie and year.isdigit() else None,
                     genres=tuple(g for g in details.get('genres') or () if isinstance(g, str)),
                     overview=details.get('overview') or '', backdrop=bool(entry.get('backdrop_path')))

    def _kept_details(self, reference: str) -> dict:
        """The details kept on disk for a show or movie, read once, or {}"""
        if reference not in self._details:
            self._details[reference] = self._read_details(self._details_file(reference))
        details = self._details[reference] or {}
        return details if details.get('tmdb') == reference else {}

    async def prepare(self, titles: Mapping[str, Hint]) -> None:
        """Look up the match and details of every title (title: what the guide says about it) that are not kept
        yet or are old, so that facts can answer for them"""
        for title, hint in titles.items():
            if not hint.skipped:
                await self.details(title, hint)

    def _details_file(self, reference: str) -> Path:
        return self._folder / f"{reference.replace('/', '-')}-details.json"

    @staticmethod
    def _read_details(file: Path) -> dict | None:
        try:
            data = json.loads(file.read_text(encoding='utf-8'))
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as error:
            logger.warning('Ignoring %s: %s', file, error)
            return None
        return data if isinstance(data, dict) else None

    async def _match(self, key: str, title: str, hint: Hint) -> dict | None:
        entry = self._entries.get(key)
        if entry is not None and (entry.get('tmdb') or entry.get('source') == 'user'
                                  or (self._clock() - entry.get('checked', 0) < NOT_FOUND_RETRY_SECONDS
                                      and entry.get('matcher', 1) >= MATCHER)):
            return entry
        if self._clock() - self._failed.get(key, -ERROR_RETRY_SECONDS) < ERROR_RETRY_SECONDS:
            return entry
        async with self._locks.setdefault(key, asyncio.Lock()):
            if self._entries.get(key) is not entry:  # another request looked it up meanwhile
                return self._entries.get(key)
            try:
                found = choose(title, await self._search(title), hint)
                shorter = None if found else without_prefix(title)
                if shorter:
                    found = choose(shorter, await self._search(shorter), hint)
            except ArtworkError as error:
                logger.info('Could not look up %s on TMDB: %s', title, error)
                self._failed[key] = self._clock()
                return entry
            self._entries[key] = self._entry(title, found, 'search')
            self._save()
            logger.info('Artwork for %s: %s', title,
                        f"{self._entries[key]['tmdb']} ({self._entries[key]['name']})" if found else 'none on TMDB')
            return self._entries[key]

    def _entry(self, title: str, item: dict | None, source: str, media: str | None = None) -> dict:
        entry = {'title': title, 'source': source, 'checked': int(self._clock()), 'tmdb': None, 'matcher': MATCHER}
        if item:
            media = media or item.get('media_type')
            entry.update(tmdb=f"{media}/{item['id']}", name=item.get('name') or item.get('title') or '',
                         year=_year(item), poster_path=item.get('poster_path'), backdrop_path=item.get('backdrop_path'))
        return entry

    # ---- corrections ----
    async def set_match(self, title: str, reference: str) -> dict:
        """Use this TMDB show or movie for a title from now on"""
        parsed = parse_reference(reference)
        if not normalise(title) or parsed is None:
            raise ArtworkError('Give a TMDB link such as https://www.themoviedb.org/tv/1234 or tv/1234')
        media, number = parsed
        item = await self._get(f'/{media}/{number}', {})
        self._entries[normalise(title)] = self._entry(title, item, 'user', media)
        self._save()
        logger.info('Artwork for %s set by the user to %s/%d', title, media, number)
        return self._entries[normalise(title)]

    def set_none(self, title: str) -> None:
        """Show no picture for a title from now on"""
        if normalise(title):
            self._entries[normalise(title)] = self._entry(title, None, 'user')
            self._save()

    def forget(self, title: str) -> None:
        """Drop what is known about a title, so the next request searches again"""
        self._failed.pop(normalise(title), None)
        if self._entries.pop(normalise(title), None) is not None:
            self._save()

    async def search(self, query: str, hint: Hint | None = None) -> list[dict]:
        """TMDB's shows and movies for a search on the artwork page, the likeliest first, each with its score
        ('match', 0-100). When none is close, shorter forms of the query are searched too."""
        query = (query or '').strip()
        if not normalise(query):
            return []
        found: dict[str, dict] = {}
        self._add_results(found, query, await self._search(query))
        if max((item['match'] for item in found.values()), default=0) < LIKELY_MATCH:
            for shorter in shorter_queries(query):
                self._add_results(found, query, await self._search(shorter))
        kind = (hint or Hint()).media
        ranked = sorted(found.values(), reverse=True, key=lambda item: (
            item['_exact'], item['match'] + (MEDIA_PREFERENCE if item['media'] == kind else 0), item['_popularity']))
        for item in ranked:
            del item['_exact'], item['_popularity']
        return ranked

    def _add_results(self, found: dict[str, dict], query: str, results: list[dict]) -> None:
        for item in results:
            if item.get('media_type') not in ('tv', 'movie') or not isinstance(item.get('id'), int):
                continue
            reference = f"{item['media_type']}/{item['id']}"
            if reference in found:
                continue
            name = item.get('name') or item.get('title') or ''
            original = item.get('original_name') or item.get('original_title') or ''
            poster = item.get('poster_path')
            found[reference] = {'tmdb': reference, 'media': item['media_type'], 'name': name, 'year': _year(item),
                                'original': original, 'overview': item.get('overview') or '',
                                'thumbnail': self.thumbnail(poster) if poster else None,
                                'match': max(likeness(query, name), likeness(query, original) if original else 0),
                                '_exact': _exactness(query, item), '_popularity': item.get('popularity') or 0}

    def thumbnail(self, path: str) -> str | None:
        """The address of a small copy of a TMDB poster, for a browser to load"""
        return self._images + THUMBNAIL_SIZE + path if IMAGE_PATH.fullmatch(path or '') else None

    @property
    def images_origin(self) -> str:
        """Where TMDB's pictures are served from (for the page's Content-Security-Policy)"""
        parts = urlsplit(self._images)
        return f'{parts.scheme}://{parts.netloc}'

    # ---- TMDB ----
    async def _search(self, title: str) -> list[dict]:
        answer = await self._get('/search/multi', {'query': title, 'include_adult': 'false'})
        return answer.get('results') or []

    async def _get(self, path: str, params: dict) -> dict:
        headers = {'Accept': 'application/json'}
        if self._key.startswith('eyJ'):  # an API read access token
            headers['Authorization'] = f'Bearer {self._key}'
        else:  # an API key
            params = {**params, 'api_key': self._key}
        async with self._calls:
            try:
                async with self._session().get(self._api + path, params=params, headers=headers) as response:
                    if response.status != 200:
                        raise ArtworkError(f'TMDB answered HTTP {response.status}')
                    return await response.json()
            except (TimeoutError, aiohttp.ClientError, ValueError) as error:
                raise ArtworkError(f'TMDB did not answer ({type(error).__name__})') from None

    async def _download(self, url: str, file: Path) -> None:
        async with self._calls:
            try:
                async with self._session().get(url) as response:
                    if response.status != 200:
                        raise ArtworkError(f'HTTP {response.status}')
                    data = await response.read()
            except (TimeoutError, aiohttp.ClientError) as error:
                raise ArtworkError(type(error).__name__) from None
        self._folder.mkdir(parents=True, exist_ok=True)
        temporary = file.with_suffix('.part')
        temporary.write_bytes(data)
        os.replace(temporary, file)

    def _session(self) -> aiohttp.ClientSession:
        if self._http is None:
            raise ArtworkError('Artwork is not open')
        return self._http


def _names(item: dict, field: str) -> list[str]:
    return [x['name'] for x in item.get(field) or [] if isinstance(x, dict) and x.get('name')]


def _rating(item: dict) -> float | None:
    """TMDB's user score out of 10, or None when nobody has voted"""
    rating = item.get('vote_average')
    return round(float(rating), 1) if item.get('vote_count') and isinstance(rating, (int, float)) else None


def _show_parts(item: dict) -> dict:
    """What only a show has: seasons, episodes and its networks"""
    return {'seasons': item.get('number_of_seasons'), 'episodes': item.get('number_of_episodes'),
            'networks': _names(item, 'networks')}


def summarise(reference: str, item: dict) -> dict:
    """The parts of TMDB's page for a show or movie ('tv/1234', 'movie/5678') that a guide shows"""
    media = reference.split('/', 1)[0]
    run_times = item.get('episode_run_time') or [None]
    return {
        'tmdb': reference, 'link': f'{TMDB_SITE}/{reference}', 'media': media,
        'name': item.get('name') or item.get('title') or '', 'year': _year(item),
        'tagline': item.get('tagline') or '', 'overview': item.get('overview') or '',
        'genres': _names(item, 'genres'), 'rating': _rating(item), 'votes': item.get('vote_count') or 0,
        'runtime': item.get('runtime') or run_times[0],
        **(_show_parts(item) if media == 'tv' else {'seasons': None, 'episodes': None, 'networks': []}),
        'status': item.get('status') or '',
        'first_aired': item.get('first_air_date') or item.get('release_date') or '',
        'last_aired': item.get('last_air_date') or '',
    }


def tmdb_link(entry: dict) -> str | None:
    return f"{TMDB_SITE}/{entry['tmdb']}" if entry.get('tmdb') else None


def guide_hints(guide, recordings) -> dict[str, Hint]:
    """What the guide's programmes and the box's recordings say about each title"""
    hints: dict[str, Hint] = {}

    def add(title, genre, season, episode, start, end) -> None:
        key = normalise(title or '')
        if not key:
            return
        hint = programme_hint(genre, season, episode, start, end)
        hints[key] = hints[key].merge(hint) if key in hints else hint

    if guide is not None:
        for programme in guide.all():
            add(programme.title, programme.genre, programme.series_no, programme.episode_no, programme.start,
                programme.end)
    for recording in recordings:
        add(recording.name, '', recording.season, recording.episode, recording.program_start, recording.program_end)
    return hints


def _positive(value) -> bool:
    try:
        return int(value) > 0
    except (TypeError, ValueError):
        return False
