"""Channel scan: find which of the box's channel ids work here, choose one per channel, write channels.json.

    python -m fetchtv_pvr scan [--seconds 20] [--region "Sydney"] [--only ID,ID] [--from-results] [--dry-run]

Each id is tested with a short recording of the programme on now, which is then cancelled and deleted. The
box can list ids it cannot receive (other transmitters and regions): the box refuses to record some, and
others start but never play. The scan only tests while nothing else is recording, so busy tuners are not
mistaken for poor reception, and it never touches recordings it did not make.

Working ids are grouped by channel (by guide id, and by name with any "HD" ignored), then one id is chosen per
channel: not tagged only for other regions, then free of stream errors, then HD, then the lowest number.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

import aiohttp
from pyfetchtv.api.json_objects.channel import Channel

from fetchtv_pvr.config import ConfigError, Settings
from fetchtv_pvr.fetch import BOOK_TIMEOUT, Booking, BookingFailed, FetchError, FetchService, now_ms
from fetchtv_pvr.lineup import LineupChannel, is_offerable
from fetchtv_pvr.live import CHUNK_SIZE, PLAYABLE_TIMEOUT, LiveManager
from fetchtv_pvr.playback import BoxStream, box_range
from fetchtv_pvr.ts import PacketAligner, StreamCheck

logger = logging.getLogger(__name__)

WORKING = 'working'
REFUSED = 'refused'
NO_SIGNAL = 'no signal'
NO_DATA = 'no data'
SCRAMBLED = 'scrambled'
NO_GUIDE = 'no guide'
EXPLANATIONS = {
    REFUSED: 'the box refused to record it (not receivable here)',
    NO_SIGNAL: 'the recording started but never played (no signal)',
    NO_DATA: 'the recording played but carried almost no data (weak or no signal)',
    SCRAMBLED: 'the stream is scrambled',
    NO_GUIDE: 'no programme in the guide now, so it cannot be recorded or watched',
}
MIN_BYTES_PER_SECOND = 50_000  # far below any real channel (about 0.4 Mb/s)
MIN_REMAINING_MS = 90_000  # a programme ending sooner is not used for a test
IDLE_POLL_SECONDS = 10.0
SCHEDULE_MARGIN_MS = 3 * 60_000  # do not test when the box's own recording starts this soon
FETCH_REGION_NAMES = ('fetch tv', 'fetchtv')
NAME_ALIASES = {'nine': '9', 'seven': '7', 'ten': '10'}


@dataclass
class Result:
    channel_id: str
    number: str
    name: str
    epg_id: int
    hd: bool
    regions: list[str]
    multiplex: str | None = None
    status: str = ''
    detail: str = ''
    seconds: float = 0.0
    megabits: float = 0.0
    errors: int = 0
    video: str | None = None
    audio: list[str] = field(default_factory=list)

    @property
    def working(self) -> bool:
        return self.status == WORKING

    @property
    def modern_codec(self) -> bool:
        return self.video in ('H.264', 'HEVC')

    def label(self) -> str:
        return f'{self.name} ({self.channel_id}, no. {self.number})'


def result_for(channel: Channel, region_names: dict[int, str]) -> Result:
    regions = [region_names.get(int(r), str(r)) for r in (channel.regions or [])]
    return Result(str(channel.id), str(channel.number), channel.name, int(channel.epg_id or 0),
                  bool(channel.high_definition), regions, channel.multiplex)


# ---- testing ----
class Scanner:
    """Tests channel ids one at a time with short recordings"""

    def __init__(self, fetch: FetchService, manager: LiveManager, seconds: float,
                 say: Callable[[str], None] | None = None):
        self.fetch = fetch
        self.manager = manager  # tracks the test recordings, so a crash does not leave them on the box
        self.seconds = seconds
        self.say = say or print
        self._made: set[int] = set()

    # -- waiting for the box to be idle --
    def busy_reason(self) -> str | None:
        """Why a test should wait: another recording is running or about to start"""
        recordings = self.fetch.box.recordings
        active = [i for i in recordings.active if int(i) not in self._made]
        if active:
            return f'{len(active)} recording(s) in progress'
        soon = now_ms() + self.seconds * 1000 + SCHEDULE_MARGIN_MS
        starting = [r for r in recordings.future.values()
                    if r.id not in self._made and r.record_start and now_ms() - 60_000 < r.record_start < soon]
        if starting:
            return f'a scheduled recording starts soon ({starting[0].name})'
        return None

    async def wait_until_idle(self) -> None:
        reported = None
        while True:
            await asyncio.to_thread(self.fetch.box.refresh_future_recordings, BOOK_TIMEOUT)
            reason = self.busy_reason()
            if reason is None:
                return
            if reason != reported:
                self.say(f'  waiting: {reason}')
                reported = reason
            await asyncio.sleep(IDLE_POLL_SECONDS)

    # -- one test --
    async def _programme(self, epg_id: int):
        guide = self.fetch.guide()
        if guide is None:
            return None
        programme = guide.at(epg_id, now_ms())
        if programme is not None and programme.end - now_ms() < MIN_REMAINING_MS:
            following = guide.after(epg_id, programme)
            if following is None:
                return None
            await asyncio.sleep(max(0.0, (following.start - now_ms()) / 1000 + 2))
            programme = following
        return programme

    async def test(self, channel: Channel, result: Result) -> Result:
        programme = await self._programme(result.epg_id)
        if programme is None:
            result.status = NO_GUIDE
            return result
        try:
            booking = await self.fetch.book(LineupChannel.from_channel(channel), programme)
        except BookingFailed as error:
            result.status, result.detail = REFUSED, str(error)
            return result
        if booking.owned:
            self._made.add(booking.recording_id)
        self.manager.track(booking)
        try:
            await self._read(booking, channel.service_id, result)
        finally:
            await self.fetch.release([booking])
            self.manager.untrack(booking)
        return result

    async def _wait_playable(self, url: str) -> bool:
        deadline = time.monotonic() + PLAYABLE_TIMEOUT
        while time.monotonic() < deadline:
            try:
                # GET, as for live TV (the box's DLNA server is not known to answer HEAD); no body is read
                async with self.manager.http.get(url, timeout=aiohttp.ClientTimeout(total=10)) as response:
                    if response.status != 404:
                        return True
            except (TimeoutError, aiohttp.ClientError) as error:
                logger.debug('Waiting for %s: %s', url, error)
            await asyncio.sleep(1)
        return False

    async def _read(self, booking: Booking, service_id: int | None, result: Result) -> None:
        if not await self._wait_playable(booking.url):
            result.status = NO_SIGNAL
            return
        check, aligner = StreamCheck(service_id), PacketAligner()
        received, started = 0, time.monotonic()
        while (elapsed := time.monotonic() - started) < self.seconds:
            headers, _ = box_range(received)
            stream = BoxStream()
            timeout = aiohttp.ClientTimeout(total=self.seconds - elapsed + 5, sock_connect=10)
            try:
                async with self.manager.http.get(booking.url, headers=headers, timeout=timeout) as response:
                    while time.monotonic() - started < self.seconds:
                        chunk = await response.content.read(CHUNK_SIZE)
                        if not chunk:
                            break
                        chunk = stream.feed(chunk)
                        received += len(chunk)
                        check.feed(aligner.feed(chunk))
            except (TimeoutError, aiohttp.ClientError) as error:
                logger.debug('Reading %s at %d: %s', booking.url, received, error)
            await asyncio.sleep(0.5)  # the end of the file so far: let it grow
        _judge(result, check, received, time.monotonic() - started)


def _judge(result: Result, check: StreamCheck, received: int, seconds: float) -> None:
    result.seconds = round(seconds, 1)
    result.megabits = round(received * 8 / seconds / 1e6, 2) if seconds else 0.0
    result.errors = check.errors
    result.video, result.audio = check.video, check.audio
    if received < MIN_BYTES_PER_SECOND * seconds or not check.packets:
        result.status = NO_DATA
    elif check.scrambled > check.packets // 2:
        result.status = SCRAMBLED
    else:
        result.status = WORKING
        result.detail = (f'{check.transport_errors} transport and {check.continuity_errors} continuity errors'
                         if check.errors else 'clean')


# ---- choosing ----
def name_key(name: str) -> str:
    """Names that differ only in case, punctuation or an "HD" suffix are the same channel"""
    key = re.sub(r'[^a-z0-9]', '', name.lower())
    if key.endswith('hd') and len(key) > 2:
        key = key[:-2]
    return NAME_ALIASES.get(key, key)


def group(results: Iterable[Result]) -> list[list[Result]]:
    """Ids of the same channel: sharing a guide id, or a name"""
    results = list(results)
    parent = list(range(len(results)))

    def root(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    first_of: dict[tuple, int] = {}
    for index, result in enumerate(results):
        keys = [('name', name_key(result.name))] + ([('epg', result.epg_id)] if result.epg_id else [])
        for key in keys:
            if key in first_of:
                parent[root(index)] = root(first_of[key])
            else:
                first_of[key] = index
    groups: dict[int, list[Result]] = {}
    for index, result in enumerate(results):
        groups.setdefault(root(index), []).append(result)
    return list(groups.values())


def is_fetch_region(name: str) -> bool:
    return name.lower() in FETCH_REGION_NAMES or name.lower().startswith(FETCH_REGION_NAMES)


def region_votes(results: Iterable[Result]) -> list[tuple[str, int]]:
    """How many working ids each region tags, most first"""
    votes = Counter(region for r in results if r.working for region in r.regions if not is_fetch_region(region))
    return votes.most_common()


def infer_region(results: Iterable[Result]) -> str | None:
    """The region most working ids are tagged with"""
    votes = region_votes(results)
    return votes[0][0] if votes else None


def region_note(results: list[Result], region: str | None, region_given: bool) -> str:
    if region_given:
        return 'as given'
    votes = region_votes(results)
    tied = [name for name, count in votes[1:] if count == votes[0][1]] if votes else []
    if tied:
        return f'uncertain: tied with {", ".join(tied)}; use --region to choose'
    return 'from the channels region tags' if region else 'no region tags; use --region to choose'


def resolve_region(wanted: str, region_names: Iterable[str]) -> str:
    """A region name as given (e.g. 'sydney' or 'Sydney NSW') to Fetch's name; ConfigError if unknown"""
    names = sorted(set(region_names))
    exact = [n for n in names if n.lower() == wanted.strip().lower()]
    matches = exact or [n for n in names if n.lower().startswith(wanted.strip().lower() + ' ')]
    if len(matches) == 1:
        return matches[0]
    if matches:
        raise ConfigError(f'Region {wanted!r} is ambiguous; use one of: ' + ', '.join(matches))
    raise ConfigError(f'Unknown region {wanted!r}. Regions: ' + ', '.join(n for n in names if not is_fetch_region(n)))


