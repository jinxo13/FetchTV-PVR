"""A NextPVR-style backend (its v5 JSON API) for the box's own recordings, schedule and series.

Media servers with a NextPVR client (Jellyfin's NextPVR plugin) list the box's recordings and play them from
the box, schedule recordings and series on the box, delete recordings, and watch live TV.

Clients log in with a PIN: session.initiate gives a session id and a salt, and session.login sends
md5(':' + md5(PIN) + ':' + salt). Every other call carries the session id. Ids are small numbers from an
IdMap, because the clients read them as 32-bit integers.
"""
from __future__ import annotations

import hashlib
import hmac
import inspect
import json
import logging
import os
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path

from aiohttp import web

from fetchtv_pvr import __version__
from fetchtv_pvr.artwork import Artwork, Facts, programme_hint
from fetchtv_pvr.config import Settings
from fetchtv_pvr.fetch import FetchError, FetchService, now_ms
from fetchtv_pvr.guide import RATINGS
from fetchtv_pvr.ids import IdMap
from fetchtv_pvr.lineup import LineupChannel
from fetchtv_pvr.live import LiveManager
from fetchtv_pvr.playback import serve_recording

logger = logging.getLogger(__name__)

API_VERSION = 60200  # the NextPVR version reported: clients switch features on by it
SESSION_IDLE_SECONDS = 30 * 86400
SESSION_SAVE_SECONDS = 3600  # how often a session's last use is written down while it is in use
MAX_SESSIONS = 64
LOGIN_FAILURES = 5  # failed logins from one address before it must wait
LOGIN_LOCKOUT_SECONDS = 60
SERIES_TYPES = ('1', '2')  # NextPVR "record series" types; a Fetch series tag is all episodes on one channel
OPEN_METHODS = frozenset({'session.initiate', 'session.login', 'session.valid', 'channel.icon',
                          'channel.show.artwork'})


def md5_hex(text: str) -> str:
    """NextPVR's login hash (its protocol, not a password store)"""
    return hashlib.md5(text.encode(), usedforsecurity=False).hexdigest()


@dataclass
class Session:
    salt: str
    device: str
    remote: str | None
    logged_in: bool = False
    last_used: float = field(default_factory=time.time)
    saved_use: float = 0.0  # last_used as last written to the file


