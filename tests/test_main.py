import asyncio
import logging
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import aiohttp

from fetchtv_pvr import __main__ as entry
from fetchtv_pvr.config import Settings
from fetchtv_pvr.fetch import FetchError, FetchService
from tests.fakes import FakeClient, epg, row


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


class ServeTests(unittest.IsolatedAsyncioTestCase):
    async def test_serves_until_stopped(self):
        with tempfile.TemporaryDirectory() as folder:
            port = free_port()
            settings = Settings.from_env({'ACTIVATION_CODE': 'c', 'PIN': 'p', 'HOST': '127.0.0.1',
                                          'PORT': str(port), 'DATA_DIR': folder, 'DISCOVERY': 'no'})
            client = FakeClient(guide=epg({'500001': [row(1, 'News', 0, 10)]}))
            stop = asyncio.Event()
            server = asyncio.create_task(entry.serve(settings, FetchService(settings, lambda: client), stop))
            async with aiohttp.ClientSession() as session:
                for _ in range(100):
                    try:
                        async with session.get(f'http://127.0.0.1:{port}/lineup.json') as response:
                            lineup = await response.json()
                            break
                    except aiohttp.ClientConnectionError:
                        await asyncio.sleep(0.02)
            self.assertEqual([c['GuideNumber'] for c in lineup], ['20'])
            stop.set()
            await asyncio.wait_for(server, 5)
            self.assertTrue(client.closed)
            self.assertFalse((Path(folder) / 'state.json').exists())  # nothing was recorded


class NextPvrStartTests(unittest.IsolatedAsyncioTestCase):
    async def test_serves_the_nextpvr_api_and_warns_about_the_default_pin(self):
        with tempfile.TemporaryDirectory() as folder:
            port = free_port()
            settings = Settings.from_env({'ACTIVATION_CODE': 'c', 'PIN': 'p', 'HOST': '127.0.0.1', 'NEXTPVR': 'on',
                                          'HDHOMERUN': 'off', 'PORT': str(port), 'DATA_DIR': folder})
            client = FakeClient(guide=epg({'500001': [row(1, 'News', 0, 10)]}))
            stop = asyncio.Event()
            with self.assertLogs('fetchtv_pvr', 'INFO') as logs, \
                    patch.object(entry, 'start_discovery', side_effect=AssertionError('no discovery')):
                server = asyncio.create_task(entry.serve(settings, FetchService(settings, lambda: client), stop))
                async with aiohttp.ClientSession() as session:
                    for _ in range(100):
                        try:
                            url = f'http://127.0.0.1:{port}/service?method=session.initiate&device=test'
                            async with session.get(url) as response:
                                answer = await response.json()
                                break
                        except aiohttp.ClientConnectionError:
                            await asyncio.sleep(0.02)
                stop.set()
                await asyncio.wait_for(server, 5)
        self.assertEqual(answer['stat'], 'ok')
        text = '\n'.join(logs.output)
        self.assertIn('default PIN 0000', text)
        self.assertIn('(NextPVR)', text)


class ShutdownWithViewerTests(unittest.IsolatedAsyncioTestCase):
    async def test_stops_promptly_while_a_viewer_is_connected(self):
        with tempfile.TemporaryDirectory() as folder:
            port = free_port()
            settings = Settings.from_env({'ACTIVATION_CODE': 'c', 'PIN': 'p', 'HOST': '127.0.0.1',
                                          'PORT': str(port), 'DATA_DIR': folder, 'DISCOVERY': 'no'})
            client = FakeClient(guide=epg({'500001': [row(1, 'News', 0, 10 ** 13)]}))
            client.box.add_recording = _unreachable(client.box.add_recording)
            stop = asyncio.Event()
            server = asyncio.create_task(entry.serve(settings, FetchService(settings, lambda: client), stop))
            async with aiohttp.ClientSession() as session:
                for _ in range(100):
                    try:
                        response = await session.get(f'http://127.0.0.1:{port}/auto/v20')
                        break
                    except aiohttp.ClientConnectionError:
                        await asyncio.sleep(0.02)
                self.assertEqual(response.status, 200)
                stop.set()
                await asyncio.wait_for(server, 5)  # previously waited for the viewer for up to a minute
                response.close()
            self.assertEqual(client.box.deleted, [1001])  # its recording was cancelled and deleted


def _unreachable(add_recording):
    """Recordings whose URL refuses connections, so the stream stays open with no data"""
    def add(*args, **kwargs):
        recording = add_recording(*args, **kwargs)
        recording.dlna_url = 'http://127.0.0.1:9/web/x'
        return recording
    return add


class MainTests(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(entry, '_log_to_file')  # each test below would add a file handler
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_configuration_error(self):
        with patch.dict('os.environ', {}, clear=True), patch('sys.stderr'):
            self.assertEqual(entry.main([]), 2)

    def test_runs_and_reports_fetch_errors(self):
        env = {'ACTIVATION_CODE': 'c', 'PIN': 'p', 'LOG_LEVEL': 'WARNING'}

        async def fail(_settings):
            raise FetchError('login failed')

        async def finish(_settings):
            return None

        with patch.dict('os.environ', env, clear=True), patch.object(entry, 'serve', fail), \
                self.assertLogs('fetchtv_pvr', 'ERROR'):
            self.assertEqual(entry.main([]), 1)
        with patch.dict('os.environ', env, clear=True), patch.object(entry, 'serve', finish):
            self.assertEqual(entry.main([]), 0)

    def test_pyfetchtv_logs_at_its_own_level(self):
        library = logging.getLogger('pyfetchtv')
        self.addCleanup(library.setLevel, library.level)

        async def finish(_settings):
            return None

        env = {'ACTIVATION_CODE': 'c', 'PIN': 'p'}
        for extra, level in (({}, logging.WARNING), ({'PYFETCHTV_LOG_LEVEL': 'info'}, logging.INFO)):
            with self.subTest(level=level), patch.dict('os.environ', {**env, **extra}, clear=True), \
                    patch.object(entry, 'serve', finish):
                entry.main([])
                self.assertEqual(library.level, level)


class LogFileTests(unittest.TestCase):
    def test_the_log_is_kept_in_the_data_folder(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = logging.getLogger()
        before = list(root.handlers)
        path = Path(folder.name) / 'logs' / 'fetchtv-pvr.log'
        entry._log_to_file(path)
        added = [h for h in root.handlers if h not in before]
        self.assertEqual(len(added), 1)
        try:
            logging.getLogger('fetchtv_pvr.test').warning('kept')
            added[0].flush()
            self.assertIn('WARNING fetchtv_pvr.test: kept', path.read_text())
        finally:
            root.removeHandler(added[0])
            added[0].close()

    def test_an_unwritable_log_folder_is_only_reported(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        blocker = Path(folder.name) / 'logs'
        blocker.write_text('a file where the folder would be')
        before = list(logging.getLogger().handlers)
        with self.assertLogs('fetchtv_pvr', 'WARNING'):
            entry._log_to_file(blocker / 'fetchtv-pvr.log')
        self.assertEqual(logging.getLogger().handlers, before)


if __name__ == '__main__':
    unittest.main()
