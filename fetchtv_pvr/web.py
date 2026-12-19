"""HTTP front end: the HDHomeRun API, live streams, the XMLTV guide and a status page."""
from __future__ import annotations

import asyncio
import html
import ipaddress
import logging
import re
import time
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

from aiohttp import web

from fetchtv_pvr import __version__, logview, nextpvr as nextpvr_api
from fetchtv_pvr.artwork import (MOVIE_GENRE, SKIP_GENRES, Artwork, ArtworkError, Hint, guide_hints, normalise,
                                 programme_hint, tmdb_link)
from fetchtv_pvr.config import Settings
from fetchtv_pvr.discovery import device_id, direct_url
from fetchtv_pvr.fetch import BookingFailed, FetchError, FetchService, now_ms
from fetchtv_pvr.guide import Extras, to_xmltv
from fetchtv_pvr.lineup import LineupChannel
from fetchtv_pvr.live import LiveError, LiveManager, TunersBusy

logger = logging.getLogger(__name__)

TS_CONTENT_TYPE = 'video/mp2t'
HTML_CONTENT_TYPE = 'text/html'
PLAYLIST_CONTENT_TYPE = 'audio/x-mpegurl'
GUIDE_CACHE_SECONDS = 300
GUIDE_HISTORY_MS = 6 * 3600 * 1000  # keep programmes that ended in the last six hours
# HDHomeRun error codes sent in X-HDHomeRun-Error
ERROR_NO_TUNER = '805 All Tuners In Use'
ERROR_NO_SIGNAL = '807 No Video Data'

FETCH = web.AppKey('fetch', FetchService)
LIVE = web.AppKey('live', LiveManager)
SETTINGS = web.AppKey('settings', Settings)
LINEUP = web.AppKey('lineup', list)
GUIDE_CACHE = web.AppKey('guide_cache', dict)
ARTWORK = web.AppKey('artwork', Artwork)
HINTS_CACHE = web.AppKey('hints_cache', dict)
ARTWORK_PAGE_ROWS = 200
ARTWORK_PATH = '/artwork'
ARTWORK_SEARCH_ROWS = 20
ARTWORK_SCRIPT = Path(__file__).parent / 'static' / 'artwork.js'
TMDB_NOTICE = 'This product uses the TMDB API but is not endorsed or certified by TMDB.'


FORWARDED_HOST = re.compile(r'(?:[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*|\[[0-9A-Fa-f:.]+\])(?::\d{1,5})?')


def _from_trusted_proxy(request: web.Request) -> bool:
    networks = request.app[SETTINGS].trusted_proxies
    if not networks or not request.remote:
        return False
    try:
        remote = ipaddress.ip_address(request.remote)
    except ValueError:
        return False
    return any(remote in network for network in networks)


def _forwarded(request: web.Request, name: str) -> str:
    """The first value of a forwarded header (proxies append theirs)"""
    return request.headers.get(name, '').split(',')[0].strip()


def base_url(request: web.Request) -> str:
    """The URL clients use: BASE_URL, or what the request came to (as a trusted proxy says it was)"""
    configured = request.app[SETTINGS].base_url
    if configured:
        return configured
    scheme, host = request.scheme, request.host
    if _from_trusted_proxy(request):
        proto = _forwarded(request, 'X-Forwarded-Proto').lower()
        forwarded_host = _forwarded(request, 'X-Forwarded-Host')
        scheme = proto if proto in ('http', 'https') else scheme
        host = forwarded_host if FORWARDED_HOST.fullmatch(forwarded_host) else host
    return f'{scheme}://{host}'


def tuner_url(request: web.Request) -> str:
    """The address media servers should use: not a reverse proxy's, but this server's own on the network"""
    settings = request.app[SETTINGS]
    if settings.base_url or not _from_trusted_proxy(request) or request.transport is None:
        return base_url(request)
    local = request.transport.get_extra_info('sockname')
    if not local:
        return base_url(request)
    return direct_url(local[0], settings.port)


def find_channel(request: web.Request, number: str) -> LineupChannel | None:
    return next((c for c in request.app[LINEUP] if c.number == number), None)


