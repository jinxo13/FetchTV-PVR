"""The Fetch box, through pyfetchtv, for asyncio code.

pyfetchtv runs a websocket thread and calls subscribers on other threads; its events are handed to the event
loop here. Its blocking calls run in worker threads.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, replace
from collections.abc import Callable

from pyfetchtv.api.const.message_types import MessageType, MessageTypeIn
from pyfetchtv.api.fetchtv import FetchTV, new_device_id
from pyfetchtv.api.fetchtv_box import FetchTvBox
from pyfetchtv.api.fetchtv_box_interface import RecordProgramParameters, RecordSeriesParameters
from pyfetchtv.api.fetchtv_interface import SubscriberMessage
from pyfetchtv.api.json_objects.epg import Program

from fetchtv_pvr.config import Settings
from fetchtv_pvr.guide import Guide
from fetchtv_pvr.lineup import LineupChannel

logger = logging.getLogger(__name__)

BOOKED = (MessageTypeIn.RECORD_PROGRAM_SUCCESS, MessageTypeIn.RECORD_PROGRAM_START)
STOPPED = (MessageTypeIn.RECORD_PROGRAM_STOP, MessageTypeIn.RECORD_PROGRAM_CANCEL)
CHANGES = (MessageType.RECORDING, MessageType.SERIES)  # message groups that change the recordings or series
BOOK_TIMEOUT = 10.0
LISTED_TIMEOUT = 10.0  # the box confirms a booking a moment before its recording list has it
LISTED_POLL = 0.1
SERIES_TIMEOUT = 10.0
STOP_TIMEOUT = 10.0
DELETE_TIMEOUT = 5.0  # how long release waits for the box to confirm a delete
LOST_DELETE_SECONDS = 30.0  # a user's delete the box still ignores this long after it was sent was lost
DEFAULT_LEAD_MINUTES = 3
DEFAULT_LAG_MINUTES = 5
BOX_TIMEOUT = 30.0
GUIDE_TIMEOUT = 60.0


class FetchError(RuntimeError):
    pass


class BookingFailed(FetchError):
    """The box refused a recording, usually because no tuner is free"""


class BookingUnconfirmed(BookingFailed):
    """The box did not answer a booking in time: it may still take it later (or the message was lost)"""


class NotSent(FetchError):
    """A command was not sent: the connection to Fetch was down (it reconnects by itself, usually within seconds),
    and pyfetchtv does not send it later"""


@dataclass(frozen=True)
class Booking:
    """A recording of one programme. owned is False when it is the user's own (never cancel or delete it)."""
    recording_id: int
    program_id: str
    url: str
    owned: bool


@dataclass(frozen=True)
class PendingBooking:
    """A live request saved before sending, until its recording is tracked or the request is refused."""
    program_id: str
    channel_id: str
    terminal_id: str
    requested: int
    until: int
    excluded: list[int]
    recording_id: int | None = None

    def matches(self, recording) -> bool:
        if (str(recording.program_id) != self.program_id or str(recording.channel_id) != self.channel_id
                or recording.id in self.excluded):
            return False
        if self.recording_id is not None:
            return recording.id == self.recording_id
        # With no acknowledgement, only accept a new recording created near the send.
        # The box clock can lag this host by a few seconds.
        return self.requested - 5000 <= recording.created <= self.requested + 60_000


def device_id(settings: Settings) -> str:
    """This server's device id for Fetch, made the first time and kept in the data folder. Its own id keeps Fetch
    from taking it for another app on the same account (pyfetchtv's default is the same for all)."""
    path = settings.device_id_file
    try:
        kept = path.read_text(encoding='utf-8').strip()
    except FileNotFoundError:
        kept = ''
    if kept:
        return kept
    made = new_device_id()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(made + '\n', encoding='utf-8')
    logger.info('Made a device id for Fetch, kept in %s', path)
    return made


def now_ms() -> int:
    return int(time.time() * 1000)


class _Waiter:
    def __init__(self, predicate: Callable[[SubscriberMessage], bool], future: asyncio.Future):
        self.predicate = predicate
        self.future = future


