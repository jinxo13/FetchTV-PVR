"""Fakes of pyfetchtv's client and box, and of the live-TV service, for offline tests."""
from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace
from collections.abc import Callable

from pyfetchtv.api.const.message_types import MessageType, MessageTypeIn
from pyfetchtv.api.fetchtv_interface import SubscriberMessage
from pyfetchtv.api.json_objects.channel import Channel

from fetchtv_pvr.fetch import Booking
from fetchtv_pvr.lineup import LineupChannel

TERMINAL_ID = '100|AA:BB:CC:DD:EE:FF'
FIELDS = ['id', 'title', 'start', 'end', 'synopsis_id', 'rating', 'warnings', 'flags', 'genre', 'series_link',
          'episode_title', 'series_no', 'episode_no', 'series_id', 'program_id', 'series_crid', 'program_crid']


def channel_json(channel_id='50000001', number=20, name='ABC TV HD', epg_id=500001, triplet='9001:100:709',
                 **extra) -> dict:
    data = {'id': channel_id, 'number': number, 'name': name, 'epg_id': epg_id, 'isRecordable': True,
            'isVideo': True, 'isAudio': False, 'visible': True, 'primary': True,
            'image': 'http://img/?image_url=x&size=110x62', 'source': {'dvb': {'triplet': triplet}}}
    data.update(extra)
    return data


def channel(**kwargs) -> Channel:
    return Channel(channel_json(**kwargs))


def lineup_channel(number='20', name='ABC TV HD', channel_id='50000001', epg_id=500001,
                   service_id: int | None = 709) -> LineupChannel:
    return LineupChannel(channel_id, number, name, epg_id, service_id, '9001:100', 'http://logo', True)


def row(program_id, title, start, end, **values) -> list:
    data = {'id': program_id, 'title': title, 'start': start, 'end': end, 'synopsis_id': 1, 'rating': 40,
            'warnings': '', 'flags': 0, 'genre': 'Drama', 'series_link': '', 'episode_title': '', 'series_no': '',
            'episode_no': '', 'series_id': '', 'program_id': f'e{program_id}', 'series_crid': '',
            'program_crid': ''}
    data.update(values)
    return [data[name] for name in FIELDS]


def epg(channels: dict) -> dict:
    return {'__meta__': {'program_fields': FIELDS}, 'synopses': {'1': 'A synopsis'}, 'channels': channels}


def message(command: MessageTypeIn, group: MessageType = MessageType.RECORDING, **data) -> SubscriberMessage:
    return SubscriberMessage(0, data, group, command, TERMINAL_ID)


class FakeRecording(SimpleNamespace):
    pass


def series_tag(series_link, name='Drama', channel_id='50000001', **fields) -> SimpleNamespace:
    values = dict(series_link=series_link, id=series_link, name=name, channel_id=channel_id,
                  channel_name='ABC TV HD', episodes_to_keep=0, lead_time=3, lag_time=5)
    values.update(fields)
    return SimpleNamespace(**values)


class FakeBox:
    """Enough of FetchTvBox for FetchService. reply(params) decides what the box answers to a booking."""

    def __init__(self, publish: Callable[[SubscriberMessage], None]):
        self.publish = publish
        self.label = 'Lounge'
        self.terminal_id = TERMINAL_ID
        self.is_in_standby = False
        self.storage = SimpleNamespace(free_space=100.0)
        self.dvb_channels = {'50000001': channel()}
        self.recordings = SimpleNamespace(future={}, items={}, active=[], series=[])
        self.booked: list = []
        self.cancelled: list = []
        self.deleted: list = []
        self.series_booked: list = []
        self.series_cancelled: list = []
        self.series_reply = True  # whether the box confirms series changes
        self.delete_reply = True  # whether the box confirms deletes (a message sent while offline is lost)
        self.connected = True  # whether commands are sent: pyfetchtv returns False while the connection is down
        self.refreshes = 0
        self.next_id = 1000
        self.reply: Callable | None = self.reply_success

    def add_recording(self, recording_id, program_id, future=True, active=False, **fields):
        values = dict(id=recording_id, program_id=program_id, pending_delete=False,
                      dlna_url=f'http://box/web/{recording_id}', name='News', description='The news',
                      episode_title='', season='', episode='', channel_id='50000001', channel_name='ABC TV HD',
                      program_start=1_000_000, program_end=4_600_000, record_start=820_000,
                      record_end=4_900_000, series_id='', size=1000, view_count=0)
        values.update(fields)
        recording = FakeRecording(**values)
        self.recordings.items[recording_id] = recording
        if future:
            self.recordings.future[recording_id] = recording
        if active:
            self.recordings.active.append(recording_id)
        return recording

    def reply_success(self, params):
        self.next_id += 1
        self.add_recording(self.next_id, params.program_id, active=True)
        return [message(MessageTypeIn.RECORD_PROGRAM_SUCCESS, id=self.next_id, program_id=params.program_id)]

    def reply_failure(self, _params):
        return [message(MessageTypeIn.RECORD_PROGRAM_FAILURE, MessageType.UNKNOWN)]

    def refresh_future_recordings(self, _timeout=None):
        self.refreshes += 1
        return True

    def record_program(self, params):
        if not self.connected:
            return False
        self.booked.append(params)
        for reply in (self.reply(params) if self.reply else []):
            threading.Timer(0.01, self.publish, args=(reply,)).start()
        return True

    def cancel_recording(self, program_id):
        if not self.connected:
            return False
        self.cancelled.append(program_id)
        recording = next((r for r in self.recordings.items.values() if str(r.program_id) == str(program_id)), None)
        if recording is not None:  # the box's update carries its active recordings, without this one now
            started = recording.id in self.recordings.active
            self.recordings.active[:] = [i for i in self.recordings.active if i != recording.id]
            # like the box: STOP for a recording under way, CANCEL for one booked for later
            command = MessageTypeIn.RECORD_PROGRAM_STOP if started else MessageTypeIn.RECORD_PROGRAM_CANCEL
            stop = message(command, id=recording.id, program_id=program_id)
            threading.Timer(0.01, self.publish, args=(stop,)).start()
        return True

    def delete_recordings(self, ids):
        if not self.connected:
            return False
        self.deleted.extend(ids)
        if self.delete_reply:
            data = [{'id': i} for i in ids]
            reply = SubscriberMessage(0, data, MessageType.RECORDINGS, MessageTypeIn.RECORDINGS_DELETE, TERMINAL_ID)
            threading.Timer(0.01, self.publish, args=(reply,)).start()
        return True

    def record_series(self, params):
        if not self.connected:
            return False
        self.series_booked.append(params)
        if self.series_reply:
            self.recordings.series.append(series_tag(params.series_link, channel_id=params.channel_id))
            reply = message(MessageTypeIn.SERIES_TAG_LIST, MessageType.SERIES)
            threading.Timer(0.01, self.publish, args=(reply,)).start()
        return True

    def cancel_series(self, program_id, series_link):
        if not self.connected:
            return False
        self.series_cancelled.append((program_id, series_link))
        if self.series_reply:
            self.recordings.series[:] = [s for s in self.recordings.series if s.series_link != series_link]
            reply = message(MessageTypeIn.SERIES_TAG_LIST, MessageType.SERIES)
            threading.Timer(0.01, self.publish, args=(reply,)).start()
        return True


