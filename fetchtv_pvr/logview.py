"""Reads the end of the log file for the web page: entries, their level and what kind of event each one is."""
import re
from dataclasses import dataclass
from pathlib import Path

READ_BYTES = 2 * 1024 * 1024  # how much of the end of the log file to read
LEVELS = ('DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL')
_START = re.compile(r'^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+ ([A-Z]+) ([\w.]+): (.*)$')

# What kind of event an entry is: the first rule whose logger prefix and message pattern both match
KINDS = {
    'recordings': 'Bookings, cancels and deletes',
    'box': "The box's reports",
    'connection': 'Connection to Fetch',
    'live': 'Live TV and viewers',
    'nextpvr': 'NextPVR calls',
    'artwork': 'Artwork (TMDB)',
    'other': 'Everything else',
}
_CONNECTION = re.compile(r'connect|socket|login|send message|ping|device id|guide loaded', re.I)
_BOOKING = re.compile(r"^(Asking the box to record|Recording .+ on .+ \(recording|Cancelling|Deleting|Deleted|Reusing"
                      r"|Box confirms deleting|Using the existing recording|Removing \d+ recordings"
                      r"|Recording the series|Could not release"
                      r"|The box (took|has not confirmed|did not confirm))")
_RULES = (
    ('connection', 'websocket', None),
    ('connection', 'pyfetchtv', _CONNECTION),
    ('box', 'pyfetchtv', None),
    ('box', 'fetchtv_pvr.fetch', re.compile(r'^(Box (reports|is recording)|The box did not report)')),
    ('recordings', 'fetchtv_pvr.', _BOOKING),
    ('connection', 'fetchtv_pvr.fetch', _CONNECTION),
    ('nextpvr', 'fetchtv_pvr.nextpvr', None),
    ('live', 'fetchtv_pvr.live', None),
    ('live', 'fetchtv_pvr.web', re.compile(r'^(Viewer|Stopping live TV|Cannot start)')),
    ('live', 'fetchtv_pvr.playback', None),
    ('live', 'fetchtv_pvr.ts', None),
    ('artwork', 'fetchtv_pvr.artwork', None),
)


@dataclass(frozen=True)
class Entry:
    time: str
    level: str
    logger: str
    message: str  # with any following lines, such as a traceback

    @property
    def kind(self) -> str:
        for kind, prefix, pattern in _RULES:
            if self.logger.startswith(prefix) and (pattern is None or pattern.search(self.message)):
                return kind
        return 'other'

    def at_least(self, level: str) -> bool:
        rank = LEVELS.index(self.level) if self.level in LEVELS else 0
        return rank >= LEVELS.index(level)


def entries(path: Path, read_bytes: int = READ_BYTES) -> list[Entry]:
    """The entries at the end of the log file, oldest first; none if there is no file"""
    try:
        with path.open('rb') as file:
            size = file.seek(0, 2)
            file.seek(max(0, size - read_bytes))
            text = file.read().decode('utf-8', errors='replace')
    except FileNotFoundError:
        return []
    lines = text.splitlines()
    if read_bytes < size and lines:
        lines = lines[1:]  # the first line was probably cut
    result: list[Entry] = []
    for line in lines:
        start = _START.match(line)
        if start:
            result.append(Entry(*start.groups()))
        elif result:
            last = result[-1]
            result[-1] = Entry(last.time, last.level, last.logger, f'{last.message}\n{line}')
    return result


def chosen(found: list[Entry], level: str = 'DEBUG', kind: str = '', text: str = '', limit: int = 500) -> list[Entry]:
    """The newest `limit` entries at or above `level`, of one kind if given, holding `text` if given; newest first"""
    text = text.casefold()
    picked = [entry for entry in found if entry.at_least(level) and (not kind or entry.kind == kind)
              and (not text or text in entry.message.casefold() or text in entry.logger.casefold())]
    return picked[::-1][:limit]