# ---- HDHomeRun API ----
async def discover(request: web.Request) -> web.Response:
    settings = request.app[SETTINGS]
    url = base_url(request)
    return web.json_response({
        'FriendlyName': settings.friendly_name,
        'Manufacturer': 'Silicondust',
        'ModelNumber': 'HDTC-2US',
        'FirmwareName': 'hdhomeruntc_atsc',
        'FirmwareVersion': '20200101',
        'DeviceID': device_id(request.app[FETCH].box.terminal_id),
        'DeviceAuth': 'fetchtv-pvr',
        'TunerCount': settings.tuner_count,
        'BaseURL': url,
        'LineupURL': f'{url}/lineup.json',
    })


async def lineup_status(_: web.Request) -> web.Response:
    return web.json_response({'ScanInProgress': 0, 'ScanPossible': 0, 'Source': 'Antenna',
                              'SourceList': ['Antenna']})


async def lineup(request: web.Request) -> web.Response:
    url = base_url(request)
    return web.json_response([{'GuideNumber': c.number, 'GuideName': c.name, 'URL': f'{url}/auto/v{c.number}',
                               'HD': 1 if c.hd else 0} for c in request.app[LINEUP]])


async def lineup_post(_: web.Request) -> web.Response:
    return web.Response(status=200)


async def device_xml(request: web.Request) -> web.Response:
    settings = request.app[SETTINGS]
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<root xmlns="urn:schemas-upnp-org:device-1-0">
 <specVersion><major>1</major><minor>0</minor></specVersion>
 <URLBase>{escape(base_url(request))}</URLBase>
 <device>
  <deviceType>urn:schemas-upnp-org:device:MediaServer:1</deviceType>
  <friendlyName>{escape(settings.friendly_name)}</friendlyName>
  <manufacturer>Silicondust</manufacturer>
  <modelName>HDTC-2US</modelName>
  <modelNumber>HDTC-2US</modelNumber>
  <serialNumber/>
  <UDN>uuid:{escape(device_id(request.app[FETCH].box.terminal_id))}</UDN>
 </device>
</root>
"""
    return web.Response(text=xml, content_type='application/xml')


# ---- streams ----
def _unavailable(reason: str, error_code: str) -> web.Response:
    return web.Response(status=503, text=reason, headers={'X-HDHomeRun-Error': error_code})


async def stream(request: web.Request) -> web.StreamResponse:
    channel = find_channel(request, request.match_info['number'])
    if channel is None:
        raise web.HTTPNotFound(text='Unknown channel')
    return await send_live(request, channel)


async def send_live(request: web.Request, channel: LineupChannel) -> web.StreamResponse:
    """Stream a channel live to this request, starting it if nobody is watching it yet"""
    try:
        live, viewer = await request.app[LIVE].watch(channel)
    except (TunersBusy, BookingFailed) as error:
        logger.warning('Cannot start %s: %s', channel.name, error)
        return _unavailable(str(error), ERROR_NO_TUNER)
    except (LiveError, FetchError) as error:
        logger.warning('Cannot start %s: %s', channel.name, error)
        return _unavailable(str(error), ERROR_NO_SIGNAL)
    logger.info('Viewer of %s connected (%d watching)', channel.name, live.viewer_count)
    response = web.StreamResponse(headers={'Content-Type': TS_CONTENT_TYPE, 'Cache-Control': 'no-cache'})
    try:
        await response.prepare(request)
        async for chunk in viewer.chunks():
            await response.write(chunk)
    except ConnectionResetError:
        logger.debug('Viewer of %s went away', channel.name)
    finally:
        live.remove_viewer(viewer)
        logger.info('Viewer of %s disconnected (%d watching)', channel.name, live.viewer_count)
    return response


# ---- playlists: a channel, or all of them, for a media player such as VLC ----
def _m3u_text(value: str) -> str:
    """value fit for one line of a playlist, and for a quoted attribute in it"""
    return ' '.join(value.split()).replace('"', "'")


def playlist_text(url: str, channels: list[LineupChannel]) -> str:
    """An extended M3U playlist of channels' live streams"""
    lines = ['#EXTM3U']
    for channel in channels:
        name = _m3u_text(channel.name)
        logo = f' tvg-logo="{_m3u_text(channel.logo_url)}"' if channel.logo_url else ''
        lines.append(f'#EXTINF:-1 tvg-chno="{_m3u_text(channel.number)}" tvg-name="{name}"{logo},'
                     f'{_m3u_text(channel.number)} {name}')
        lines.append(f'{url}/auto/v{channel.number}')
    return '\n'.join(lines) + '\n'


