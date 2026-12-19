import json
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from zoneinfo import ZoneInfo

from fetchtv_pvr import lineup
from fetchtv_pvr.config import ConfigError, Settings
from fetchtv_pvr.guide import Guide, to_xmltv
from tests.fakes import channel, epg, lineup_channel, row

CREDENTIALS = {'ACTIVATION_CODE': 'CODE', 'PIN': '1234'}


class SettingsTests(unittest.TestCase):
    def test_defaults(self):
        settings = Settings.from_env(CREDENTIALS)
        self.assertEqual((settings.port, settings.tuner_count, settings.idle_seconds, settings.base_url),
                         (5004, 2, 20, None))
        self.assertEqual(settings.channels_file, Path('data/channels.json'))
        self.assertEqual(settings.state_file, Path('data/state.json'))

    def test_secrets_are_not_shown(self):
        text = repr(Settings.from_env(CREDENTIALS))
        self.assertNotIn('CODE', text)
        self.assertNotIn('1234', text)

    def test_values(self):
        settings = Settings.from_env(dict(CREDENTIALS, PORT='6000', TUNER_COUNT='3', IDLE_SECONDS='0',
                                          BASE_URL='http://h:6000/', DATA_DIR='/d', LOG_LEVEL='debug',
                                          TERMINAL_ID='t', TZ='UTC', FRIENDLY_NAME='X'))
        self.assertEqual((settings.port, settings.tuner_count, settings.idle_seconds), (6000, 3, 0))
        self.assertEqual((settings.base_url, settings.data_dir, settings.log_level), ('http://h:6000', Path('/d'),
                                                                                       'DEBUG'))
        self.assertEqual((settings.terminal_id, settings.timezone, settings.friendly_name), ('t', 'UTC', 'X'))

    def test_log_levels(self):
        defaults = Settings.from_env(CREDENTIALS)
        self.assertEqual((defaults.log_level, defaults.pyfetchtv_log_level), ('INFO', 'WARNING'))
        settings = Settings.from_env(dict(CREDENTIALS, PYFETCHTV_LOG_LEVEL=' info '))
        self.assertEqual(settings.pyfetchtv_log_level, 'INFO')
        self.assertEqual(settings.log_file, Path('data') / 'logs' / 'fetchtv-pvr.log')

    def test_discovery_and_trusted_proxies(self):
        defaults = Settings.from_env(CREDENTIALS)
        self.assertEqual((defaults.discovery, defaults.trusted_proxies), (True, ()))
        settings = Settings.from_env(dict(CREDENTIALS, DISCOVERY='Off', TRUSTED_PROXIES='172.16.0.0/12, 10.0.0.5,'))
        self.assertFalse(settings.discovery)
        self.assertEqual([str(n) for n in settings.trusted_proxies], ['172.16.0.0/12', '10.0.0.5/32'])
        self.assertTrue(Settings.from_env(dict(CREDENTIALS, DISCOVERY='yes')).discovery)

    def test_front_ends(self):
        defaults = Settings.from_env(CREDENTIALS)
        self.assertEqual((defaults.hdhomerun, defaults.nextpvr, defaults.nextpvr_pin), (True, False, '0000'))
        settings = Settings.from_env(dict(CREDENTIALS, HDHOMERUN='no', NEXTPVR='yes', NEXTPVR_PIN=' 24680 '))
        self.assertEqual((settings.hdhomerun, settings.nextpvr, settings.nextpvr_pin), (False, True, '24680'))
        self.assertNotIn('24680', repr(settings))

    def test_errors(self):
        for env in ({}, {'ACTIVATION_CODE': 'x'}, dict(CREDENTIALS, PORT='abc'), dict(CREDENTIALS, PORT='0'),
                    dict(CREDENTIALS, BASE_URL='ftp://x'), dict(CREDENTIALS, DISCOVERY='maybe'),
                    dict(CREDENTIALS, TRUSTED_PROXIES='caddy'), dict(CREDENTIALS, HDHOMERUN='no'),
                    dict(CREDENTIALS, NEXTPVR_PIN='12'), dict(CREDENTIALS, NEXTPVR_PIN='abcd'),
                    dict(CREDENTIALS, LOG_LEVEL='loud'), dict(CREDENTIALS, PYFETCHTV_LOG_LEVEL='all')):
            with self.subTest(env=env), self.assertRaises(ConfigError):
                Settings.from_env(env)