class FakeClient:
    """Enough of pyfetchtv's FetchTV for FetchService"""

    def __init__(self, login_ok=True, boxes=1, guide=None):
        self.login_ok = login_ok
        self.login_error = None if login_ok else 'INVALID'
        self.subscribers = {}
        self.box = FakeBox(self.publish)
        self._boxes = {f'{TERMINAL_ID}{i or ""}': self.box for i in range(boxes)}
        self.epg = guide if guide is not None else epg({})
        self.epg_regions = {'10': SimpleNamespace(state='SA', location='Adelaide'),
                            '28': SimpleNamespace(state='NSW', location='Sydney')}
        self.is_connected = True
        self.closed = False

    def add_subscriber(self, name, callback):
        self.subscribers[name] = callback

    def publish(self, msg):
        for callback in list(self.subscribers.values()):
            callback(msg)

    def login(self, _code, _pin):
        return self.login_ok

    def get_boxes(self):
        return dict(self._boxes) if self.login_ok else {}

    def close(self):
        self.closed = True


class FakeFetch:
    """Enough of FetchService for LiveChannel/LiveManager: bookings point at a test HTTP server"""

    def __init__(self, guide, url_for: Callable[[int], str]):
        self._guide = guide
        self.url_for = url_for
        self.booked: list = []
        self.released: list = []
        self.fail_next = 0
        self.unconfirmed_next = 0  # bookings the box does not confirm
        self.not_sent_next = 0  # bookings not sent: the connection to Fetch is down
        self.not_deleting: set[int] = set()  # recordings whose release the box does not confirm
        self.late: dict[str, int] = {}  # programme id: a recording the box took after an unconfirmed booking
        self.connected = True
        self._stopped: dict[int, asyncio.Event] = {}
        self._next_id = 0

    def guide(self):
        return self._guide

    async def book(self, channel, programme, *, pending=None):
        from fetchtv_pvr.fetch import PendingBooking, now_ms
        if pending:
            pending(PendingBooking(str(programme.program_id), channel.channel_id, TERMINAL_ID, now_ms(),
                                   programme.end + 300_000, []))
        if self.fail_next:
            self.fail_next -= 1
            from fetchtv_pvr.fetch import BookingFailed
            raise BookingFailed('no tuner')
        if self.not_sent_next:
            self.not_sent_next -= 1
            from fetchtv_pvr.fetch import NotSent
            raise NotSent('Could not record: the connection to Fetch is down')
        if self.unconfirmed_next:
            self.unconfirmed_next -= 1
            from fetchtv_pvr.fetch import BookingUnconfirmed
            raise BookingUnconfirmed('no answer')
        self._next_id += 1
        booking = Booking(self._next_id, str(programme.program_id), self.url_for(self._next_id), owned=True)
        self.booked.append((programme.title, booking))
        return booking

    async def release(self, bookings):
        self.released.extend(b.recording_id for b in bookings if b.owned)
        return [b for b in bookings if b.owned and b.recording_id in self.not_deleting]

    def pending_match(self, request):
        return self.late.get(request.program_id)

    async def late_recording(self, request):
        return self.pending_match(request)

    def stopped_event(self, recording_id):
        return self._stopped.setdefault(int(recording_id), asyncio.Event())