def _playlist_response(text: str, name: str) -> web.Response:
    filename = re.sub(r'[^A-Za-z0-9 ._-]', '', name).strip() or 'channels'
    return web.Response(text=text, content_type=PLAYLIST_CONTENT_TYPE, charset='utf-8',
                        headers={'Content-Disposition': f'attachment; filename="{filename}.m3u"'})


async def channel_playlist(request: web.Request) -> web.Response:
    channel = find_channel(request, request.match_info['number'])
    if channel is None:
        raise web.HTTPNotFound(text='Unknown channel')
    return _playlist_response(playlist_text(base_url(request), [channel]), f'{channel.number} {channel.name}')


async def all_playlist(request: web.Request) -> web.Response:
    return _playlist_response(playlist_text(base_url(request), request.app[LINEUP]), 'channels')


# ---- guide ----
async def guide_xml(request: web.Request) -> web.Response:
    guide = request.app[FETCH].guide()
    if guide is None:
        return web.Response(status=503, text='The guide has not loaded yet')
    url = base_url(request)  # programme pictures are addresses on this server
    cache = request.app[GUIDE_CACHE].setdefault(url, {})
    if cache.get('source') is not guide.source or time.monotonic() - cache.get('made', 0) > GUIDE_CACHE_SECONDS:
        zone = ZoneInfo(request.app[SETTINGS].timezone)
        artwork = request.app.get(ARTWORK)
        icon = _programme_icon(url) if artwork is not None else None
        extras = _programme_extras(url, artwork) if artwork is not None else None
        body = await asyncio.to_thread(to_xmltv, request.app[LINEUP], guide, zone, now_ms() - GUIDE_HISTORY_MS, icon,
                                       extras)
        cache.update(source=guide.source, made=time.monotonic(), body=body)
    return web.Response(body=cache['body'], content_type='application/xml', charset='utf-8')


def _programme_icon(url: str):
    """The picture address of a guide programme, or None for the kinds that get no picture"""
    def icon(programme) -> str | None:
        if not programme.title or (programme.genre or '').casefold() in SKIP_GENRES:
            return None
        return f'{url}/artwork/poster?{urlencode({"title": programme.title})}'
    return icon


def _programme_extras(url: str, artwork: Artwork):
    """What the saved TMDB match and details add to a guide programme (nothing is looked up here)"""
    def extras(programme) -> Extras | None:
        hint = programme_hint(programme.genre, programme.series_no, programme.episode_no, programme.start,
                              programme.end)
        facts = artwork.facts(programme.title, hint) if programme.title else None
        if facts is None:
            return None
        backdrop = f'{url}/artwork/landscape?{urlencode({"title": programme.title})}' if facts.backdrop else None
        return Extras(genres=((MOVIE_GENRE,) if facts.movie else ()) + facts.genres, year=facts.year,
                      overview=facts.overview, backdrop=backdrop)
    return extras


def _titles(app: web.Application, guide) -> dict[str, Hint]:
    """Each title in the guide and the recordings (as first written) with what they say about it"""
    hints = _hints(app)
    titles: dict[str, tuple[str, Hint]] = {}
    recordings = list(app[FETCH].box.recordings.items.values())
    for title in [p.title for p in guide.all()] + [r.name for r in recordings]:
        key = normalise(title or '')
        if key in hints:
            titles.setdefault(key, (title, hints[key]))
    return dict(titles.values())


async def prepare_artwork(app: web.Application, every_seconds: float = 60) -> None:
    """Keep the TMDB matches and details of the guide's and the recordings' titles ready for the guide and the
    NextPVR listings (which only use what is kept), and rebuild the guide once more is known"""
    artwork, fetch = app[ARTWORK], app[FETCH]
    done = None
    while True:
        guide = fetch.guide()
        stamp = (id(guide.source) if guide is not None else None, fetch.changed_at)
        if guide is not None and stamp != done:
            try:
                await artwork.prepare(_titles(app, guide))
            except OSError as error:  # the artwork folder could not be written: try again later
                logger.warning('Could not keep TMDB details: %s', error)
            else:
                done = stamp
            app[GUIDE_CACHE].clear()
        await asyncio.sleep(every_seconds)