class LineupTests(unittest.TestCase):
    def test_auto_select_prefers_primary_then_hd(self):
        channels = [
            channel(channel_id='1', number=20, name='ABC TV', primary=False),
            channel(channel_id='2', number=20, name='ABC TV HD', primary=True),
            channel(channel_id='3', number=7, name='7', primary=False),
            channel(channel_id='4', number=7, name='7 HD', primary=False),
            channel(channel_id='5', number=8, name='Radio', isVideo=False, isAudio=True),
            channel(channel_id='6', number=9, name='Hidden', visible=False),
            channel(channel_id='7', number=10, name='Not recordable', isRecordable=False),
            channel(channel_id='8', number=None, name='No number'),
        ]
        chosen = lineup.auto_select(channels)
        self.assertEqual([(c.number, c.channel_id) for c in chosen], [('7', '4'), ('20', '2')])
        self.assertEqual((chosen[1].service_id, chosen[1].multiplex), (709, '9001:100'))
        self.assertIn('size=360x203', chosen[1].logo_url)

    def test_config_chooses_ids_numbers_and_names(self):
        channels = {'1': channel(channel_id='1', number=6, name='7'),
                    '2': channel(channel_id='2', number=20),
                    '3': channel(channel_id='3', number=None)}
        entries = [{'id': '1', 'number': '7', 'name': '7 Regional'}, {'id': 2}, {'id': '99'}, {'id': '3'},
                   {'id': '2', 'number': 7}]
        with self.assertLogs('fetchtv_pvr.lineup', 'WARNING') as logs:
            chosen = lineup.from_config(channels, entries)
        self.assertEqual([(c.number, c.name, c.channel_id) for c in chosen],
                         [('7', '7 Regional', '1'), ('20', 'ABC TV HD', '2')])
        self.assertEqual(len(logs.records), 3)  # unknown id, no number, number used twice

    def test_load_and_build(self):
        channels = {'2': channel(channel_id='2', number=20)}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'channels.json'
            self.assertIsNone(lineup.load_channel_config(path))
            self.assertEqual([c.channel_id for c in lineup.build_lineup(channels, path)], ['2'])
            path.write_text(json.dumps({'channels': [{'id': '2', 'number': '2'}]}))
            self.assertEqual([c.number for c in lineup.build_lineup(channels, path)], ['2'])
            for bad in ('not json', '[]', '{"channels": [1]}', '{"channels": [{"id": "1", "name": []}]}'):
                path.write_text(bad)
                with self.subTest(bad=bad), self.assertRaises(lineup.LineupError):
                    lineup.load_channel_config(path)


HOUR = 3_600_000


def sample_guide() -> Guide:
    return Guide(epg({'500001': [
        row(2, 'Later & <More>', 2 * HOUR, 3 * HOUR, episode_title='Part 2', series_no='3', episode_no='12',
            rating=65, genre='Kids & Family', program_crid='crid://p/2'),
        row(1, 'News', HOUR, 2 * HOUR, rating=0, series_no='', episode_no='4'),
        row(3, 'Film', 3 * HOUR, 5 * HOUR, rating=None, series_no='x', episode_no=0),
    ]}))


class GuideTests(unittest.TestCase):
    def test_lookup(self):
        guide = sample_guide()
        self.assertEqual(len(guide), 3)
        self.assertEqual(guide.at(500001, HOUR + 5).title, 'News')
        self.assertEqual(guide.at('500001', 2 * HOUR).title, 'Later & <More>')
        self.assertIsNone(guide.at(500001, HOUR - 1))
        self.assertIsNone(guide.at(500001, 5 * HOUR))
        self.assertIsNone(guide.at(999, HOUR))
        self.assertEqual(guide.after(500001, guide.at(500001, HOUR)).title, 'Later & <More>')
        self.assertIsNone(guide.after(500001, guide.at(500001, 4 * HOUR)))
        self.assertEqual(guide.programmes(999), [])

    def test_xmltv(self):
        document = to_xmltv([lineup_channel()], sample_guide(), ZoneInfo('Australia/Sydney'), since_ms=HOUR + 1)
        self.assertTrue(document.startswith(b'<?xml version="1.0" encoding="UTF-8"?>'))
        tv = ET.fromstring(document)  # noqa: S314
        channel_element = tv.find('channel')
        self.assertEqual(channel_element.get('id'), '20')
        self.assertEqual([d.text for d in channel_element.findall('display-name')], ['ABC TV HD', '20'])
        self.assertEqual(channel_element.find('icon').get('src'), 'http://logo')
        programmes = tv.findall('programme')
        self.assertEqual([p.findtext('title') for p in programmes], ['News', 'Later & <More>', 'Film'])
        news, later, film = programmes
        self.assertEqual((news.get('start'), news.get('stop'), news.get('channel')),
                         ('19700101110000 +1000', '19700101120000 +1000', '20'))
        self.assertEqual([(e.get('system'), e.text) for e in news.findall('episode-num')],
                         [('xmltv_ns', '.3.'), ('onscreen', 'E04')])
        self.assertIsNone(news.find('rating'))
        self.assertEqual(news.findtext('desc'), 'A synopsis')
        self.assertEqual([(e.get('system'), e.text) for e in later.findall('episode-num')],
                         [('xmltv_ns', '2.11.'), ('onscreen', 'S03E12'), ('crid', 'crid://p/2')])
        self.assertEqual((later.findtext('sub-title'), later.findtext('category')), ('Part 2', 'Kids & Family'))
        self.assertEqual(later.find('rating').findtext('value'), 'MA15+')
        self.assertEqual((film.findall('episode-num'), film.find('rating'), film.find('sub-title')), ([], None, None))

    def test_xmltv_skips_programmes_that_have_ended(self):
        tv = ET.fromstring(to_xmltv([lineup_channel()], sample_guide(), ZoneInfo('UTC'), since_ms=3 * HOUR))  # noqa: S314
        self.assertEqual([p.findtext('title') for p in tv.findall('programme')], ['Film'])


if __name__ == '__main__':
    unittest.main()