class Sessions:
    """
    Client sessions, with a limit on failed logins per address.

    Logged-in sessions are kept in a file (when given one), so clients stay logged in when the server restarts:
    Jellyfin's plugin keeps its session id and does not always log in again, and live TV then fails until it
    does. The file is only readable by its owner, since a session id is as good as the PIN. It also holds a
    fingerprint of the PIN, so changing the PIN logs every client out.
    """

    def __init__(self, pin: str, clock=time.time, path: Path | None = None):
        self._pin_hash = md5_hex(pin)
        self._fingerprint = hashlib.sha256(f'fetchtv-pvr sessions:{self._pin_hash}'.encode()).hexdigest()
        self._clock = clock
        self._path = path
        self._sessions: dict[str, Session] = {}
        self._failures: dict[str, tuple[int, float]] = {}
        self._load()

    def initiate(self, device: str, remote: str | None) -> tuple[str, str]:
        self._expire()
        if len(self._sessions) >= MAX_SESSIONS:
            oldest = min(self._sessions, key=lambda sid: self._sessions[sid].last_used)
            if self._sessions.pop(oldest).logged_in:
                self._save()
        sid, salt = secrets.token_hex(16), secrets.token_hex(16)
        self._sessions[sid] = Session(salt, device[:40], remote, last_used=self._clock())
        return sid, salt

    def locked_out(self, remote: str | None) -> bool:
        count, since = self._failures.get(remote or '', (0, 0.0))
        return count >= LOGIN_FAILURES and self._clock() - since < LOGIN_LOCKOUT_SECONDS

    def login(self, sid: str, digest: str, remote: str | None) -> bool:
        session = self._sessions.get(sid)
        if session is None or self.locked_out(remote):
            return False
        expected = md5_hex(f':{self._pin_hash}:{session.salt}')
        if hmac.compare_digest(expected, digest.lower()):
            session.logged_in = True
            session.last_used = self._clock()
            self._failures.pop(remote or '', None)
            self._save()
            return True
        count, since = self._failures.get(remote or '', (0, self._clock()))
        if self._clock() - since >= LOGIN_LOCKOUT_SECONDS:
            count, since = 0, self._clock()
        self._failures[remote or ''] = (count + 1, since)
        logger.warning('NextPVR login with a wrong PIN from %s', remote)
        return False

    def valid(self, sid: str | None) -> bool:
        session = self._sessions.get(sid or '')
        if session is None or not session.logged_in or self._clock() - session.last_used > SESSION_IDLE_SECONDS:
            return False
        session.last_used = self._clock()
        if session.last_used - session.saved_use >= SESSION_SAVE_SECONDS:
            self._save()
        return True

    def _expire(self) -> None:
        now = self._clock()
        expired = [sid for sid, s in self._sessions.items() if now - s.last_used > SESSION_IDLE_SECONDS]
        for sid in expired:
            del self._sessions[sid]
        if expired:
            self._save()

    def _load(self) -> None:
        if self._path is None:
            return
        try:
            data = json.loads(self._path.read_text(encoding='utf-8'))
            if data.get('pin') != self._fingerprint:
                logger.info('The NextPVR PIN changed: clients must log in again')
                return
            now = self._clock()
            for sid, saved in data['sessions'].items():
                last_used = float(saved['last_used'])
                if now - last_used <= SESSION_IDLE_SECONDS:
                    self._sessions[str(sid)] = Session(str(saved['salt']), str(saved['device'])[:40], None,
                                                       logged_in=True, last_used=last_used, saved_use=last_used)
        except FileNotFoundError:
            return
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            logger.warning('Ignoring unreadable %s: NextPVR clients must log in again', self._path)
            self._sessions.clear()

    def _save(self) -> None:
        if self._path is None:
            return
        kept = {sid: s for sid, s in self._sessions.items() if s.logged_in}
        data = {'pin': self._fingerprint,
                'sessions': {sid: {'salt': s.salt, 'device': s.device, 'last_used': s.last_used}
                             for sid, s in kept.items()}}
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self._path.with_suffix('.tmp')
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(descriptor, 'w', encoding='utf-8') as file:
                json.dump(data, file)
            os.replace(temporary, self._path)
        except OSError as error:
            logger.warning('Could not save NextPVR sessions to %s: %s', self._path, error)
            return
        for session in kept.values():
            session.saved_use = session.last_used


def ok(**fields) -> web.Response:
    return web.json_response({'stat': 'ok', **fields})


def fail(message: str, code: int = 1) -> web.Response:
    return web.json_response({'stat': 'fail', 'code': code, 'msg': message})


def _int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _series_padding_minutes(value) -> int:
    """Fetch reports series padding scaled by 1000, while NextPVR uses whole minutes."""
    minutes = max(0, _int(value))
    # Some series data already uses the minute values sent when booking.
    return minutes // 1000 if minutes >= 1000 else minutes


def _number(value) -> int | None:
    """A season or episode number from Fetch ('' or text when unknown)"""
    number = _int(str(value).strip(), 0) if value not in (None, '') else 0
    return number if number > 0 else None