async def _preparing_artwork(app: web.Application):
    task = asyncio.create_task(prepare_artwork(app))
    yield
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


# ---- artwork ----
def _hints(app: web.Application) -> dict[str, Hint]:
    """What the guide and the recordings say about each title, worked out again when either changes"""
    fetch = app[FETCH]
    guide = fetch.guide()
    cache = app[HINTS_CACHE]
    stamp = (id(guide.source) if guide is not None else None, fetch.changed_at)
    if cache.get('stamp') != stamp:
        cache.update(stamp=stamp, hints=guide_hints(guide, list(fetch.box.recordings.items.values())))
    return cache['hints']


async def send_artwork(request: web.Request, title: str, kind: str, fallback: str | None = None) -> web.StreamResponse:
    """The picture of a show or movie: 'poster' (portrait) or 'landscape', or the fallback kind if it has none"""
    artwork = request.app.get(ARTWORK)
    if artwork is None or not title:
        raise web.HTTPNotFound()
    hint = _hints(request.app).get(normalise(title))
    file = await artwork.image(title, kind, hint)
    if file is None and fallback:
        file = await artwork.image(title, fallback, hint)
    if file is None:
        raise web.HTTPNotFound()
    return web.FileResponse(file, headers={'Cache-Control': 'max-age=86400'})


async def artwork_image(request: web.Request) -> web.StreamResponse:
    return await send_artwork(request, request.query.get('title', ''), request.match_info['kind'])


async def artwork_details(request: web.Request) -> web.Response:
    """What TMDB says about a title's show or movie, as JSON (Artwork.details), or 404"""
    title = request.query.get('title', '')
    details = await request.app[ARTWORK].details(title, _hints(request.app).get(normalise(title))) if title else None
    if details is None:
        raise web.HTTPNotFound()
    return web.json_response(details, headers={'Cache-Control': 'max-age=3600'})


async def artwork_page(request: web.Request) -> web.Response:
    return _artwork_page(request, request.query.get('q', ''))


async def artwork_change(request: web.Request) -> web.StreamResponse:
    """A choice from the artwork page's dialog: a TMDB show or movie, no picture, or back to the automatic match"""
    origin = request.headers.get('Origin')
    if origin and urlsplit(origin).netloc != urlsplit(base_url(request)).netloc:
        raise web.HTTPForbidden(text='Changes come from this server\'s own page')
    form = await request.post()
    title, action = str(form.get('title', '')).strip(), form.get('action')
    shown = str(form.get('q', ''))  # the page's filter, kept after the change
    artwork = request.app[ARTWORK]
    if not normalise(title):
        raise web.HTTPBadRequest(text='No title')
    if action == 'set':
        try:
            await artwork.set_match(title, str(form.get('reference', '')))
        except ArtworkError as error:
            return _artwork_page(request, shown, str(error), status=400)
    elif action == 'none':
        artwork.set_none(title)
    elif action == 'automatic':
        artwork.forget(title)
    else:
        raise web.HTTPBadRequest(text='Unknown action')
    raise web.HTTPSeeOther(ARTWORK_PATH + ('?' + urlencode({'q': shown}) if shown else ''))


async def artwork_search(request: web.Request) -> web.Response:
    """TMDB's shows and movies for the dialog on the artwork page"""
    hint = _hints(request.app).get(normalise(request.query.get('title', '')))
    try:
        results = await request.app[ARTWORK].search(request.query.get('q', ''), hint)
    except ArtworkError as error:
        return web.json_response({'error': str(error)}, status=502)
    return web.json_response({'results': results[:ARTWORK_SEARCH_ROWS]})


async def artwork_script(_request: web.Request) -> web.Response:
    script = await asyncio.to_thread(ARTWORK_SCRIPT.read_bytes)
    return web.Response(body=script, content_type='text/javascript', charset='utf-8',
                        headers={'Cache-Control': 'no-cache'})


