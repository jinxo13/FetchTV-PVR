import json
import tempfile
import unittest
from pathlib import Path

from fetchtv_pvr import ids
from fetchtv_pvr.ids import IdMap

DAY = 86400


class Clock:
    def __init__(self, now=100 * DAY):
        self.now = now

    def __call__(self):
        return self.now


class IdMapTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name) / 'ids.json'
        self.clock = Clock()

    def test_numbers_are_small_stable_and_per_kind(self):
        mapping = IdMap(self.path, self.clock)
        self.assertEqual(mapping.number('recording', '123456789012345'), 1)
        self.assertEqual(mapping.number('recording', 123456789054321), 2)
        self.assertEqual(mapping.number('recording', '123456789012345'), 1)
        self.assertEqual(mapping.number('event', '123456789012345'), 1)
        self.assertEqual(mapping.key('recording', 2), '123456789054321')
        self.assertEqual(mapping.key('recording', '1'), '123456789012345')

    def test_unknown_numbers(self):
        mapping = IdMap(None, self.clock)
        for number in (7, 'x', None, ''):
            self.assertIsNone(mapping.key('channel', number))

    def test_the_numbers_survive_a_restart(self):
        mapping = IdMap(self.path, self.clock)
        mapping.number('channel', 'a')
        mapping.number('channel', 'b')
        mapping.save()
        again = IdMap(self.path, self.clock)
        self.assertEqual(again.number('channel', 'b'), 2)
        self.assertEqual(again.number('channel', 'c'), 3)

    def test_save_writes_only_changes(self):
        mapping = IdMap(self.path, self.clock)
        mapping.save()
        self.assertFalse(self.path.exists())
        mapping.number('channel', 'a')
        mapping.save()
        written = self.path.stat().st_mtime_ns
        mapping.number('channel', 'a')  # used again the same day: nothing to write
        mapping.save()
        self.assertEqual(self.path.stat().st_mtime_ns, written)

    def test_ids_not_used_for_a_month_are_forgotten_and_numbers_not_reused(self):
        mapping = IdMap(self.path, self.clock)
        mapping.number('event', 'old')
        self.clock.now += 20 * DAY
        mapping.number('event', 'recent')
        self.clock.now += 15 * DAY
        mapping.number('event', 'new')
        mapping.save()
        self.assertIsNone(mapping.key('event', 1))
        self.assertEqual(mapping.key('event', 2), 'recent')
        self.assertEqual(mapping.number('event', 'old'), 4)
        self.assertEqual(json.loads(self.path.read_text())['next']['event'], 4)

    def test_an_unreadable_file_starts_afresh_and_is_replaced(self):
        self.path.write_text('{not json')
        with self.assertLogs('fetchtv_pvr.ids', 'WARNING'):
            mapping = IdMap(self.path, self.clock)
        self.assertEqual(mapping.number('channel', 'a'), 1)
        mapping.save()
        self.assertEqual(json.loads(self.path.read_text())['ids']['channel']['a'][0], 1)

    def test_running_out_of_numbers(self):
        mapping = IdMap(None, self.clock)
        mapping._next['event'] = ids.MAX_ID + 1
        with self.assertRaises(OverflowError):
            mapping.number('event', 'one too many')


if __name__ == '__main__':
    unittest.main()
