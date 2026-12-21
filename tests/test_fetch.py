import asyncio
import tempfile
import threading
import unittest
from unittest.mock import patch

from pyfetchtv.api.const.message_types import MessageType, MessageTypeIn
from pyfetchtv.api.fetchtv_interface import SubscriberMessage

from fetchtv_pvr import fetch
from fetchtv_pvr.config import Settings
from fetchtv_pvr.fetch import (Booking, BookingFailed, BookingUnconfirmed, FetchError, FetchService, NotSent,
                               device_id)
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
        with self.assertLogs('fetchtv_pvr.fetch', 'INFO') as logs:
            booking = await self.service.book(lineup_channel(), programme())
        self.assertIn('Asking the box to record News on ABC TV HD (programme 5)', logs.output[0])
        self.assertTrue(any('(recording 1001, ' in line for line in logs.output))
        self.assertEqual(booking, Booking(1001, '5', 'http://box/web/1001.mpg', owned=True))
        params = self.box.booked[0]
        self.assertEqual((params.channel_id, params.program_id, params.epg_program_id), ('50000001', 5, 'e5'))

    async def test_book_waits_for_the_box_to_list_the_recording(self):
        def confirmed_first(params):  # like the box: the confirmation comes just before the update that lists it
            threading.Timer(0.1, self.box.add_recording, args=(1001, params.program_id)).start()
            return [message(MessageTypeIn.RECORD_PROGRAM_SUCCESS, id=1001, program_id=params.program_id)]
        self.box.reply = confirmed_first
        booking = await self.service.book(lineup_channel(), programme())
        self.assertEqual(booking, Booking(1001, '5', 'http://box/web/1001.mpg', owned=True))

    async def test_booking_never_listed_is_unconfirmed(self):
        def confirmed_only(params):
            return [message(MessageTypeIn.RECORD_PROGRAM_SUCCESS, id=1001, program_id=params.program_id)]
        self.box.reply = confirmed_only
        with (patch.object(fetch, 'LISTED_TIMEOUT', 0.05), patch.object(fetch, 'LISTED_POLL', 0.01),
              self.assertRaises(BookingUnconfirmed)):
            await self.service.book(lineup_channel(), programme())

    async def test_existing_recording_never_listed_fails(self):
        recording = self.box.add_recording(77, 5, future=True)
        del self.box.recordings.items[77]
        self.box.recordings.future[77] = recording
        with (patch.object(fetch, 'LISTED_TIMEOUT', 0.05), patch.object(fetch, 'LISTED_POLL', 0.01),
              self.assertRaises(BookingFailed)):
            await self.service.book(lineup_channel(), programme())

    async def test_a_booking_not_sent_fails_at_once(self):
        self.box.connected = False
        with self.assertRaises(NotSent) as raised:
            await self.service.book(lineup_channel(), programme())
        self.assertIn('Could not record News', str(raised.exception))
        self.assertEqual((self.box.booked, self.service._waiters), ([], []))

    async def test_release_not_sent_is_left_for_later(self):
        booking = await self.service.book(lineup_channel(), programme())
        self.box.connected = False
        with self.assertLogs('fetchtv_pvr.fetch', 'WARNING'):
            self.assertEqual(await self.service.release([booking]), [booking])
        self.assertEqual((self.box.cancelled, self.box.deleted), ([], []))
        self.box.connected = True  # reconnected: the next sweep releases it
        self.assertEqual(await self.service.release([booking]), [])
        self.assertEqual(self.box.deleted, [booking.recording_id])

    async def test_a_delete_not_sent_after_the_cancel_is_left_for_later(self):
        booking = await self.service.book(lineup_channel(), programme())
        sent = self.box.cancel_recording

        def cancel_then_drop(program_id):
            result = sent(program_id)
            self.box.connected = False
            return result
        self.box.cancel_recording = cancel_then_drop
        with self.assertLogs('fetchtv_pvr.fetch', 'WARNING'):
            self.assertEqual(await self.service.release([booking]), [booking])
        self.assertEqual(self.box.deleted, [])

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
        with patch.object(fetch, 'BOOK_TIMEOUT', 0.05), self.assertRaises(BookingUnconfirmed):
            await self.service.book(lineup_channel(), programme())

    async def test_a_late_recording_is_one_not_deleted_and_not_the_users(self):
        request = fetch.PendingBooking('5', '50000001', TERMINAL_ID, 10000, 50000, [])
        self.assertIsNone(await self.service.late_recording(request))
        self.box.add_recording(90, 5, created=10000, future=False, pending_delete=True)
        self.box.add_recording(91, 5, created=10000, future=True)
        self.service.keep(91)
        self.assertIsNone(await self.service.late_recording(request))
        self.box.add_recording(92, 5, created=10000, future=True)
        self.assertEqual(await self.service.late_recording(request), 92)

    async def test_pending_is_saved_before_send_then_confirmed_before_listing(self):
        journal = []

        def reply(params):
            self.assertEqual(len(journal), 1)
            self.assertIsNone(journal[0].recording_id)
            return self.box.reply_success(params)

        self.box.reply = reply
        booking = await self.service.book(lineup_channel(), programme(), pending=journal.append)
        self.assertEqual(journal[-1].recording_id, booking.recording_id)
        self.assertEqual(journal[0].program_id, '5')

    async def test_pending_does_not_claim_other_recordings(self):
        request = fetch.PendingBooking('5', '50000001', TERMINAL_ID, 10000, 100000, [20])
        self.box.add_recording(20, 5, created=10000)
        self.box.add_recording(21, 5, created=10000, channel_id='other')
        self.box.add_recording(22, 5, created=90000)
        self.box.add_recording(23, 5, created=2000)
        self.assertIsNone(self.service.pending_match(request))
        self.box.add_recording(24, 5, created=9000)
        self.assertEqual(self.service.pending_match(request), 24)
        self.box.add_recording(25, 5, created=9000)
        self.assertIsNone(self.service.pending_match(request))
        self.box.terminal_id = 'other'
        self.assertIsNone(self.service.pending_match(request))

    async def test_existing_recording_creates_no_pending_request(self):
        self.box.add_recording(44, 5)
        journal = []
        result = await self.service.book(lineup_channel(), programme(), pending=journal.append)
        self.assertFalse(result.owned)
        self.assertEqual(journal, [])

    async def test_the_box_messages_and_its_running_recordings_are_logged(self):
        with self.assertLogs('fetchtv_pvr.fetch', 'INFO') as logs:
            self.box.recordings.active[:] = [8, 3]
            self.client.publish(message(MessageTypeIn.RECORD_PROGRAM_START, id=3, program_id=4))
            await asyncio.sleep(0.01)
            self.client.publish(message(MessageTypeIn.RECORD_PROGRAM_START, id=8, program_id=6))
            await asyncio.sleep(0.01)
            self.box.recordings.active[:] = []
            self.client.publish(SubscriberMessage(0, [{'id': 3}], MessageType.RECORDINGS,
                                                  MessageTypeIn.RECORDINGS_DELETE, TERMINAL_ID))
            await asyncio.sleep(0.01)
        lines = [line.split(':', 2)[2] for line in logs.output]
        self.assertEqual(lines, ['Box reports RECORD_PROGRAM_START for recording 3 (programme 4)',
                                 'Box is recording [3, 8]',
                                 'Box reports RECORD_PROGRAM_START for recording 8 (programme 6)',
                                 'Box confirms deleting recordings [3]', 'Box is recording nothing'])

    async def test_release_allows_ten_seconds_for_stop_confirmation(self):
        self.box.add_recording(8, '8', future=True)
        booking = Booking(8, '8', 'u', owned=True)
        with patch.object(asyncio, 'wait_for', wraps=asyncio.wait_for) as wait:
            self.assertTrue(await self.service._stop_all([booking]))
        self.assertEqual(wait.await_args.args[1], 10)
        self.assertTrue(self.service.stopped_event(8).is_set())

    async def test_a_stop_the_box_does_not_report_is_logged(self):
        self.box.add_recording(5, 5, future=False)
        with patch.object(fetch, 'STOP_TIMEOUT', 0.05), self.assertLogs('fetchtv_pvr.fetch', 'INFO') as logs:
            await self.service.release([Booking(5, 'other', 'u', owned=True)])  # cancels a programme it lacks
        self.assertIn('Cancelling recording 5 (programme other)', logs.output[0])
        self.assertIn('did not report recording 5 stopping', logs.output[1])
        self.assertIn('Deleting recordings [5]', logs.output[2])

    async def test_gone(self):
        self.box.add_recording(10, 1, future=False)
        self.assertFalse(self.service.gone(10), 'listed')
        self.assertTrue(self.service.gone(11), 'not listed at all')
        self.box.add_recording(12, 1, future=False, pending_delete=True)
        self.assertTrue(self.service.gone(12))
        self.box.recordings.active.append(12)
        self.assertFalse(self.service.gone(12), 'still recording')
        self.box.add_recording(13, 1, future=True)
        self.client.publish(SubscriberMessage(0, [{'id': 13}, {'name': 'no id'}], MessageType.RECORDINGS,
                                              MessageTypeIn.RECORDINGS_DELETE, TERMINAL_ID))
        await asyncio.sleep(0.01)
        self.assertTrue(self.service.gone(13), 'the box said it deleted it')

    async def test_release_reports_what_the_box_did_not_confirm(self):
        booking = await self.service.book(lineup_channel(), programme())
        self.box.delete_reply = False
        with patch.object(fetch, 'DELETE_TIMEOUT', 0.1), self.assertLogs('fetchtv_pvr.fetch', 'WARNING'):
            self.assertEqual(await self.service.release([booking]), [booking])
        self.box.delete_reply = True
        self.assertEqual(await self.service.release([booking]), [])
        self.assertEqual(self.box.deleted, [booking.recording_id] * 2)
        self.assertEqual(await self.service.release([booking]), [], 'gone: nothing sent again')
        self.assertEqual(len(self.box.deleted), 2)

    async def test_release_of_a_booking_that_never_started(self):
        # the next programme, booked ahead: the box cancels it, has no file, and confirms deleting nothing
        self.box.add_recording(8, '8', future=True)
        self.box.delete_reply = False
        booking = Booking(8, '8', 'u', owned=True)
        self.assertEqual(await self.service.release([booking]), [])
        self.assertEqual((self.box.cancelled, self.box.deleted), (['8'], [8]))
        self.assertEqual(await self.service.release([booking]), [], 'gone: nothing sent again')
        self.assertEqual(self.box.deleted, [8])

    async def test_a_cancelled_recording_that_had_started_waits_for_its_delete(self):
        self.box.add_recording(9, '9', future=True)
        self.client.publish(message(MessageTypeIn.RECORD_PROGRAM_START, id=9, program_id='9'))
        await asyncio.sleep(0.02)
        self.box.delete_reply = False
        booking = Booking(9, '9', 'u', owned=True)
        with patch.object(fetch, 'DELETE_TIMEOUT', 0.1), self.assertLogs('fetchtv_pvr.fetch', 'WARNING'):
            self.assertEqual(await self.service.release([booking]), [booking])

    async def test_release_cancels_and_deletes_only_owned_recordings(self):
        owned = await self.service.book(lineup_channel(), programme())
        users = Booking(77, '9', 'u', owned=False)
        await self.service.release([owned, users])
        self.assertEqual((self.box.cancelled, self.box.deleted), ([owned.program_id], [owned.recording_id]))

    async def test_release_of_a_stopped_recording_only_deletes_it(self):
        self.box.add_recording(5, '5', future=False)
        booking = Booking(5, '5', 'u', owned=True)
        self.service.stopped_event(5).set()
        self.assertEqual(await self.service.release([booking]), [])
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