ARTWORK_STYLE = """<style>body{font-family:system-ui,sans-serif;margin:2rem;max-width:72rem}
table{border-collapse:collapse}
td,th{padding:.3rem .8rem;border-bottom:1px solid #ddd;text-align:left;vertical-align:top}
img{width:60px}input[type=text]{width:18rem}.error{color:#b00020}
dialog{width:min(48rem,90vw);height:85vh;padding:1rem 1.5rem}dialog[open]{display:flex;flex-direction:column}
dialog h2{margin-top:0}#results{list-style:none;padding:0;margin:.5rem 0;overflow:auto;flex:1}
#results li{display:flex;gap:1rem;align-items:flex-start;padding:.5rem 0;border-bottom:1px solid #ddd}
#results li img{width:70px;flex:none}#results li div{flex:1}#results p{margin:.2rem 0;color:#444}
#status:empty{display:none}.chosen{background:#eef6ee}.footer{display:flex;gap:.5rem;justify-content:flex-end}</style>"""


def _artwork_page(request: web.Request, query: str, error: str = '', status: int = 200) -> web.Response:
    artwork = request.app[ARTWORK]
    entries = artwork.entries()
    wanted = normalise(query)
    shown = [e for e in entries if wanted in e['key']][:ARTWORK_PAGE_ROWS]
    rows = ''.join(_artwork_row(e) for e in shown) or '<tr><td colspan="4">Nothing yet</td></tr>'
    message = f'<p class="error">{html.escape(error)}</p>' if error else ''
    filter_value = html.escape(query)
    page = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Artwork</title>
{ARTWORK_STYLE}
<script src="{ARTWORK_PATH}/artwork.js" defer></script>
</head><body>
<p><a href="/">Back</a></p>
<h1>Artwork</h1>
<p>Pictures come from TMDB, matched by title the first time a client asks for one. If a picture is wrong, choose
<b>Search TMDB</b> and pick the right show or movie. Your choices are kept for good. Jellyfin keeps its own copy
of a picture: after a change, refresh that item's images in Jellyfin.</p>
{message}
<form method="get" action="{ARTWORK_PATH}"><input type="text" name="q" value="{filter_value}"
 placeholder="Filter titles"> <button>Filter</button> ({len(shown)} of {len(entries)} titles)</form>
<table><tr><th></th><th>Title</th><th>Picture from</th><th></th></tr>{rows}</table>
<dialog id="pick" aria-labelledby="pick-heading">
<h2 id="pick-heading">Search TMDB</h2>
<form id="search"><input type="text" name="q" aria-label="Search TMDB"> <button>Search</button></form>
<p id="status" role="status"></p>
<ul id="results"></ul>
<form method="post" action="{ARTWORK_PATH}" class="footer"><input type="hidden" name="title">
<input type="hidden" name="q" value="{filter_value}">
<button name="action" value="automatic" id="automatic">Back to the automatic match</button>
<button name="action" value="none">No picture</button>
<button type="button" id="close">Close</button></form>
</dialog>
<p><small>{TMDB_NOTICE}</small></p>
</body></html>"""
    response = web.Response(text=page, content_type=HTML_CONTENT_TYPE, status=status)
    response.headers['Content-Security-Policy'] = (
        f"default-src 'none'; style-src 'unsafe-inline'; img-src 'self' {artwork.images_origin}; "
        "script-src 'self'; connect-src 'self'; form-action 'self'")
    return response


def _artwork_row(entry: dict) -> str:
    title = entry.get('title', '')
    link = tmdb_link(entry)
    if link:
        year = f" ({html.escape(entry['year'])})" if entry.get('year') else ''
        match = f'<a href="{html.escape(link)}">{html.escape(entry.get("name", ""))}{year}</a>'
        picture = (f'<img loading="lazy" alt="" src="{ARTWORK_PATH}/poster?'
                   f'{html.escape(urlencode({"title": title, "v": entry["tmdb"]}))}">')
    else:
        match, picture = 'No picture', ''
    chosen = entry.get('source') == 'user'
    if chosen:
        match += ' <small>(your choice)</small>'
    button = (f'<button type="button" class="pick" data-title="{html.escape(title)}" '
              f'data-tmdb="{html.escape(entry.get("tmdb") or "")}" data-chosen="{"yes" if chosen else ""}">'
              'Search TMDB</button>')
    return f'<tr><td>{picture}</td><td>{html.escape(title)}</td><td>{match}</td><td>{button}</td></tr>'


# ---- status ----
def _status(request: web.Request) -> dict:
    fetch = request.app[FETCH]
    box = fetch.box
    guide = fetch.guide()
    return {
        'version': __version__,
        'connected': fetch.connected,
        'box': {'label': box.label, 'standby': box.is_in_standby, 'free_space_gb': box.storage.free_space,
                'active_recordings': len(box.recordings.active)},
        'guide_programmes': len(guide) if guide else 0,
        'channels': len(request.app[LINEUP]),
        'tuners': request.app[SETTINGS].tuner_count,
        'live': [{'number': live.channel.number, 'name': live.channel.name, 'viewers': live.viewer_count,
                  'programme': live.programme.title if live.programme else None,
                  'megabytes_sent': round(live.bytes_sent / 1e6, 1)} for live in request.app[LIVE].channels],
        'tuners_stuck': request.app[LIVE].stuck,
        'awaiting_delete': sorted(request.app[LIVE].unreleased_ids),
    }


def _live_warnings(status: dict) -> str:
    """What the status page says when live TV's recordings are not being cleared or the box looks stuck"""
    warnings = []
    if status['tuners_stuck']:
        warnings.append('<p><b>The box took a recent booking but never recorded it: its tuners may be stuck.</b> No '
                        'new channel is started for two minutes. If this goes on, restart the box (it takes about '
                        '10 minutes to come back).</p>')
    if status['awaiting_delete']:
        warnings.append(f"<p><b>Live TV recordings the box has not confirmed deleting:</b> "
                        f"{', '.join(str(i) for i in status['awaiting_delete'])}. They are deleted again every "
                        f"30 seconds.</p>")
    return ''.join(warnings)


