"""HTTP front end: the HDHomeRun API, live streams, the XMLTV guide and a status page."""
from __future__ import annotations

import asyncio
import html
import ipaddress
import logging
import re
import time
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

from aiohttp import web

from fetchtv_pvr import __version__, nextpvr as nextpvr_api
from fetchtv_pvr.config import Settings
from fetchtv_pvr.discovery import device_id, direct_url
from fetchtv_pvr.fetch import BookingFailed, FetchError, FetchService, now_ms
from fetchtv_pvr.guide import to_xmltv
from fetchtv_pvr.lineup import LineupChannel
from fetchtv_pvr.live import LiveError, LiveManager, TunersBusy

logger = logging.getLogger(__name__)

TS_CONTENT_TYPE = 'video/mp2t'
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
    cache = request.app[GUIDE_CACHE]
    if cache.get('source') is not guide.source or time.monotonic() - cache.get('made', 0) > GUIDE_CACHE_SECONDS:
        zone = ZoneInfo(request.app[SETTINGS].timezone)
        body = await asyncio.to_thread(to_xmltv, request.app[LINEUP], guide, zone, now_ms() - GUIDE_HISTORY_MS)
        cache.update(source=guide.source, made=time.monotonic(), body=body)
    return web.Response(body=cache['body'], content_type='application/xml', charset='utf-8')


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
    }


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
    page = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>{html.escape(request.app[SETTINGS].friendly_name)}</title>
<style>body{{font-family:system-ui,sans-serif;margin:2rem;max-width:60rem}}
table{{border-collapse:collapse}}td,th{{padding:.2rem .8rem;border-bottom:1px solid #ddd;text-align:left}}
code{{background:#f3f3f3;padding:0 .3rem}}</style>
</head><body>
<h1>{html.escape(request.app[SETTINGS].friendly_name)}</h1>
<p>Box <b>{html.escape(str(box['label']))}</b>: {'connected' if status['connected'] else 'not connected'},
{box['active_recordings']} recording now, {html.escape(str(box['free_space_gb']))} GB free.
Guide: {status['guide_programmes']} programmes.</p>
{_setup_text(request.app[SETTINGS], url)}
<h2>Watching ({len(status['live'])} of {status['tuners']} tuners)</h2>
<table><tr><th>No.</th><th>Channel</th><th>Programme</th><th>Viewers</th><th>MB sent</th></tr>{live_rows}</table>
<h2>Channels ({status['channels']})</h2>
{playlist}
<table><tr><th>No.</th><th>Name</th><th>Fetch id</th><th></th></tr>{channel_rows}</table>
<p><small>FetchTV-PVR {__version__}. Not affiliated with Fetch TV.</small></p>
</body></html>"""
    return web.Response(text=page, content_type='text/html')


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
    if response.content_type == 'text/html':
        response.headers.setdefault('Content-Security-Policy', "default-src 'none'; style-src 'unsafe-inline'")
        response.headers.setdefault('X-Frame-Options', 'DENY')
    return response


def create_app(settings: Settings, fetch: FetchService, live: LiveManager, channels: list[LineupChannel],
               nextpvr: nextpvr_api.NextPvr | None = None) -> web.Application:
    """The web server, with the HDHomeRun front end if settings.hdhomerun, and NextPVR's if nextpvr is given"""
    app = web.Application(middlewares=[security_headers])
    app[SETTINGS] = settings
    app[FETCH] = fetch
    app[LIVE] = live
    app[LINEUP] = channels
    app[GUIDE_CACHE] = {}
    app.add_routes([
        web.get('/', index),
        web.get('/status.json', status_json),
        web.get('/health', health),
    ])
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
