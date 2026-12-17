import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fetchtv_pvr import __main__ as entry
from fetchtv_pvr import scan
from fetchtv_pvr.config import ConfigError, Settings
from fetchtv_pvr.fetch import FetchService, now_ms
from fetchtv_pvr.guide import Guide
from fetchtv_pvr.live import LiveManager
from fetchtv_pvr.scan import NO_DATA, NO_GUIDE, NO_SIGNAL, REFUSED, SCRAMBLED, WORKING, Result
from tests.fakes import FakeClient, FakeFetch, channel, epg, row
from tests.test_live import FakeBoxServer
from tests.tsdata import MULTIPLEX_PAT, packet, pat_packet, pmt_packet

MINUTE = 60_000
HOME, NEARBY, SYDNEY = 'Adelaide SA', 'Riverland SA', 'Sydney NSW'


def result(channel_id, name, number, epg_id=0, status=WORKING, regions=(HOME,), hd=False, errors=0, video='H.264',
           multiplex=None):
    return Result(channel_id, str(number), name, epg_id, hd, list(regions), multiplex, status=status, errors=errors,
                  video=video)


def good_stream(packets=200) -> bytes:
    body = b''.join(packet(515, bytes(10), continuity=i) for i in range(packets))
    return pat_packet(MULTIPLEX_PAT) + pmt_packet(263, 709, [(0x1B, 515), (0x81, 516)]) + body


def settings_for(folder: str, **extra) -> Settings:
    return Settings.from_env({'ACTIVATION_CODE': 'c', 'PIN': 'p', 'DATA_DIR': folder, **extra})


class ChoosingTests(unittest.TestCase):
    def test_name_key(self):
        self.assertEqual({scan.name_key(n) for n in ('9GO!', '9Go! HD', '9go')}, {'9go'})
        self.assertEqual({scan.name_key(n) for n in ('10', '10 HD', '10HD')}, {'10'})
        self.assertEqual(scan.name_key('Nine'), scan.name_key('9HD'))
        self.assertEqual(scan.name_key('HD'), 'hd')
        self.assertNotEqual(scan.name_key('7mate'), scan.name_key('7'))

    def test_group_by_name_and_guide_id(self):
        results = [result('1', 'ABC TV', 2, 804), result('2', 'ABC TV HD', 20, 500001),
                   result('3', 'ABC TV', 21, 804), result('4', 'Odd name', 99, 500001),
                   result('5', 'Unknown 1', 36, 0), result('6', 'Unknown 2', 37, 0)]
        groups = sorted(sorted(r.channel_id for r in g) for g in scan.group(results))
        self.assertEqual(groups, [['1', '2', '3', '4'], ['5'], ['6']])  # guide id 0 does not join

    def test_infer_region(self):
        results = [result('1', 'A', 1, regions=[NEARBY, HOME]), result('2', 'B', 2, regions=[HOME, 'FetchTV']),
                   result('3', 'C', 3, regions=[NEARBY], status=REFUSED),
                   result('4', 'D', 4, regions=[NEARBY], status=REFUSED)]
        self.assertEqual(scan.infer_region(results), HOME)
        self.assertIsNone(scan.infer_region([result('1', 'A', 1, regions=['FetchTV'])]))

    def test_resolve_region(self):
        names = [HOME, SYDNEY, NEARBY, 'Remote and Central SA', 'Remote and Central NT', 'FetchTV']
        self.assertEqual(scan.resolve_region('sydney', names), SYDNEY)
        self.assertEqual(scan.resolve_region('Adelaide SA', names), HOME)
        self.assertEqual(scan.resolve_region('remote and central nt', names), 'Remote and Central NT')
        with self.assertRaisesRegex(ConfigError, 'ambiguous'):
            scan.resolve_region('Remote and Central', names)
        with self.assertRaisesRegex(ConfigError, 'Unknown region .*Sydney NSW') as caught:
            scan.resolve_region('Hobart', names)
        self.assertNotIn('FetchTV', str(caught.exception))

    def test_choose(self):
        results = [
            result('7001', '7', 7, 801, status=REFUSED, regions=[NEARBY, HOME]),
            result('7002', '7', 6, 802),
            result('7003', '7', 60, 803),
            result('99', '7', 3, 99, regions=['Newcastle NSW']),  # tagged only for elsewhere
            result('7004', 'ABC TV', 2, 804, video='MPEG-2 video'),
            result('50000001', 'ABC TV HD', 20, 500001, hd=True),
            result('7005', '9HD', 80, 805, errors=3),
            result('7006', '9HD', 90, 806),
            result('7007', '9Go! HD', 99, 807, regions=[], hd=True),  # untagged is not penalised
            result('7008', '9Go!', 93, 808),  # H.264 but SD: the box's HD flag decides
            result('7009', 'Nine', 9, 809, video='MPEG-2 video'),
        ]
        choices = scan.choose(results, HOME)
        self.assertEqual([(c.chosen.channel_id, c.chosen.number) for c in choices],
                         [('7002', '6'), ('50000001', '20'), ('7006', '90'), ('7007', '99')])
        self.assertEqual([r.channel_id for r in choices[0].alternatives], ['7003', '99'])
        self.assertEqual([r.channel_id for r in choices[2].alternatives], ['7009', '7005'])
        self.assertEqual(scan.channels_document(choices)['channels'][0], {'id': '7002', 'note': '7'})
        without_region = scan.choose(results, None)
        self.assertEqual(without_region[0].chosen.channel_id, '99')  # the lowest number when no region applies

    def test_report(self):
        results = [result('1', 'ABC TV HD', 20, 1), result('2', 'ABC TV', 2, 1, errors=2),
                   result('3', '7', 7, 3, status=REFUSED), result('4', 'Odd', 'x', 4, status='strange'),
                   result('5', 'Channel X', 350, 5, status=NO_SIGNAL, multiplex='9002:200'),
                   result('6', '10 Drama', 352, 6, multiplex='9002:200'),
                   result('7', 'Far away', 400, 7, status=NO_SIGNAL, multiplex='1:2')]
        text = scan.report(results, scan.choose(results, HOME), HOME, False)
        self.assertIn('Region: Adelaide SA (from the channels region tags)', text)
        self.assertIn('3 working', text)
        self.assertIn('2 ABC TV (no. 2)', text)
        self.assertIn('the box refused to record it', text)
        self.assertIn('strange', text)
        self.assertIn('(no signal); its multiplex is received', text)
        self.assertEqual(text.count('off air, or listed wrongly'), 1)
        tied = [result('1', 'A', 1, regions=[HOME, NEARBY])]
        self.assertIn('uncertain: tied with Riverland SA', scan.report(tied, [], HOME, False))
        self.assertIn('no region tags', scan.report([result('1', 'A', 1, regions=[])], [], None, False))


class FileTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name)

    def test_write_channels_keeps_a_backup(self):
        target = self.path / 'channels.json'
        self.assertIsNone(scan.write_channels(target, {'channels': [{'id': '1'}]}))
        backup = scan.write_channels(target, {'channels': [{'id': '2'}]})
        self.assertEqual(json.loads(backup.read_text())['channels'], [{'id': '1'}])
        self.assertEqual(json.loads(target.read_text())['channels'], [{'id': '2'}])

    def test_results_round_trip(self):
        target = self.path / 'scan-results.json'
        results = [result('1', 'A', 1, 5, regions=[HOME])]
        scan.save_results(target, results, True, [HOME, SYDNEY])
        self.assertEqual(scan.load_results(target), (results, [HOME, SYDNEY]))
        target.write_text('{"results": [{"bad": 1}]}')
        with self.assertRaises(ConfigError):
            scan.load_results(target)
        with self.assertRaises(ConfigError):
            scan.load_results(self.path / 'missing.json')

    def test_finish(self):
        settings = settings_for(self.folder.name)
        results = [result('50000001', 'ABC TV HD', 20, 1), result('2', '7', 7, 2, status=REFUSED)]
        lines = []
        self.assertEqual(scan.finish(settings, scan.parse_args(['--dry-run']), results, [HOME], lines.append), 0)
        self.assertFalse(settings.channels_file.exists())
        self.assertIn('--dry-run', lines[-1])
        self.assertEqual(scan.finish(settings, scan.parse_args(['--only', '2']), results, [HOME], lines.append), 0)
        self.assertFalse(settings.channels_file.exists())
        self.assertEqual(scan.finish(settings, scan.parse_args(['--region', 'adelaide']), results, [HOME],
                                     lines.append), 0)
        self.assertEqual(json.loads(settings.channels_file.read_text())['channels'][0]['id'], '50000001')
        self.assertIn('Region: Adelaide SA (as given)', (self.path / 'scan-report.txt').read_text())
        self.assertEqual(scan.finish(settings, scan.parse_args([]), results[1:], [HOME], lines.append), 1)

    def test_parse_args(self):
        self.assertEqual(scan.parse_args([]).seconds, 20)
        with self.assertRaises(SystemExit), patch('sys.stderr'):
            scan.parse_args(['--seconds', '2'])

    def test_candidates(self):
        box_channels = {'1': channel(channel_id='1', number=20), '2': channel(channel_id='2', number=2),
                        '3': channel(channel_id='3', number=5, visible=False)}
        self.assertEqual([str(c.id) for c in scan.candidates(box_channels, None)], ['2', '1'])
        self.assertEqual([str(c.id) for c in scan.candidates(box_channels, {'3'})], ['3'])

    def test_main_from_results(self):
        settings = settings_for(self.folder.name)
        scan.save_results(self.path / 'scan-results.json', [result('50000001', 'ABC TV HD', 20, 1)], True, [HOME])
        env = {'ACTIVATION_CODE': 'c', 'PIN': 'p', 'DATA_DIR': self.folder.name, 'LOG_LEVEL': 'WARNING'}
        with patch.dict('os.environ', env), patch('builtins.print'):
            self.assertEqual(entry.main(['scan', '--from-results']), 0)
            self.assertEqual(entry.main(['scan', '--from-results', '--region', 'Mars']), 1)
        self.assertTrue(settings.channels_file.exists())
        with patch.dict('os.environ', {'ACTIVATION_CODE': ''}), patch('builtins.print'):
            self.assertEqual(scan.main(['--dry-run']), 2)


class ScannerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.server = FakeBoxServer()
        await self.server.server.start_server()
        self.folder = tempfile.TemporaryDirectory()
        guide = Guide(epg({'500001': [row(1, 'News', now_ms() - MINUTE, now_ms() + 30 * MINUTE)]}))
        self.fetch = FakeFetch(guide, self.server.url)
        self.fetch.box = SimpleNamespace(recordings=SimpleNamespace(active=[], future={}),
                                         refresh_future_recordings=lambda _timeout=None: True)
        self.state = Path(self.folder.name) / 'scan-state.json'
        self.manager = LiveManager(self.fetch, 1, 0, self.state)
        await self.manager.open()
        self.lines = []
        self.scanner = scan.Scanner(self.fetch, self.manager, 0.3, self.lines.append)
        for name, value in (('PLAYABLE_TIMEOUT', 0.5), ('IDLE_POLL_SECONDS', 0.01), ('MIN_BYTES_PER_SECOND', 1000)):
            patcher = patch.object(scan, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def asyncTearDown(self):
        await self.manager.close()
        await self.server.server.close()
        self.folder.cleanup()

    async def run_test(self, box_channel=None):
        box_channel = box_channel or channel()
        return await self.scanner.test(box_channel, scan.result_for(box_channel, {10: HOME}))

    async def test_working(self):
        self.server.files[1] = good_stream()
        tested = await self.run_test(channel(regions=[10, 7]))
        self.assertEqual((tested.status, tested.video, tested.audio, tested.errors, tested.detail),
                         (WORKING, 'H.264', ['AC-3'], 0, 'clean'))
        self.assertEqual(tested.regions, [HOME, '7'])
        self.assertGreater(tested.megabits, 0)
        self.assertEqual(self.fetch.released, [1])
        self.assertEqual(json.loads(self.state.read_text())['recordings'], [])

    async def test_working_with_errors_and_a_growing_file(self):
        self.server.files[1] = good_stream() + packet(515, continuity=9)
        class CutSecondRequest(dict):
            """The playable check's request comes first; the first read then ends early"""
            calls = 0

            def pop(self, key, default=None):
                self.calls += 1
                return super().pop(key, default) if self.calls == 2 else default
        self.server.cut_at = CutSecondRequest({1: 50 * 188})  # the rest is read with Range
        self.scanner.seconds = 1.5  # time for the pause before the Range request
        tested = await self.run_test()
        self.assertEqual((tested.status, tested.errors), (WORKING, 1))
        self.assertIn('1 continuity errors', tested.detail)
        self.assertTrue(any(r for _, r in self.server.requests if r.startswith('bytes=')))

    async def test_refused(self):
        self.fetch.fail_next = 1
        self.assertEqual((await self.run_test()).status, REFUSED)
        self.assertEqual(self.fetch.released, [])

    async def test_never_playable(self):
        self.server.not_found[1] = 1000
        self.assertEqual((await self.run_test()).status, NO_SIGNAL)
        self.assertEqual(self.fetch.released, [1])

    async def test_too_little_data(self):
        self.server.files[1] = pat_packet(MULTIPLEX_PAT)
        self.assertEqual((await self.run_test()).status, NO_DATA)

    async def test_scrambled(self):
        data = bytearray(good_stream())
        for offset in range(2 * 188, len(data), 188):
            data[offset + 3] |= 0xC0
        self.server.files[1] = bytes(data)
        self.assertEqual((await self.run_test()).status, SCRAMBLED)

    async def test_no_guide(self):
        self.assertEqual((await self.run_test(channel(epg_id=5))).status, NO_GUIDE)
        self.fetch._guide = None
        self.assertEqual((await self.run_test()).status, NO_GUIDE)

    async def test_programme_ending_soon_uses_the_next(self):
        self.fetch._guide = Guide(epg({'500001': [row(1, 'Ending', now_ms() - MINUTE, now_ms() + 1000),
                                                  row(2, 'Next', now_ms() + 1000, now_ms() + 30 * MINUTE)]}))
        self.server.files[1] = good_stream()
        with patch.object(scan, 'MIN_REMAINING_MS', 5000), patch('asyncio.sleep') as sleep:
            sleep.return_value = None
            programme = await self.scanner._programme(500001)
        self.assertEqual(programme.title, 'Next')
        self.fetch._guide = Guide(epg({'500001': [row(1, 'Last', now_ms() - MINUTE, now_ms() + 1000)]}))
        with patch.object(scan, 'MIN_REMAINING_MS', 5000):
            self.assertIsNone(await self.scanner._programme(500001))

    async def test_waits_until_idle(self):
        recordings = self.fetch.box.recordings
        recordings.active = [55]
        calls = 0

        def refresh(_timeout=None):
            nonlocal calls
            calls += 1
            if calls == 3:
                recordings.active = []
                recordings.future = {56: SimpleNamespace(id=56, name='Movie', record_start=now_ms() + MINUTE)}
            if calls == 5:
                recordings.future = {56: SimpleNamespace(id=56, name='Movie', record_start=now_ms() + 60 * MINUTE)}
            return True
        self.fetch.box.refresh_future_recordings = refresh
        await self.scanner.wait_until_idle()
        self.assertEqual(self.lines, ['  waiting: 1 recording(s) in progress',
                                      '  waiting: a scheduled recording starts soon (Movie)'])

    async def test_own_recordings_do_not_count_as_busy(self):
        self.server.files[1] = good_stream()
        await self.run_test()
        self.fetch.box.recordings.active = [1]
        self.assertIsNone(self.scanner.busy_reason())


class RunTests(unittest.IsolatedAsyncioTestCase):
    async def test_scan_with_the_real_service(self):
        server = FakeBoxServer()
        await server.server.start_server()
        self.addAsyncCleanup(server.server.close)
        server.files[1001] = good_stream()
        client = FakeClient(guide=epg({'500001': [row(1, 'News', now_ms() - MINUTE, now_ms() + 30 * MINUTE)]}))
        client.box.dvb_channels = {'50000001': channel(regions=[10]),
                                   '1': channel(channel_id='1', number=7, name='7', epg_id=7)}
        original = client.box.reply_success

        def reply(params):
            replies = original(params)
            client.box.recordings.items[client.box.next_id].dlna_url = server.url(client.box.next_id)[:-4]
            client.box.recordings.active.clear()  # the fake box never ends recordings by itself
            return replies
        client.box.reply = reply
        with tempfile.TemporaryDirectory() as folder, patch.object(scan, 'MIN_BYTES_PER_SECOND', 1000):
            settings = settings_for(folder)
            fetch = FetchService(settings, lambda: client)
            lines = []
            results, regions = await scan.run_tests(settings, 0.3, None, Path(folder) / 'r.json', fetch, lines.append)
            saved = json.loads((Path(folder) / 'r.json').read_text())
        self.assertEqual([(r.channel_id, r.status) for r in results], [('1', NO_GUIDE), ('50000001', WORKING)])
        self.assertEqual(results[1].regions, [HOME])
        self.assertEqual(regions, [HOME, SYDNEY])
        self.assertTrue(saved['complete'])
        self.assertEqual(client.box.deleted, [1001])
        self.assertTrue(client.closed)
        self.assertIn('Testing 2 channel ids', lines[0])


if __name__ == '__main__':
    unittest.main()