async def status_json(request: web.Request) -> web.Response:
    return web.json_response(_status(request))


async def health(request: web.Request) -> web.Response:
    ok = request.app[FETCH].connected
    return web.json_response({'ok': ok}, status=200 if ok else 503)


async def index(request: web.Request) -> web.Response:
    status = _status(request)
    url = tuner_url(request)
    live_rows = ''.join(
        f"<tr><td>{html.escape(item['number'])}</td><td>{html.escape(item['name'])}</td>"
        f"<td>{html.escape(item['programme'] or '')}</td><td>{item['viewers']}</td>"
        f"<td>{item['megabytes_sent']}</td></tr>" for item in status['live']) or '<tr><td colspan="5">None</td></tr>'
    playable = request.app[SETTINGS].hdhomerun  # the streams and playlists come with the HDHomeRun front end
    channel_rows = ''.join(
        f'<tr><td>{html.escape(c.number)}</td><td>{html.escape(c.name)}</td><td>{html.escape(c.channel_id)}</td>'
        f'<td>{_play_links(c) if playable else ""}</td></tr>' for c in request.app[LINEUP])
    playlist = ('<p><a href="/playlist.m3u">All channels as a playlist</a>: opens in a media player such as VLC, '
                'which then lists the channels. Browsers cannot play these streams themselves.</p>'
                if playable else '')
    box = status['box']
    has_artwork = ARTWORK in request.app
    artwork = (f'<h2>Artwork</h2><p>Show and movie pictures from TMDB: <a href="/artwork">see and correct the '
               f'matches</a> ({len(request.app[ARTWORK].entries())} titles).</p>' if has_artwork else '')
    notice = f' {TMDB_NOTICE}' if has_artwork else ''
    page = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>{html.escape(request.app[SETTINGS].friendly_name)}</title>