class FetchService:
    def __init__(self, settings: Settings, client_factory: Callable[[], FetchTV] | None = None):
        self._settings = settings
        self._client_factory = client_factory
        self._client: FetchTV | None = None
        self._box: FetchTvBox | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._waiters: list[_Waiter] = []
        self._stopped: dict[int, asyncio.Event] = {}
        self._booking_lock = asyncio.Lock()
        self._guide: Guide | None = None
        self.on_keep: Callable[[int], None] | None = None
        self._kept: set[int] = set()  # recordings the user asked for: release() never removes them
        self.deleted: set[int] = set()  # recordings deleted from here, until the box drops them
        self._deleted_at: dict[int, float] = {}  # when each was sent (monotonic)
        self._active: list[int] | None = None  # the box's running recordings, as last logged
        self._confirmed_deleted: set[int] = set()  # recordings the box said it deleted (pyfetchtv does not mark them)
        self._started: set[int] = set()  # recordings the box said it started
        self._never_started: set[int] = set()  # bookings cancelled before they started: the box has nothing to delete
        self._delete_sent: set[int] = set()  # recordings a delete has been sent for
        self.changed_at = int(time.time())  # when the recordings or series last changed (seconds)

    # ---- connection ----
    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        if self._client_factory is not None:
            client = self._client_factory()
        else:
            client = FetchTV(device_id=device_id(self._settings))
        client.add_subscriber('fetchtv-pvr', self._on_message)
        self._client = client
        if not await asyncio.to_thread(client.login, self._settings.activation_code, self._settings.pin):
            raise FetchError(f'Fetch login failed ({client.login_error})')
        self._box = await self._wait_for_box()
        logger.info('Connected to box %s (%s)', self._box.label, self._box.terminal_id)
        await self._wait_for_guide()
        await asyncio.to_thread(self._box.refresh_future_recordings, BOOK_TIMEOUT)

    async def _wait_for_box(self) -> FetchTvBox:
        deadline = time.monotonic() + BOX_TIMEOUT
        while time.monotonic() < deadline:
            boxes = self._client.get_boxes()
            wanted = self._settings.terminal_id
            if wanted and wanted in boxes:
                return boxes[wanted]
            if boxes and not wanted:
                if len(boxes) > 1:
                    raise FetchError('Several boxes found; set TERMINAL_ID to one of: ' + ', '.join(boxes))
                return next(iter(boxes.values()))
            await asyncio.sleep(0.5)
        raise FetchError('No Fetch box answered. Is it switched on and online?')

    async def _wait_for_guide(self) -> None:
        deadline = time.monotonic() + GUIDE_TIMEOUT
        # pyfetchtv loads the guide on its own thread, with no event to wait on
        while time.monotonic() < deadline and not self.guide():  # noqa: ASYNC110
            await asyncio.sleep(0.5)
        if not self.guide():
            logger.warning('The guide has not loaded yet')

    async def close(self) -> None:
        if self._client is not None:
            await asyncio.to_thread(self._client.close)

    @property
    def box(self) -> FetchTvBox:
        """The box: pyfetchtv keeps the same object, updating it in place when the box resends its whole state"""
        if self._box is None:
            raise FetchError('Not connected')
        return self._box

    @property
    def connected(self) -> bool:
        return self._box is not None and self._client is not None and self._client.is_connected

    def region_names(self) -> dict[int, str]:
        """Fetch's guide regions by id, e.g. {28: 'Sydney NSW'}"""
        regions = (self._client.epg_regions if self._client is not None else None) or {}
        return {int(key): f'{region.location} {region.state}'.strip() for key, region in regions.items()}

    def guide(self) -> Guide | None:
        """The guide, re-indexed whenever pyfetchtv loads a new one"""
        if self._client is None:
            return None
        epg = self._client.epg
        if not epg or 'channels' not in epg:
            return None
        if self._guide is None or self._guide.source is not epg:
            self._guide = Guide(epg)
            logger.info('Guide loaded: %d programmes', len(self._guide))
        return self._guide

    # ---- events ----
    def _on_message(self, message: SubscriberMessage) -> None:
        """Called on a pyfetchtv thread"""
        if self._loop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._dispatch, message)

    def _dispatch(self, message: SubscriberMessage) -> None:
        if message.group in CHANGES or message.command in STOPPED:
            self.changed_at = int(time.time())
        if message.command == MessageTypeIn.RECORDINGS_DELETE and isinstance(message.message, list):
            ids = [int(item['id']) for item in message.message if isinstance(item, dict) and item.get('id') is not None]
            logger.info('Box confirms deleting recordings %s', ids)
            self._confirmed_deleted.update(ids)
        if message.group == MessageType.RECORDING and isinstance(message.message, dict):
            self._recording_event(message.command, message.message)
        # The first announcement can arrive while start() is still selecting a box.
        if message.command == MessageTypeIn.BOX_FOUND and self._box is not None:
            self._check_deletes()
        self._log_active()
        for waiter in self._waiters:  # set_result only schedules callbacks: the list does not change here
            if not waiter.future.done() and waiter.predicate(message):
                waiter.future.set_result(message)

    def _recording_event(self, command: MessageTypeIn, details: dict) -> None:
        logger.info('Box reports %s for recording %s (programme %s)', command.name, details.get('id'),
                    details.get('program_id'))
        if details.get('id') is None:
            return
        recording_id = int(details['id'])
        if command == MessageTypeIn.RECORD_PROGRAM_START:
            self._started.add(recording_id)
        elif command == MessageTypeIn.RECORD_PROGRAM_CANCEL and recording_id not in self._started:
            # a booking for later, such as the next programme: pyfetchtv keeps listing it, but the box made no file
            self._never_started.add(recording_id)
        if command in STOPPED:
            self.stopped_event(recording_id).set()

    def _check_deletes(self) -> None:
        """After the box resends its whole state: forget deletes of recordings it no longer lists, and show again
        those it still lists, not as waiting to be deleted, well after the delete was sent. That delete was lost
        (a connection can fail unnoticed), and the user can now try again."""
        items = self.box.recordings.items
        lost = {i for i in self.deleted if i in items and not items[i].pending_delete
                and time.monotonic() - self._deleted_at.get(i, 0.0) >= LOST_DELETE_SECONDS}
        if lost:
            logger.warning('The box never got the delete of recordings %s: showing them again', sorted(lost))
        for recording_id in [i for i in self.deleted if i in lost or i not in items]:
            self.deleted.discard(recording_id)
            self._deleted_at.pop(recording_id, None)
        if lost:
            self.changed_at = int(time.time())

    def _log_active(self) -> None:
        """Log the box's list of running recordings whenever it changes (each takes a tuner's multiplex)"""
        if self._box is None:
            return
        active = sorted(int(i) for i in self.box.recordings.active)
        if active != self._active:
            self._active = active
            logger.info('Box is recording %s', active or 'nothing')

    def _waiter(self, predicate: Callable[[SubscriberMessage], bool]) -> _Waiter:
        waiter = _Waiter(predicate, asyncio.get_running_loop().create_future())
        self._waiters.append(waiter)
        return waiter

    async def _wait(self, waiter: _Waiter, seconds: float) -> SubscriberMessage | None:
        try:
            return await asyncio.wait_for(waiter.future, seconds)
        except TimeoutError:
            return None
        finally:
            self._waiters.remove(waiter)

    def stopped_event(self, recording_id: int) -> asyncio.Event:
        """Set when the box reports that the recording stopped or was cancelled"""
        return self._stopped.setdefault(int(recording_id), asyncio.Event())

    def is_recording(self, recording_id: int) -> bool:
        return int(recording_id) in {int(i) for i in self.box.recordings.active}

    def gone(self, recording_id: int) -> bool:
        """The box has deleted the recording (said so, or lists it as pending delete or not at all), or it was a
        booking cancelled before it started that a delete has been sent for (the box confirms deleting nothing, as
        it made no file), and the box is not recording it"""
        recording_id = int(recording_id)
        recordings = self.box.recordings
        recording = recordings.items.get(recording_id)
        deleted = (recording_id in self._confirmed_deleted
                   or (recording_id in self._never_started and recording_id in self._delete_sent)
                   or (recording is not None and recording.pending_delete)
                   or (recording is None and recording_id not in recordings.future))
        return deleted and not self.is_recording(recording_id)

    def pending_match(self, request: PendingBooking) -> int | None:
        """Never adopt an ambiguous match or a recording the user chose to keep."""
        if request.terminal_id != self.box.terminal_id:
            return None
        recordings = self.box.recordings
        candidates = {**recordings.future, **recordings.items}
        matches = [r.id for r in candidates.values()
                   if r.id not in self._kept and request.matches(r) and not self.gone(r.id)]
        return matches[0] if len(matches) == 1 else None

    async def late_recording(self, request: PendingBooking) -> int | None:
        await asyncio.to_thread(self.box.refresh_future_recordings, BOOK_TIMEOUT)
        return self.pending_match(request)

    async def _send(self, what: str, command: Callable[..., bool], *args) -> None:
        """Send a command to the box (on a thread); NotSent if it could not be sent"""
        if not await asyncio.to_thread(command, *args):
            raise NotSent(f'Could not {what}: the connection to Fetch is down. Try again in a moment.')

    async def _send_awaited(self, waiter: _Waiter, what: str, command: Callable[..., bool], *args) -> None:
        """_send for a command whose reply the waiter looks out for: a command not sent drops the waiter (_wait
        drops it otherwise)"""
        try:
            await self._send(what, command, *args)
        except (NotSent, asyncio.CancelledError):
            self._waiters.remove(waiter)
            raise

    # ---- recordings ----
    async def _recording_url(self, recording_id: int) -> str | None:
        """The address of a recording's file, once the box lists it: a booking's confirmation can come just before
        the update that lists it. None if it is not listed within LISTED_TIMEOUT."""
        deadline = time.monotonic() + LISTED_TIMEOUT
        while True:
            recording = self.box.recordings.items.get(recording_id)
            if recording is not None:
                return recording.dlna_url + '.mpg'
            if time.monotonic() >= deadline:
                return None
            await asyncio.sleep(LISTED_POLL)

    def _existing(self, programme: Program) -> int | None:
        """A recording of the programme that the box already has (booked by the user, or still running)"""
        program_id = str(programme.program_id)
        for recording in list(self.box.recordings.future.values()) + list(self.box.recordings.items.values()):
            current = recording.id in self.box.recordings.future or self.is_recording(recording.id)
            if str(recording.program_id) == program_id and not recording.pending_delete and current:
                return recording.id
        return None

    async def book(self, channel: LineupChannel, programme: Program, lead_minutes: int = DEFAULT_LEAD_MINUTES,
                   lag_minutes: int = DEFAULT_LAG_MINUTES, *,
                   pending: Callable[[PendingBooking], None] | None = None) -> Booking:
        """Record a programme (reusing the box's own recording of it if there is one)"""
        async with self._booking_lock:  # failures do not say which booking failed, so book one at a time
            refreshed = await asyncio.to_thread(self.box.refresh_future_recordings, BOOK_TIMEOUT)
            existing = self._existing(programme)
            if existing is not None:
                logger.info('Using the existing recording %s of %s', existing, programme.title)
                url = await self._recording_url(existing)
                if url is None:  # not ours: never BookingUnconfirmed, whose late recording would be removed
                    raise BookingFailed(f'The box has not listed its recording {existing} of {programme.title}')
                return Booking(existing, str(programme.program_id), url, owned=False)
            program_id = str(programme.program_id)

            params = RecordProgramParameters(channel_id=channel.channel_id, epg_program_id=programme.epg_program_id,
                                             program_id=programme.program_id, lead_time_min=lead_minutes,
                                             lag_time_min=lag_minutes)
            request = None
            if pending:
                if not refreshed:
                    raise NotSent('Could not verify the schedule before live booking')
                excluded = [r.id for r in self.box.recordings.items.values() if str(r.program_id) == program_id]
                request = PendingBooking(program_id, str(channel.channel_id), self.box.terminal_id, now_ms(),
                                         programme.end + lag_minutes * 60_000, excluded)
                pending(request)
            asked = time.monotonic()
            recording_id = await self._request_booking(channel, programme, params, request)
            if pending and request:
                pending(replace(request, recording_id=recording_id))
            url = await self._recording_url(recording_id)
            if url is None:  # LiveManager looks out for it, and removes it once the box lists it
                raise BookingUnconfirmed(f'The box did not list recording {recording_id} of {programme.title} '
                                         f'({time.monotonic() - asked:.1f} s)')
            logger.info('Recording %s on %s (recording %s, %.1f s)', programme.title, channel.name, recording_id,
                        time.monotonic() - asked)
            return Booking(recording_id, program_id, url, owned=True)

    async def _request_booking(self, channel, programme, params, request: PendingBooking | None) -> int:
        program_id = str(programme.program_id)

        def answered(message: SubscriberMessage) -> bool:
            if message.command == MessageTypeIn.RECORD_PROGRAM_FAILURE:
                return True
            return (message.command in BOOKED and message.group == MessageType.RECORDING
                    and str(message.message.get('program_id')) == program_id)

        waiter = self._waiter(answered)
        asked = time.monotonic()
        logger.info('Asking the box to record %s on %s (programme %s)', programme.title, channel.name, program_id)
        await self._send_awaited(waiter, f'record {programme.title}', self.box.record_program, params)
        reply = await self._wait(waiter, BOOK_TIMEOUT)
        if reply is not None:
            if reply.command == MessageTypeIn.RECORD_PROGRAM_FAILURE:
                raise BookingFailed(f'The box refused to record {programme.title} on {channel.name} '
                                    f'({time.monotonic() - asked:.1f} s)')
            return int(reply.message['id'])
        # A tagged series can appear in the schedule without a success event.
        await asyncio.to_thread(self.box.refresh_future_recordings, BOOK_TIMEOUT)
        if request:
            match = self.pending_match(request)
            if match is None:
                raise BookingUnconfirmed(f'No matching live booking for {programme.title}')
            return match
        for recording in self.box.recordings.future.values():
            if str(recording.program_id) == program_id:
                return recording.id
        raise BookingUnconfirmed(f'The box did not confirm recording {programme.title} '
                                 f'({time.monotonic() - asked:.1f} s)')

    async def release(self, bookings: list[Booking]) -> list[Booking]:
        """Cancel and delete recordings this service made. Returns those the box has not confirmed deleting: a
        message sent while the connection is down is lost without an error, so they must be released again."""
        owned = [b for b in bookings if b.owned and b.recording_id not in self._kept and not self.gone(b.recording_id)]
        if not await self._stop_all(owned):
            return self._not_sent(owned)
        if owned:
            to_delete = [b.recording_id for b in owned]
            logger.info('Deleting recordings %s', to_delete)
            if not await asyncio.to_thread(self.box.delete_recordings, to_delete):
                return self._not_sent(owned)
            self._delete_sent.update(to_delete)
        left = await self._wait_until_gone(owned)
        done = [b.recording_id for b in owned if b not in left]
        if done:
            logger.info('Deleted recordings %s', done)
        if left:
            logger.warning('The box has not confirmed deleting recordings %s; trying again later',
                           [b.recording_id for b in left])
        for recording_id in done:
            self._stopped.pop(recording_id, None)
        return left

    async def _stop_all(self, bookings: list[Booking]) -> bool:
        """Cancel the recordings not yet stopped, and wait (briefly) for the box to say they stopped. False if a
        cancel could not be sent."""
        for booking in bookings:
            if not self.stopped_event(booking.recording_id).is_set():
                logger.info('Cancelling recording %s (programme %s)', booking.recording_id, booking.program_id)
                if not await asyncio.to_thread(self.box.cancel_recording, booking.program_id):
                    return False
        for booking in bookings:
            try:
                await asyncio.wait_for(self.stopped_event(booking.recording_id).wait(), STOP_TIMEOUT)
            except TimeoutError:
                logger.info('The box did not report recording %s stopping within %.0f s', booking.recording_id,
                            STOP_TIMEOUT)
        return True

    @staticmethod
    def _not_sent(bookings: list[Booking]) -> list[Booking]:
        logger.warning('Could not release recordings %s: the connection to Fetch is down; trying again later',
                       [b.recording_id for b in bookings])
        return bookings

    async def _wait_until_gone(self, bookings: list[Booking]) -> list[Booking]:
        deadline = time.monotonic() + DELETE_TIMEOUT
        left = [b for b in bookings if not self.gone(b.recording_id)]
        while left and time.monotonic() < deadline:
            await asyncio.sleep(0.1)
            left = [b for b in left if not self.gone(b.recording_id)]
        return left

    # ---- the user's own recordings and series (asked for through the NextPVR API) ----
    @property
    def kept(self) -> set[int]:
        return set(self._kept)

    def keep(self, recording_id: int) -> None:
        """Never release this recording: the user asked for it (live TV may have made it first)"""
        self._kept.add(int(recording_id))
        if self.on_keep:
            self.on_keep(int(recording_id))

    async def schedule(self, channel: LineupChannel, programme: Program, lead_minutes: int = DEFAULT_LEAD_MINUTES,
                       lag_minutes: int = DEFAULT_LAG_MINUTES) -> int:
        """Record a programme for the user; returns the recording id"""
        # Promote an active recording synchronously, before a player reconnect can
        # trigger idle cleanup. No schedule refresh or new DLNA lookup is needed.
        recording_id = self._existing(programme)
        if recording_id is None or not self.is_recording(recording_id):
            booking = await self.book(channel, programme, lead_minutes, lag_minutes)
            recording_id = booking.recording_id
        self.keep(recording_id)
        self.changed_at = int(time.time())
        return recording_id

    async def _stop(self, recording) -> None:
        """Cancel a scheduled or running recording and wait (briefly) for the box to confirm"""
        stopped = self.stopped_event(recording.id)
        await self._send(f'cancel {recording.name}', self.box.cancel_recording, str(recording.program_id))
        try:
            await asyncio.wait_for(stopped.wait(), STOP_TIMEOUT)
        except TimeoutError:
            logger.warning('The box did not confirm stopping recording %s', recording.id)
        self.box.recordings.future.pop(recording.id, None)

    async def remove_for_user(self, recording_id: int) -> bool:
        """
        The user's explicit delete: cancel a scheduled recording, or stop and delete a running or finished one.
        This may remove any recording on the box, including ones the user made on the box itself. NotSent if the
        connection to Fetch is down; it is then still shown, and can be tried again.
        """
        recordings = self.box.recordings
        recording = recordings.future.get(recording_id) or recordings.items.get(recording_id)
        if recording is None or recording_id in self.deleted:
            return False
        scheduled = recording_id in recordings.future and not self.is_recording(recording_id)
        if scheduled or self.is_recording(recording_id):
            logger.info('Cancelling recording %s (%s) at the user\'s request', recording_id, recording.name)
            await self._stop(recording)
        if not scheduled:
            logger.info('Deleting recording %s (%s) at the user\'s request', recording_id, recording.name)
            await self._send(f'delete {recording.name}', self.box.delete_recordings, [recording_id])
            self.deleted.add(recording_id)
            self._deleted_at[recording_id] = time.monotonic()
        self._kept.discard(recording_id)
        self.changed_at = int(time.time())
        return True

    def _series_waiter(self, series_link: str, present: bool) -> _Waiter:
        def answered(message: SubscriberMessage) -> bool:
            return message.group == MessageType.SERIES and self.has_series(series_link) == present
        return self._waiter(answered)

    def has_series(self, series_link: str) -> bool:
        return any(str(s.series_link) == str(series_link) for s in self.box.recordings.series)

    async def add_series(self, channel: LineupChannel, programme: Program, lead_minutes: int = DEFAULT_LEAD_MINUTES,
                         lag_minutes: int = DEFAULT_LAG_MINUTES, keep_episodes: int = 0) -> bool:
        """Record every episode of a programme's series on its channel (a Fetch series tag)"""
        series_link = str(programme.series_link or '')
        if not series_link:
            raise FetchError(f'{programme.title} is not part of a series')
        if self.has_series(series_link):
            return True
        waiter = self._series_waiter(series_link, present=True)
        params = RecordSeriesParameters(series_link, channel.channel_id, programme.epg_program_id,
                                        programme.program_id, lead_minutes, lag_minutes, keep_episodes)
        logger.info('Recording the series %s on %s at the user\'s request', programme.title, channel.name)
        await self._send_awaited(waiter, f'record the series {programme.title}', self.box.record_series, params)
        confirmed = await self._wait(waiter, SERIES_TIMEOUT) is not None
        await asyncio.to_thread(self.box.refresh_future_recordings, BOOK_TIMEOUT)
        self.changed_at = int(time.time())
        return confirmed

    async def cancel_series(self, series_link: str, program_id: str = '') -> bool:
        """Stop recording a series (the box also cancels its scheduled episodes)"""
        if not self.has_series(series_link):
            return False
        waiter = self._series_waiter(series_link, present=False)
        logger.info('Cancelling the series %s at the user\'s request', series_link)
        await self._send_awaited(waiter, 'cancel the series', self.box.cancel_series, program_id, series_link)
        confirmed = await self._wait(waiter, SERIES_TIMEOUT) is not None
        await asyncio.to_thread(self.box.refresh_future_recordings, BOOK_TIMEOUT)
        self.changed_at = int(time.time())
        return confirmed