class UserRecordingTests(unittest.IsolatedAsyncioTestCase):
    """What the NextPVR API asks for on the user's behalf"""

    async def asyncSetUp(self):
        self.client = FakeClient(guide=epg({'500001': [row(5, 'News', 0, 10)]}))
        self.service = FetchService(SETTINGS, client_factory=lambda: self.client)
        await self.service.start()
        self.box = self.client.box

    async def test_schedule_passes_the_padding_and_keeps_the_recording(self):
        before = self.service.changed_at = 0
        recording_id = await self.service.schedule(lineup_channel(), programme(), 1, 2)
        params = self.box.booked[0]
        self.assertEqual((params.lead_time_min, params.lag_time_min), (1, 2))
        self.assertIn(recording_id, self.service.kept)
        self.assertGreater(self.service.changed_at, before)

    async def test_release_leaves_a_recording_the_user_asked_for(self):
        live = await self.service.book(lineup_channel(), programme())  # live TV made it first
        refreshes = self.box.refreshes
        self.assertEqual(await self.service.schedule(lineup_channel(), programme()), live.recording_id)
        self.assertEqual(self.box.refreshes, refreshes)
        self.assertEqual(len(self.box.booked), 1)
        await self.service.release([live])
        self.assertEqual((self.box.cancelled, self.box.deleted), ([], []))

    async def test_removing_a_scheduled_recording_cancels_it(self):
        self.box.add_recording(70, 5, future=True)
        self.assertTrue(await self.service.remove_for_user(70))
        self.assertEqual((self.box.cancelled, self.box.deleted), (['5'], []))
        self.assertNotIn(70, self.box.recordings.future)

    async def test_removing_a_running_recording_stops_and_deletes_it(self):
        self.box.add_recording(71, 6, future=False, active=True)
        self.assertTrue(await self.service.remove_for_user(71))
        self.assertEqual((self.box.cancelled, self.box.deleted), (['6'], [71]))
        self.assertIn(71, self.service.deleted)

    async def test_removing_a_finished_recording_deletes_it_even_if_the_user_made_it_on_the_box(self):
        self.box.add_recording(72, 7, future=False)
        self.assertTrue(await self.service.remove_for_user(72))
        self.assertEqual((self.box.cancelled, self.box.deleted), ([], [72]))
        self.assertFalse(await self.service.remove_for_user(72))  # already gone
        self.assertFalse(await self.service.remove_for_user(999))

    async def test_a_delete_not_sent_keeps_the_recording_shown(self):
        self.box.add_recording(74, 8, future=False)
        self.box.connected = False
        with self.assertRaises(NotSent):
            await self.service.remove_for_user(74)
        self.assertNotIn(74, self.service.deleted)

    async def test_a_lost_delete_is_shown_again_when_the_box_resends_its_state(self):
        self.box.add_recording(75, 8, future=False)
        self.box.add_recording(76, 9, future=False)
        self.box.delete_reply = False  # sent, but lost: the box still lists them
        for recording_id in (75, 76):
            self.assertTrue(await self.service.remove_for_user(recording_id))
        box_found = message(MessageTypeIn.BOX_FOUND, MessageType.BOX)
        self.service._dispatch(box_found)  # too soon to tell
        self.assertEqual(self.service.deleted, {75, 76})
        del self.box.recordings.items[76]  # the box dropped this one after all
        with patch.object(fetch, 'LOST_DELETE_SECONDS', 0), self.assertLogs('fetchtv_pvr.fetch', 'WARNING') as logs:
            self.service._dispatch(box_found)
        self.assertIn('never got the delete of recordings [75]', logs.output[0])
        self.assertEqual(self.service.deleted, set())

    async def test_an_unconfirmed_stop_only_warns(self):
        self.box.add_recording(73, 8, future=False, active=True)
        self.box.cancel_recording = lambda program_id: True  # sent, but the box never confirms it
        with patch.object(fetch, 'STOP_TIMEOUT', 0.05), self.assertLogs('fetchtv_pvr.fetch', 'WARNING'):
            self.assertTrue(await self.service.remove_for_user(73))
        self.assertEqual(self.box.deleted, [73])

    async def test_add_and_cancel_a_series(self):
        tagged = Guide(epg({'1': [row(9, 'Drama', 0, 10, series_link='S1')]})).programmes(1)[0]
        self.assertTrue(await self.service.add_series(lineup_channel(), tagged, 2, 4, 3))
        params = self.box.series_booked[0]
        self.assertEqual((params.series_link, params.lead_time_min, params.num_episodes_to_keep), ('S1', 2, 3))
        self.assertTrue(self.service.has_series('S1'))
        self.assertTrue(await self.service.add_series(lineup_channel(), tagged))  # already: nothing sent
        self.assertEqual(len(self.box.series_booked), 1)
        self.assertTrue(await self.service.cancel_series('S1', '9'))
        self.assertEqual(self.box.series_cancelled, [('9', 'S1')])
        self.assertFalse(await self.service.cancel_series('S1'))

    async def test_series_need_a_series_link_and_a_confirmation(self):
        with self.assertRaisesRegex(FetchError, 'not part of a series'):
            await self.service.add_series(lineup_channel(), programme())
        tagged = Guide(epg({'1': [row(9, 'Drama', 0, 10, series_link='S2')]})).programmes(1)[0]
        self.box.series_reply = False
        with patch.object(fetch, 'SERIES_TIMEOUT', 0.05):
            self.assertFalse(await self.service.add_series(lineup_channel(), tagged))

    async def test_recording_and_series_messages_move_the_change_clock(self):
        self.service.changed_at = 0
        self.client.publish(message(MessageTypeIn.RECORDINGS_UPDATE))
        for _ in range(50):
            if self.service.changed_at:
                break
            await asyncio.sleep(0.01)
        self.assertGreater(self.service.changed_at, 0)