def _elsewhere(result: Result, region: str | None) -> bool:
    """Tagged only for other regions (untagged ids are not penalised: some working ids have no tags)"""
    tags = [r for r in result.regions if not is_fetch_region(r)]
    return bool(region and tags and region not in tags)


def _number_order(number: str) -> tuple:
    return (0, float(number)) if re.fullmatch(r'\d+(\.\d+)?', number) else (1, 0.0)


def preference(result: Result, region: str | None) -> tuple:
    # The box's HD flag, not the codec: some SD channels are H.264 too
    return (_elsewhere(result, region), result.errors > 0, not result.hd, not result.modern_codec,
            _number_order(result.number), result.channel_id)


@dataclass
class Choice:
    chosen: Result
    alternatives: list[Result]  # other working ids of the channel, best first


def choose(results: Iterable[Result], region: str | None) -> list[Choice]:
    choices = []
    for members in group(r for r in results if r.working):
        ranked = sorted(members, key=lambda r: preference(r, region))
        choices.append(Choice(ranked[0], ranked[1:]))
    return sorted(choices, key=lambda c: _number_order(c.chosen.number))


# ---- output ----
def channels_document(choices: list[Choice]) -> dict:
    return {'channels': [{'id': c.chosen.channel_id, 'note': c.chosen.name} for c in choices]}


