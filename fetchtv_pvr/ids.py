"""Small, stable numbers for Fetch's ids.

NextPVR clients read channel, programme, recording and series ids as 32-bit integers, but Fetch's are far
larger (programme ids reach about 4e10, recording ids about 1e15). Each Fetch id gets the next free number of
its kind, kept in a file so the numbers survive restarts. Entries not used for a while are dropped.
"""
from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path

logger = logging.getLogger(__name__)

KINDS = ('channel', 'event', 'recording', 'recurring')
MAX_ID = 2**31 - 1
FORGET_AFTER_SECONDS = 30 * 86400  # an id not used for 30 days is forgotten (programmes end, recordings go)


class IdMap:
    """Maps (kind, Fetch id) to a number from 1 up, and back"""

    def __init__(self, path: Path | None, clock=time.time):
        self._path = path
        self._clock = clock
        self._reset()
        self._load()

    def _reset(self) -> None:
        self._numbers: dict[str, dict[str, int]] = {kind: {} for kind in KINDS}
        self._keys: dict[str, dict[int, str]] = {kind: {} for kind in KINDS}
        self._used: dict[str, dict[str, int]] = {kind: {} for kind in KINDS}
        self._next: dict[str, int] = dict.fromkeys(KINDS, 1)
        self._dirty = False

    def number(self, kind: str, key: str) -> int:
        """The number for a Fetch id, assigning one the first time"""
        key = str(key)
        numbers = self._numbers[kind]
        number = numbers.get(key)
        today = int(self._clock()) // 86400
        if number is None:
            number = self._next[kind]
            if number > MAX_ID:
                raise OverflowError(f'No {kind} numbers left')
            self._next[kind] = number + 1
            numbers[key] = number
            self._keys[kind][number] = key
            self._dirty = True
        if self._used[kind].get(key) != today:
            self._used[kind][key] = today
            self._dirty = True
        return number

    def key(self, kind: str, number) -> str | None:
        """The Fetch id for a number, or None if the number is unknown or not a number"""
        try:
            return self._keys[kind].get(int(number))
        except (TypeError, ValueError):
            return None

    def save(self) -> None:
        """Write the map if it changed, dropping ids not used for FORGET_AFTER_SECONDS"""
        if not self._dirty or self._path is None:
            return
        self._forget_old()
        data = {'next': self._next, 'ids': {kind: {key: [number, self._used[kind].get(key, 0)]
                                                   for key, number in self._numbers[kind].items()}
                                            for kind in KINDS}}
        self._path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self._path.with_suffix('.tmp')
        temporary.write_text(json.dumps(data, separators=(',', ':')), encoding='utf-8')
        os.replace(temporary, self._path)
        self._dirty = False

    def _forget_old(self) -> None:
        oldest = (int(self._clock()) - FORGET_AFTER_SECONDS) // 86400
        for kind in KINDS:
            for key in [key for key, day in self._used[kind].items() if day < oldest]:
                number = self._numbers[kind].pop(key)
                self._keys[kind].pop(number, None)
                del self._used[kind][key]

    def _load(self) -> None:
        if self._path is None or not self._path.is_file():
            return
        try:
            data = json.loads(self._path.read_text(encoding='utf-8'))
            for kind in KINDS:
                self._next[kind] = max(1, int(data['next'].get(kind, 1)))
                for key, (number, day) in data['ids'].get(kind, {}).items():
                    self._numbers[kind][key] = int(number)
                    self._keys[kind][int(number)] = key
                    self._used[kind][key] = int(day)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            logger.warning('Ignoring unreadable %s: ids are numbered afresh', self._path)
            self._reset()
            self._dirty = True