<style>body{{font-family:system-ui,sans-serif;margin:2rem;max-width:60rem}}
table{{border-collapse:collapse}}td,th{{padding:.2rem .8rem;border-bottom:1px solid #ddd;text-align:left}}
code{{background:#f3f3f3;padding:0 .3rem}}.version{{font-size:.5em;font-weight:normal;color:#666}}</style>
</head><body>
<h1>{html.escape(request.app[SETTINGS].friendly_name)} <small class="version">FetchTV-PVR v{__version__}</small></h1>
<p>Box <b>{html.escape(str(box['label']))}</b>: {'connected' if status['connected'] else 'not connected'},
{box['active_recordings']} recording now, {html.escape(str(box['free_space_gb']))} GB free.
Guide: {status['guide_programmes']} programmes.</p>
{_setup_text(request.app[SETTINGS], url)}
<h2>Watching ({len(status['live'])} of {status['tuners']} tuners)</h2>
{_live_warnings(status)}
<table><tr><th>No.</th><th>Channel</th><th>Programme</th><th>Viewers</th><th>MB sent</th></tr>{live_rows}</table>
<h2>Channels ({status['channels']})</h2>
{playlist}
<table><tr><th>No.</th><th>Name</th><th>Fetch id</th><th></th></tr>{channel_rows}</table>
{artwork}
<h2>Log</h2><p><a href="/logs">See the log</a>: errors, warnings and each kind of event.</p>
<p><small>Not affiliated with Fetch TV.{notice}</small></p>
</body></html>"""
    return web.Response(text=page, content_type=HTML_CONTENT_TYPE)


LOG_LIMITS = (100, 500, 2000)
LOG_LEVEL_CHOICES = (('DEBUG', 'Everything'), ('INFO', 'Info, warnings and errors'), ('WARNING', 'Warnings and errors'),
                     ('ERROR', 'Errors only'))
LOG_STYLE = """<style>body{font-family:system-ui,sans-serif;margin:2rem}
table{border-collapse:collapse;width:100%}td,th{padding:.2rem .6rem;border-bottom:1px solid #ddd;text-align:left;
vertical-align:top}td.m{white-space:pre-wrap;font-family:ui-monospace,monospace;font-size:.85rem;word-break:break-word}
td.t{white-space:nowrap}tr.WARNING{background:#fff6dd}tr.ERROR,tr.CRITICAL{background:#fde4e4}
form{display:flex;gap:.6rem;flex-wrap:wrap;align-items:end;margin:1rem 0}label{display:flex;flex-direction:column;
font-size:.85rem}.counts a{margin-right:1rem}</style>"""


def _options(choices, current: str) -> str:
    return ''.join(f'<option value="{html.escape(str(value))}"{" selected" if str(value) == current else ""}>'
                   f'{html.escape(str(label))}</option>' for value, label in choices)


def _log_counts(found: list[logview.Entry]) -> str:
    errors = sum(entry.at_least('ERROR') for entry in found)
    warnings = sum(entry.level == 'WARNING' for entry in found)
    kinds = {kind: sum(entry.kind == kind for entry in found) for kind in logview.KINDS}
    links = [f'<a href="/logs?level=ERROR">{errors} errors</a>',
             f'<a href="/logs?level=WARNING">{warnings} warnings</a>']
    links += [f'<a href="/logs?kind={kind}">{html.escape(logview.KINDS[kind])}: {count}</a>'
              for kind, count in kinds.items() if count]
    return f'<p class="counts">{"".join(links)}</p>'


def _log_rows(shown: list[logview.Entry]) -> str:
    return ''.join(
        f'<tr class="{entry.level}"><td class="t">{html.escape(entry.time)}</td><td>{entry.level}</td>'
        f'<td>{html.escape(logview.KINDS[entry.kind])}</td>'
        f'<td class="m" title="{html.escape(entry.logger)}">{html.escape(entry.message)}</td></tr>'
        for entry in shown)


async def logs_page(request: web.Request) -> web.Response:
    """The end of the log file, newest first, chosen by level, kind of event and text"""
    query = request.query
    level = query.get('level', 'INFO')
    level = level if level in logview.LEVELS else 'INFO'
    kind = query.get('kind', '')
    kind = kind if kind in logview.KINDS else ''
    text = query.get('q', '')[:200]
    limit = int(query['limit']) if query.get('limit', '').isdigit() and int(query['limit']) in LOG_LIMITS else 500
    path = request.app[SETTINGS].log_file
    found = await asyncio.to_thread(logview.entries, path)
    shown = logview.chosen(found, level, kind, text, limit)
    name = html.escape(request.app[SETTINGS].friendly_name)
    rows = _log_rows(shown) or '<tr><td colspan="4">Nothing matches.</td></tr>'
    page = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Log: {name}</title>{LOG_STYLE}</head><body>
<h1>Log</h1>
<p><a href="/">Back to {name}</a>. The newest {len(found)} entries of {html.escape(str(path.name))}
(debug entries only appear with <code>LOG_LEVEL=DEBUG</code>).</p>
{_log_counts(found)}
<form method="get" action="/logs">
<label>Level<select name="level">{_options(LOG_LEVEL_CHOICES, level)}</select></label>
<label>Kind<select name="kind">{_options((('', 'Every kind'), *logview.KINDS.items()), kind)}</select></label>
<label>Containing<input name="q" value="{html.escape(text)}" size="24"></label>
<label>Show<select name="limit">{_options(((n, f'{n} newest') for n in LOG_LIMITS), str(limit))}</select></label>
<button type="submit">Show</button> <a href="/logs">Clear</a>
</form>
<table><tr><th>Time</th><th>Level</th><th>Kind</th><th>Message</th></tr>{rows}</table>
</body></html>"""
    response = web.Response(text=page, content_type=HTML_CONTENT_TYPE)
    response.headers['Content-Security-Policy'] = "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'"
    return response


def _play_links(channel: LineupChannel) -> str:
    number = html.escape(channel.number)
    return (f'<a href="/play/{number}.m3u" title="Open in a media player">play</a> '
            f'<a href="/auto/v{number}" title="The stream itself: copy it into a media player">stream</a>')


def _setup_text(settings: Settings, url: str) -> str:
    """How to add this server to a media server, for the front ends that are on"""
    url = html.escape(url)
    parts = []
    if settings.hdhomerun:
        parts.append(f'<p>Tuner mode: add an HDHomeRun tuner <code>{url}</code> and the XMLTV guide '
                     f'<code>{url}/guide.xml</code>.</p>')
    if settings.nextpvr:
        parts.append(f'<p>NextPVR mode: point a NextPVR client (Jellyfin\'s NextPVR plugin) at <code>{url}</code> '
                     'with your NEXTPVR_PIN.</p>')
    return '\n'.join(parts)


@web.middleware
async def security_headers(request: web.Request, handler):
    response = await handler(request)
    response.headers.setdefault('X-Content-Type-Options', 'nosniff')
    if response.content_type == HTML_CONTENT_TYPE:
        response.headers.setdefault('Content-Security-Policy', "default-src 'none'; style-src 'unsafe-inline'")
        response.headers.setdefault('X-Frame-Options', 'DENY')
    return response


def create_app(settings: Settings, fetch: FetchService, live: LiveManager, channels: list[LineupChannel],
               nextpvr: nextpvr_api.NextPvr | None = None, artwork: Artwork | None = None,
               prepare: bool = False) -> web.Application:
    """The web server, with the HDHomeRun front end if settings.hdhomerun, and NextPVR's if nextpvr is given.
    With artwork and prepare, the guide's titles are looked up on TMDB in the background while it runs."""
    app = web.Application(middlewares=[security_headers])
    app[SETTINGS] = settings
    app[FETCH] = fetch
    app[LIVE] = live
    app[LINEUP] = channels
    app[GUIDE_CACHE] = {}
    app[HINTS_CACHE] = {}
    app.add_routes([
        web.get('/', index),
        web.get('/status.json', status_json),
        web.get('/health', health),
        web.get('/logs', logs_page),
    ])
    if artwork is not None:
        app[ARTWORK] = artwork
        app.add_routes([
            web.get(ARTWORK_PATH, artwork_page),
            web.post(ARTWORK_PATH, artwork_change),
            web.get(ARTWORK_PATH + '/search.json', artwork_search),
            web.get(ARTWORK_PATH + '/artwork.js', artwork_script),
            web.get('/artwork/{kind:poster|landscape}', artwork_image),
            web.get('/artwork/details', artwork_details),
        ])
        if prepare:
            app.cleanup_ctx.append(_preparing_artwork)
    if settings.hdhomerun:
        _add_hdhomerun(app)
    if nextpvr is not None:
        nextpvr_api.setup(app, nextpvr)
    return app


def _add_hdhomerun(app: web.Application) -> None:
    number = r'{number:\d{1,4}(?:\.\d{1,3})?}'
    app.add_routes([
        web.get('/discover.json', discover),
        web.get('/lineup_status.json', lineup_status),
        web.get('/lineup.json', lineup),
        web.post('/lineup.post', lineup_post),
        web.get('/device.xml', device_xml),
        web.get(f'/auto/v{number}', stream, allow_head=False),  # HEAD must not start a recording
        web.get(f'/play/{number}.m3u', channel_playlist),
        web.get('/playlist.m3u', all_playlist),
        web.get(f'/tuner{{tuner:\\d}}/v{number}', stream, allow_head=False),
        web.get('/guide.xml', guide_xml),
        web.get('/xmltv.xml', guide_xml),
    ])