def explain(result: Result, received_multiplexes: set[str]) -> str:
    text = EXPLANATIONS.get(result.status, result.status)
    if result.status in (NO_SIGNAL, NO_DATA) and result.multiplex in received_multiplexes:
        text += '; its multiplex is received, so this service sent nothing: off air, or listed wrongly by the box'
    return text


def report(results: list[Result], choices: list[Choice], region: str | None, region_given: bool) -> str:
    counts = Counter(r.status for r in results)
    lines = [f'Region: {region or "unknown"} ({region_note(results, region, region_given)})',
             f'Tested {len(results)} channel ids: ' + ', '.join(f'{n} {s}' for s, n in counts.most_common()), '',
             f'Chosen channels ({len(choices)}):',
             f'  {"No.":>5}  {"Name":<22} {"Id":<11} {"Video":<13} {"Mb/s":>5}  Stream  Other working ids']
    for choice in choices:
        chosen = choice.chosen
        others = ', '.join(f'{r.channel_id} {r.name} (no. {r.number})' for r in choice.alternatives) or '-'
        lines.append(f'  {chosen.number:>5}  {chosen.name[:22]:<22} {chosen.channel_id:<11} '
                     f'{(chosen.video or "?"):<13} {chosen.megabits:>5.1f}  '
                     f'{"clean" if not chosen.errors else str(chosen.errors) + " err":<6}  {others}')
    failed = [r for r in results if not r.working]
    if failed:
        received = {r.multiplex for r in results if r.working and r.multiplex}
        lines += ['', f'Not used ({len(failed)}):']
        lines += [f'  {r.number:>5}  {r.name[:22]:<22} {r.channel_id:<11} {explain(r, received)}'
                  for r in sorted(failed, key=lambda r: _number_order(r.number))]
    return '\n'.join(lines) + '\n'