class NextPvr:
    """The API's state: who is logged in, and the numbers given to Fetch's ids"""

    def __init__(self, settings: Settings, fetch: FetchService, live: LiveManager, lineup: list[LineupChannel],
                 ids: IdMap | None = None, sessions: Sessions | None = None):
        self.settings = settings
        self.fetch = fetch
        self.live = live
        self.lineup = lineup
        self.ids = ids if ids is not None else IdMap(settings.data_dir / 'nextpvr-ids.json')
        self.sessions = sessions if sessions is not None else Sessions(
            settings.nextpvr_pin, path=settings.data_dir / 'nextpvr-sessions.json')

    # ---- channels ----
    def channel_number(self, channel: LineupChannel) -> int:
        return self.ids.number('channel', channel.channel_id)

    def lineup_channel(self, fetch_channel_id) -> LineupChannel | None:
        """The lineup's channel for a Fetch channel id: that id, or the lineup's id for the same guide channel"""
        fetch_channel_id = str(fetch_channel_id)
        channel = next((c for c in self.lineup if c.channel_id == fetch_channel_id), None)
        if channel is None:
            epg_id = getattr(self.fetch.box.dvb_channels.get(fetch_channel_id), 'epg_id', None)
            channel = next((c for c in self.lineup if epg_id is not None and str(c.epg_id) == str(epg_id)), None)
        return channel

    def channel_id_for(self, fetch_channel_id) -> int:
        channel = self.lineup_channel(fetch_channel_id)
        return self.channel_number(channel) if channel else self.ids.number('channel', fetch_channel_id)

    def channel_by_number(self, number) -> LineupChannel | None:
        channel_id = self.ids.key('channel', number)
        return next((c for c in self.lineup if c.channel_id == channel_id), None)

    def channel_json(self, channel: LineupChannel) -> dict:
        major, _, minor = channel.number.partition('.')
        return {'channelId': self.channel_number(channel), 'channelNumber': _int(major),
                'channelMinor': _int(minor), 'channelNumberFormated': channel.number, 'channelType': 1,
                'channelName': channel.name, 'channelDetails': channel.name, 'channelIcon': bool(channel.logo_url)}

    # ---- programmes ----
    def event_number(self, channel_id: str, program_id) -> int:
        return self.ids.number('event', f'{channel_id}/{program_id}')

    def event(self, number):
        """(channel, programme) for an event number, or (None, None)"""
        key = self.ids.key('event', number)
        guide = self.fetch.guide()
        if key is None or guide is None:
            return None, None
        channel_id, _, program_id = key.partition('/')
        channel = next((c for c in self.lineup if c.channel_id == channel_id), None)
        if channel is None:
            return None, None
        programme = next((p for p in guide.programmes(channel.epg_id) if str(p.program_id) == program_id), None)
        return (channel, programme) if programme is not None else (None, None)

    def listing_json(self, channel: LineupChannel, programme, scheduled: dict, artwork: Artwork | None = None) -> dict:
        recording = scheduled.get(str(programme.program_id))
        rating = RATINGS.get(programme.rating) if isinstance(programme.rating, int) else None
        hint = programme_hint(programme.genre, programme.series_no, programme.episode_no, programme.start,
                              programme.end)
        facts = (artwork.facts(programme.title, hint) if artwork is not None and programme.title else None) or Facts()
        data = {'id': self.event_number(channel.channel_id, programme.program_id), 'name': programme.title,
                'description': programme.synopsis or facts.overview, 'subtitle': programme.episode_title or None,
                'genres': facts.genres_with(programme.genre), 'firstrun': True,
                'start': programme.start // 1000, 'end': programme.end // 1000, 'rating': rating or '',
                'season': _number(programme.series_no), 'episode': _number(programme.episode_no)}
        if facts.year:
            data['year'] = facts.year
        if recording is not None:
            data['recordingStatus'] = self.status(recording)
            data['recordingId'] = self.ids.number('recording', recording.id)
        return data

    # ---- recordings ----
    def status(self, recording) -> str:
        if self.fetch.is_recording(recording.id):
            return 'recording'
        if recording.id in self.fetch.box.recordings.future:
            return 'pending'
        return 'ready' if recording.size else 'failed'  # finished with nothing recorded

    def recordings(self) -> list:
        """The box's recordings, scheduled ones included, without live TV's temporary ones and deleted ones"""
        box = self.fetch.box.recordings
        hidden = self.fetch.deleted | (self.live.temporary_ids - self.fetch.kept)
        now = now_ms()
        found = dict(box.items)
        found.update(box.future)
        shown = []
        for recording in found.values():
            # A cancelled pre-booking can stay in the box cache past its scheduled start.
            if recording.id in hidden or recording.pending_delete or self.fetch.gone(recording.id):
                continue
            if recording.id not in box.future and (recording.record_start or 0) > now:
                continue  # a cancelled booking
            shown.append(recording)
        return shown

    def series_number(self, recording) -> int:
        link = str(recording.series_id or '')
        if link and any(str(s.series_link) == link for s in self.fetch.box.recordings.series):
            return self.ids.number('recurring', link)
        return 0

    def recording_json(self, recording, artwork: Artwork | None = None) -> dict:
        hint = programme_hint('', recording.season, recording.episode, recording.program_start,
                              recording.program_end)
        facts = (artwork.facts(recording.name, hint) if artwork is not None and recording.name else None) or Facts()
        start = (recording.program_start or recording.record_start) // 1000
        end = (recording.program_end or recording.record_end) // 1000
        lead = max(0, (recording.program_start - recording.record_start) // 60000) if recording.record_start else 0
        lag = max(0, (recording.record_end - recording.program_end) // 60000) if recording.record_end else 0
        recurring = self.series_number(recording)
        data = {'id': self.ids.number('recording', recording.id), 'name': recording.name or '',
                'desc': recording.description or facts.overview, 'subtitle': recording.episode_title or None,
                'startTime': start, 'duration': max(0, end - start), 'season': _number(recording.season),
                'episode': _number(recording.episode),
                'epgEventId': self.event_number(recording.channel_id, recording.program_id),
                'status': self.status(recording), 'rating': '', 'channel': recording.channel_name or '',
                'channelId': self.channel_id_for(recording.channel_id), 'prePadding': lead,
                'postPadding': lag, 'file': f'{recording.id}.ts', 'playbackPosition': 0,
                'played': bool(recording.view_count), 'recurring': bool(recurring), 'recurringParent': recurring,
                'firstrun': True, 'size': recording.size or 0, 'genres': facts.genres_with(None)}
        if facts.year:
            data['year'] = facts.year
        return data

    def find_recording(self, number):
        key = self.ids.key('recording', number)
        if key is None:
            return None
        return next((r for r in self.recordings() if str(r.id) == key), None)

    # ---- series ----
    def recurring_json(self, series) -> dict:
        return {'id': self.ids.number('recurring', series.series_link), 'type': 2, 'name': series.name,
                'channelId': self.channel_id_for(series.channel_id),
                'channel': series.channel_name or '', 'period': 'All episodes on this channel',
                'keep': _int(series.episodes_to_keep), 'prePadding': _series_padding_minutes(series.lead_time),
                'postPadding': _series_padding_minutes(series.lag_time), 'epgTitle': series.name,
                'directoryId': '', 'days': None,
                'enabled': True, 'onlyNewEpisodes': False, 'startTimeTicks': 0, 'endTimeTicks': 0}

    def series_program_id(self, series_link: str) -> str:
        """A programme of the series (the box's cancel message names one); '' if none is known"""
        for recording in self.fetch.box.recordings.future.values():
            if str(recording.series_id) == series_link:
                return str(recording.program_id)
        guide = self.fetch.guide()
        if guide is not None:
            for channel in self.lineup:
                for programme in guide.programmes(channel.epg_id):
                    if str(programme.series_link) == series_link:
                        return str(programme.program_id)
        return ''


API = web.AppKey('nextpvr', NextPvr)


# ---- methods ----
def session_initiate(api: NextPvr, request: web.Request, query) -> web.Response:
    sid, salt = api.sessions.initiate(query.get('device', ''), request.remote)
    return ok(sid=sid, salt=salt)


def session_login(api: NextPvr, request: web.Request, query) -> web.Response:
    if api.sessions.login(query.get('sid', ''), query.get('md5', ''), request.remote):
        return ok(sid=query.get('sid'))
    return fail('Login failed', 3)


def session_valid(api: NextPvr, _request, query) -> web.Response:
    return ok() if api.sessions.valid(query.get('sid')) else fail('Invalid session', 8)


def setting_list(_api, _request, _query) -> web.Response:
    return ok(version=f'FetchTV-PVR {__version__}', nextPVRVersion=API_VERSION,
              readableVersion=f'6.2.0 (FetchTV-PVR {__version__})', liveTimeshift=False,
              liveTimeshiftBufferInfo=False, channelsUseSegmenter=False, recordingsUseSegmenter=False,
              whatsNewDays=7, skipForwardSeconds=30, skipBackSeconds=10, skipFfSeconds=60, skipRwSeconds=60,
              recordingView='', prePadding=3, postPadding=5, confirmOnDelete=True, showNewInGuide=True,
              slipSeconds=0, recordingDirectories='', channelDetailsLevel=False,
              time=time.strftime('%Y-%m-%dT%H:%M:%S'), timeEpoch=int(time.time()))


def setting_get(_api, request: web.Request, query) -> web.Response:
    """Only the setting the plugin acts on: with TMDB artwork on, it then asks for guide programmes' pictures too"""
    from fetchtv_pvr.web import ARTWORK  # web imports this module to add its routes

    if query.get('key', '').rsplit('/', 1)[-1] == 'ArtworkFromSchedulesDirect':
        return ok(value='true' if request.app.get(ARTWORK) is not None else 'false')
    return ok(value='')


def channel_list(api: NextPvr, _request, _query) -> web.Response:
    return ok(channels=[api.channel_json(c) for c in api.lineup])


def channel_icon(api: NextPvr, _request, query) -> web.Response:
    channel = api.channel_by_number(query.get('channel_id'))
    if channel is None or not channel.logo_url:
        raise web.HTTPNotFound()
    raise web.HTTPFound(channel.logo_url)


async def channel_show_artwork(_api, request: web.Request, query) -> web.StreamResponse:
    """A show's picture by its name (the plugin asks for recordings, and for the guide if set to): from TMDB"""
    from fetchtv_pvr.web import send_artwork  # web imports this module to add its routes

    if query.get('prefer') == 'landscape':  # recordings: a show without a wide picture still gets its poster
        return await send_artwork(request, query.get('name', ''), 'landscape', fallback='poster')
    return await send_artwork(request, query.get('name', ''), 'poster')


def _artwork(request: web.Request) -> Artwork | None:
    """The TMDB artwork, if configured: its saved matches add genres, years and descriptions"""
    from fetchtv_pvr.web import ARTWORK  # web imports this module to add its routes

    return request.app.get(ARTWORK)


def channel_listings(api: NextPvr, request: web.Request, query) -> web.Response:
    channel = api.channel_by_number(query.get('channel_id'))
    guide = api.fetch.guide()
    if channel is None:
        return fail('Unknown channel')
    if guide is None:
        return fail('The guide has not loaded yet')
    start = _int(query.get('start'), 0) * 1000
    end = _int(query.get('end'), 0) * 1000 or 2**62
    scheduled = {str(r.program_id): r for r in api.recordings() if api.status(r) != 'ready'}
    artwork = _artwork(request)
    listings = [api.listing_json(channel, p, scheduled, artwork) for p in guide.programmes(channel.epg_id)
                if p.end > start and p.start < end]
    return ok(listings=listings)


def recording_list(api: NextPvr, request: web.Request, query) -> web.Response:
    wanted = query.get('filter', 'all').lower()
    recordings = api.recordings()
    if 'recording_id' in query:
        found = api.find_recording(query['recording_id'])
        recordings = [found] if found is not None else []
    elif wanted != 'all':  # 'ready' is finished ones only: the box gives no size until a recording ends
        recordings = [r for r in recordings if api.status(r) == wanted]
    recordings.sort(key=lambda r: r.program_start or r.record_start or 0)
    artwork = _artwork(request)
    return ok(recordings=[api.recording_json(r, artwork) for r in recordings])


def recording_last_updated(api: NextPvr, _request, _query) -> web.Response:
    return ok(last_update=api.fetch.changed_at)


async def recording_save(api: NextPvr, _request, query) -> web.Response:
    if query.get('recording_id', '0') not in ('', '0'):
        # Changing a scheduled recording (only its padding can change): the box keeps its own
        if api.find_recording(query['recording_id']) is None:
            return fail('Unknown recording')
        return ok()
    if 'event_id' not in query:
        return fail('Only programmes from the guide can be recorded')
    channel, programme = api.event(query['event_id'])
    if programme is None:
        return fail('Unknown programme')
    if programme.end <= now_ms():
        return fail('That programme has finished')
    try:
        recording_id = await api.fetch.schedule(channel, programme, _int(query.get('pre_padding'), 3),
                                                _int(query.get('post_padding'), 5))
    except FetchError as error:  # BookingFailed included
        return fail(str(error))
    return ok(id=api.ids.number('recording', recording_id))


async def recording_delete(api: NextPvr, _request, query) -> web.Response:
    recording = api.find_recording(query.get('recording_id'))
    if recording is None:
        return fail('Unknown recording')
    try:
        removed = await api.fetch.remove_for_user(recording.id)
    except FetchError as error:  # NotSent
        return fail(str(error))
    if not removed:
        return fail('The recording could not be removed')
    return ok()


def recurring_list(api: NextPvr, _request, _query) -> web.Response:
    return ok(recurrings=[api.recurring_json(s) for s in api.fetch.box.recordings.series])


async def recurring_save(api: NextPvr, _request, query) -> web.Response:
    if query.get('recurring_id', '0') not in ('', '0'):
        # Changing a series: Fetch's series tags have no settings these clients can change
        known = api.ids.key('recurring', query['recurring_id'])
        return ok() if known and api.fetch.has_series(known) else fail('Unknown series')
    if 'keyword' in query or query.get('recurring_type', '2') not in SERIES_TYPES:
        return fail('The box can only record a series on its own channel (all episodes)')
    channel, programme = api.event(query.get('event_id'))
    if programme is None:
        return fail('Unknown programme')
    try:
        confirmed = await api.fetch.add_series(channel, programme, _int(query.get('pre_padding'), 3),
                                               _int(query.get('post_padding'), 5), _int(query.get('keep'), 0))
    except FetchError as error:
        return fail(str(error))
    if not confirmed:
        return fail('The box did not confirm the series')
    return ok(id=api.ids.number('recurring', programme.series_link))


async def recurring_delete(api: NextPvr, _request, query) -> web.Response:
    series_link = api.ids.key('recurring', query.get('recurring_id'))
    if series_link is None or not api.fetch.has_series(series_link):
        return fail('Unknown series')
    try:
        confirmed = await api.fetch.cancel_series(series_link, api.series_program_id(series_link))
    except FetchError as error:  # NotSent
        return fail(str(error))
    if not confirmed:
        return fail('The box did not confirm cancelling the series')
    return ok()


METHODS = {
    'session.initiate': session_initiate,
    'session.login': session_login,
    'session.valid': session_valid,
    'setting.list': setting_list,
    'setting.get': setting_get,
    'channel.list': channel_list,
    'channel.icon': channel_icon,
    'channel.show.artwork': channel_show_artwork,
    'channel.listings': channel_listings,
    'recording.list': recording_list,
    'recording.lastupdated': recording_last_updated,
    'recording.save': recording_save,
    'recording.delete': recording_delete,
    'recording.recurring.list': recurring_list,
    'recording.recurring.save': recurring_save,
    'recording.recurring.delete': recurring_delete,
}
# Calls the plugin makes all the time that change nothing: logged only at DEBUG
QUIET_METHODS = frozenset({session_valid, setting_list, setting_get, channel_list, channel_icon, channel_show_artwork,
                           channel_listings, recording_list, recording_last_updated, recurring_list})


async def service(request: web.Request) -> web.Response:
    api = request.app[API]
    query = request.query
    name = query.get('method', '')
    method = METHODS.get(name)
    if method is None:
        logger.info('NextPVR method %r is not supported', name)
        return fail(f'Unknown method {name}', 1)
    if name not in OPEN_METHODS and not api.sessions.valid(query.get('sid')):
        logger.info('NextPVR %s from %s refused: not logged in', name, request.remote)
        return fail('Invalid session', 8)
    shown = {k: v for k, v in query.items() if k not in ('method', 'sid', 'md5')}
    logger.log(logging.DEBUG if method in QUIET_METHODS else logging.INFO, 'NextPVR %s %s from %s', name, shown,
               request.remote)
    try:
        answer = method(api, request, query)
        return await answer if inspect.isawaitable(answer) else answer
    finally:
        api.ids.save()


async def live(request: web.Request) -> web.StreamResponse:
    """A live channel (channeloid= its id, or channel= its number) or a recording (recording= its id)"""
    from fetchtv_pvr.web import send_live  # web imports this module to add its routes

    api = request.app[API]
    query = request.query
    if not api.sessions.valid(query.get('sid')):
        raise web.HTTPUnauthorized(text='Log in first (session.initiate, session.login)')
    if 'recording' in query:
        recording = api.find_recording(query['recording'])
        if recording is None or api.status(recording) == 'pending':
            raise web.HTTPNotFound(text='No such recording')
        channel = api.fetch.box.dvb_channels.get(str(recording.channel_id))
        return await serve_recording(request, api.live.http, recording.dlna_url + '.mpg',
                                     getattr(channel, 'service_id', None))
    if 'channeloid' in query:
        channel = api.channel_by_number(query['channeloid'])
    else:
        channel = next((c for c in api.lineup if c.number == query.get('channel')), None)
    if channel is None:
        raise web.HTTPNotFound(text='Unknown channel')
    return await send_live(request, channel)


def setup(app: web.Application, api: NextPvr) -> None:
    app[API] = api
    app.add_routes([
        web.get('/service', service),
        web.get('/live', live, allow_head=False),  # HEAD must not start a recording
    ])
