"""Run the server: python -m fetchtv_pvr. Scan the box's channels: python -m fetchtv_pvr scan --help"""
from __future__ import annotations

import asyncio
import logging
import signal
import sys

from aiohttp import web

from fetchtv_pvr import __version__
from fetchtv_pvr.artwork import Artwork
from fetchtv_pvr.config import ConfigError, Settings
from fetchtv_pvr.discovery import DeviceInfo, device_id, direct_url, local_address_for, start_discovery
from fetchtv_pvr.fetch import FetchError, FetchService
from fetchtv_pvr.lineup import LineupError, build_lineup
from fetchtv_pvr.live import LiveManager
from fetchtv_pvr.nextpvr import NextPvr
from fetchtv_pvr.web import create_app

logger = logging.getLogger('fetchtv_pvr')


def discovery_info(settings: Settings, fetch: FetchService):
    """What discovery replies say to a client: the base URL is this host's address on the client's network"""
    def info(client_host: str) -> DeviceInfo:
        url = settings.base_url or direct_url(local_address_for(client_host), settings.port)
        return DeviceInfo(device_id(fetch.box.terminal_id), settings.tuner_count, url)
    return info


async def serve(settings: Settings, fetch: FetchService | None = None, stop: asyncio.Event | None = None) -> None:
    """Run until SIGINT/SIGTERM (or until stop is set)"""
    fetch = fetch or FetchService(settings)
    await fetch.start()
    live = LiveManager(fetch, settings.tuner_count, settings.idle_seconds, settings.state_file)
    runner = None
    discovery = None
    artwork = Artwork(settings.tmdb_api_key, settings.artwork_folder) if settings.tmdb_api_key else None
    try:
        if artwork is not None:
            artwork.open()
        channels = build_lineup(fetch.box.dvb_channels, settings.channels_file)
        await live.open()
        nextpvr = NextPvr(settings, fetch, live, channels) if settings.nextpvr else None
        if nextpvr is not None and settings.nextpvr_pin == '0000':
            logger.warning('The NextPVR backend uses the default PIN 0000: set NEXTPVR_PIN, because its '
                           'clients can delete any recording on the box')
        runner = web.AppRunner(create_app(settings, fetch, live, channels, nextpvr, artwork,
                                          prepare=True), access_log=None)
        await runner.setup()
        await web.TCPSite(runner, settings.host, settings.port).start()
        if settings.hdhomerun and settings.discovery:
            discovery = await start_discovery(settings.host, discovery_info(settings, fetch))
        modes = ' and '.join(name for name, on in (('HDHomeRun', settings.hdhomerun), ('NextPVR', settings.nextpvr))
                             if on)
        logger.info('FetchTV-PVR %s listening on port %d with %d channels (%s%s)', __version__, settings.port,
                    len(channels), modes, ', TMDB artwork' if artwork is not None else '')
        if stop is None:
            stop = asyncio.Event()
            loop = asyncio.get_running_loop()
            for signal_number in (signal.SIGINT, signal.SIGTERM):
                loop.add_signal_handler(signal_number, stop.set)
        await stop.wait()
        logger.info('Shutting down')
    finally:
        if discovery is not None:
            discovery.close()
        await live.close()  # first: it ends the viewers' streams, which the web server would wait for
        if runner is not None:
            await runner.cleanup()
        await fetch.close()
        if artwork is not None:
            await artwork.close()


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ['scan']:
        from fetchtv_pvr.scan import main as scan_main
        return scan_main(argv[1:])
    try:
        settings = Settings.from_env()
    except ConfigError as error:
        print(f'Configuration error: {error}', file=sys.stderr)
        return 2
    logging.basicConfig(level=settings.log_level, format='%(asctime)s %(levelname)s %(name)s: %(message)s')
    logging.getLogger('pyfetchtv').setLevel(max(logging.WARNING, logging.getLogger().level))
    try:
        asyncio.run(serve(settings))
    except (FetchError, LineupError) as error:
        logger.error('%s', error)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