def write_channels(path: Path, document: dict) -> Path | None:
    """Write channels.json, keeping any existing file as a dated backup (returned)"""
    backup = None
    if path.exists():
        backup = path.with_name(f'{path.name}.{datetime.now():%Y%m%d-%H%M%S}.bak')
        path.replace(backup)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document, indent=1) + '\n', encoding='utf-8')
    return backup


def save_results(path: Path, results: list[Result], complete: bool, regions: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {'time': datetime.now().isoformat(timespec='seconds'), 'complete': complete, 'regions': regions,
            'results': [asdict(r) for r in results]}
    path.write_text(json.dumps(data, indent=1) + '\n', encoding='utf-8')


def load_results(path: Path) -> tuple[list[Result], list[str]]:
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        return [Result(**r) for r in data['results']], list(data.get('regions', []))
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise ConfigError(f'{path} cannot be used: {error}') from None


# ---- running ----
def candidates(box_channels: dict[str, Channel], only: set[str] | None) -> list[Channel]:
    chosen = [c for c in box_channels.values() if (str(c.id) in only if only else is_offerable(c))]
    return sorted(chosen, key=lambda c: (_number_order(str(c.number)), str(c.id)))


async def run_tests(settings: Settings, seconds: float, only: set[str] | None, results_path: Path,
                    fetch: FetchService | None = None, say: Callable[[str], None] | None = None
                    ) -> tuple[list[Result], list[str]]:
    fetch = fetch or FetchService(settings)
    say = say or print
    await fetch.start()
    # Its own state file: the server's state file lists the server's live recordings
    manager = LiveManager(fetch, 1, 0, settings.data_dir / 'scan-state.json')
    results: list[Result] = []
    region_names = fetch.region_names()
    complete = False
    try:
        await manager.open()  # also removes test recordings left by an interrupted scan
        scanner = Scanner(fetch, manager, seconds, say)
        channels = candidates(fetch.box.dvb_channels, only)
        say(f'Testing {len(channels)} channel ids, about {len(channels) * (seconds + 20) / 60:.0f} minutes. '
            'Ctrl-C stops and cleans up.')
        for index, channel in enumerate(channels, 1):
            result = result_for(channel, region_names)
            await scanner.wait_until_idle()
            await scanner.test(channel, result)
            results.append(result)
            say(f'[{index}/{len(channels)}] {result.label()}: {result.status}'
                + (f', {result.video or "?"} {result.megabits} Mb/s, {result.detail}' if result.working else ''))
        complete = True
    finally:
        save_results(results_path, results, complete, sorted(set(region_names.values())))
        await manager.close()
        await fetch.close()
    return results, sorted(set(region_names.values()))


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog='python -m fetchtv_pvr scan', description=__doc__.split('\n\n')[0])
    parser.add_argument('--seconds', type=float, default=20, help='length of each test recording (default 20)')
    parser.add_argument('--region', help='your region, e.g. "Sydney" (default: worked out from the channels)')
    parser.add_argument('--only', help='test only these channel ids (comma separated)')
    parser.add_argument('--from-results', action='store_true',
                        help='choose again from the last scan results instead of testing (e.g. with --region)')
    parser.add_argument('--dry-run', action='store_true', help='report only; do not write channels.json')
    args = parser.parse_args(argv)
    if args.seconds < 5:
        parser.error('--seconds must be at least 5')
    return args


