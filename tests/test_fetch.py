import asyncio
import unittest
from unittest.mock import patch

from pyfetchtv.api.const.message_types import MessageTypeIn

from fetchtv_pvr import fetch
from fetchtv_pvr.config import Settings
from fetchtv_pvr.fetch import Booking, BookingFailed, FetchError, FetchService
from fetchtv_pvr.guide import Guide
from tests.fakes import TERMINAL_ID, FakeClient, epg, lineup_channel, message, row

SETTINGS = Settings.from_env({'ACTIVATION_CODE': 'c', 'PIN': 'p'})


def programme(program_id=5, title='News'):
    return Guide(epg({'1': [row(program_id, title, 0, 10)]})).programmes(1)[0]


class FetchServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.client = FakeClient(guide=epg({'500001': [row(5, 'News', 0, 10)]}))
        self.service = FetchService(SETTINGS, client_factory=lambda: self.client)
        await self.service.start()
        self.box = self.client.box

    async def test_start(self):
        self.assertIs(self.service.box, self.box)
        self.assertTrue(self.service.connected)
        guide = self.service.guide()
        self.assertEqual(guide.at(500001, 1).title, 'News')
        self.assertIs(self.service.guide(), guide)  # re-indexed only when the guide changes
        await self.service.close()
        self.assertTrue(self.client.closed)

    async def test_book_records_the_programme(self):
        booking = await self.service.book(lineup_channel(), programme())
        self.assertEqual(booking, Booking(1001, '5', 'http://box/web/1001.mpg', owned=True))
        params = self.box.booked[0]
        self.assertEqual((params.channel_id, params.program_id, params.epg_program_id), ('50000001', 5, 'e5'))

    async def test_book_failure(self):
        self.box.reply = self.box.reply_failure
        with self.assertRaises(BookingFailed):
            await self.service.book(lineup_channel(), programme())

    async def test_book_reuses_the_users_own_recording(self):
        self.box.add_recording(77, 5, future=True)
        booking = await self.service.book(lineup_channel(), programme())
        self.assertEqual((booking.recording_id, booking.owned), (77, False))
        self.assertEqual(self.box.booked, [])

    async def test_unconfirmed_booking_is_found_in_the_schedule(self):
        def silent(params):
            self.box.add_recording(88, params.program_id)
            return []
        self.box.reply = silent
        with patch.object(fetch, 'BOOK_TIMEOUT', 0.05):
            booking = await self.service.book(lineup_channel(), programme())
        self.assertEqual((booking.recording_id, booking.owned), (88, True))

    async def test_unconfirmed_booking_not_in_the_schedule_fails(self):
        self.box.reply = None
        with patch.object(fetch, 'BOOK_TIMEOUT', 0.05), self.assertRaises(BookingFailed):
            await self.service.book(lineup_channel(), programme())

    async def test_release_cancels_and_deletes_only_owned_recordings(self):
        owned = await self.service.book(lineup_channel(), programme())
        users = Booking(77, '9', 'u', owned=False)
        await self.service.release([owned, users])
        self.assertEqual((self.box.cancelled, self.box.deleted), ([owned.program_id], [owned.recording_id]))

    async def test_release_of_a_stopped_recording_only_deletes_it(self):
        booking = Booking(5, '5', 'u', owned=True)
        self.service.stopped_event(5).set()
        await self.service.release([booking])
        self.assertEqual((self.box.cancelled, self.box.deleted), ([], [5]))

    async def test_stop_events_are_tracked(self):
        event = self.service.stopped_event(42)
        self.client.publish(message(MessageTypeIn.RECORD_PROGRAM_STOP, id=42))
        await asyncio.wait_for(event.wait(), 1)
        self.client.publish(message(MessageTypeIn.RECORD_PROGRAM_STOP))  # no id: ignored
        await asyncio.sleep(0.01)

    async def test_is_recording(self):
        self.box.recordings.active = [7]
        self.assertTrue(self.service.is_recording(7))
        self.assertFalse(self.service.is_recording(8))


class StartTests(unittest.IsolatedAsyncioTestCase):
    async def start(self, client, settings=SETTINGS):
        service = FetchService(settings, client_factory=lambda: client)
        with patch.object(fetch, 'BOX_TIMEOUT', 0.2), patch.object(fetch, 'GUIDE_TIMEOUT', 0.2):
            await service.start()
        return service

    async def test_login_failure(self):
        with self.assertRaisesRegex(FetchError, 'login failed'):
            await self.start(FakeClient(login_ok=False))

    async def test_no_box(self):
        client = FakeClient(boxes=0)
        with self.assertRaisesRegex(FetchError, 'No Fetch box'):
            await self.start(client)

    async def test_several_boxes_need_a_terminal_id(self):
        client = FakeClient(boxes=2)
        with self.assertRaisesRegex(FetchError, 'TERMINAL_ID'):
            await self.start(client)
        settings = Settings.from_env({'ACTIVATION_CODE': 'c', 'PIN': 'p', 'TERMINAL_ID': TERMINAL_ID + '1'})
        service = await self.start(FakeClient(boxes=2), settings)
        self.assertEqual(service.box.label, 'Lounge')

    async def test_missing_guide_only_warns(self):
        client = FakeClient(guide={})
        with self.assertLogs('fetchtv_pvr.fetch', 'WARNING'):
            service = await self.start(client)
        self.assertIsNone(service.guide())

    async def test_not_connected(self):
        service = FetchService(SETTINGS, client_factory=FakeClient)
        self.assertFalse(service.connected)
        self.assertIsNone(service.guide())
        with self.assertRaises(FetchError):
            _ = service.box
        await service.close()


if __name__ == '__main__':
    unittest.main()