class StartTests(unittest.IsolatedAsyncioTestCase):
    async def start(self, client, settings=SETTINGS):
        service = FetchService(settings, client_factory=lambda: client)
        with patch.object(fetch, 'BOX_TIMEOUT', 0.2), patch.object(fetch, 'GUIDE_TIMEOUT', 0.2):
            await service.start()
        return service

    def test_box_found_before_box_selection(self):
        service = FetchService(SETTINGS)
        with patch.object(service, '_check_deletes', wraps=service._check_deletes) as check:
            service._dispatch(message(MessageTypeIn.BOX_FOUND, MessageType.BOX))
            check.assert_not_called()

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


class DeviceIdTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.settings = Settings.from_env({'ACTIVATION_CODE': 'c', 'PIN': 'p', 'DATA_DIR': folder.name})

    def test_made_once_and_kept(self):
        with self.assertLogs('fetchtv_pvr.fetch', 'INFO'):
            made = device_id(self.settings)
        self.assertRegex(made, r'^[0-9a-f]{16}$')
        self.assertEqual(self.settings.device_id_file.read_text(), made + '\n')
        self.assertEqual(device_id(self.settings), made)
        self.settings.device_id_file.write_text('  \n')
        with self.assertLogs('fetchtv_pvr.fetch', 'INFO'):
            self.assertNotEqual(device_id(self.settings), made, 'an empty file gets a new one')

    async def test_the_client_logs_in_with_it(self):
        client = FakeClient(login_ok=False)
        with patch.object(fetch, 'FetchTV', return_value=client) as made, \
                self.assertLogs('fetchtv_pvr.fetch', 'INFO'), self.assertRaises(FetchError):
            await FetchService(self.settings).start()
        self.assertEqual(made.call_args.kwargs, {'device_id': self.settings.device_id_file.read_text().strip()})