def finish(settings: Settings, args: argparse.Namespace, results: list[Result], region_names: list[str],
           say: Callable[[str], None] | None = None) -> int:
    say = say or print
    region = resolve_region(args.region, region_names) if args.region else infer_region(results)
    choices = choose(results, region)
    text = report(results, choices, region, bool(args.region))
    say(text)
    (settings.data_dir / 'scan-report.txt').write_text(text, encoding='utf-8')
    if not choices:
        say('No working channels were found, so channels.json was not changed.')
        return 1
    if args.dry_run or args.only:
        say('channels.json was not changed (' + ('--dry-run' if args.dry_run else '--only tests a few ids') + ').')
        return 0
    backup = write_channels(settings.channels_file, channels_document(choices))
    say(f'Wrote {settings.channels_file}' + (f' (the old one is {backup.name})' if backup else '')
        + '. Edit it to add, drop or renumber channels, then restart the server.')
    return 0


def main(argv: list[str] | None = None, fetch: FetchService | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        settings = Settings.from_env()
    except ConfigError as error:
        print(f'Configuration error: {error}', file=sys.stderr)
        return 2
    logging.basicConfig(level=settings.log_level, format='%(asctime)s %(levelname)s %(name)s: %(message)s')
    logging.getLogger('pyfetchtv').setLevel(max(logging.WARNING, logging.getLogger().level))
    results_path = settings.data_dir / 'scan-results.json'
    only = {i.strip() for i in args.only.split(',') if i.strip()} if args.only else None
    try:
        if args.from_results:
            results, region_names = load_results(results_path)
        else:
            results, region_names = asyncio.run(run_tests(settings, args.seconds, only, results_path, fetch))
        return finish(settings, args, results, region_names)
    except KeyboardInterrupt:
        print(f'Stopped. Results so far are in {results_path}; test recordings were removed.', file=sys.stderr)
        return 130
    except (ConfigError, FetchError) as error:
        print(f'Error: {error}', file=sys.stderr)
        return 1
