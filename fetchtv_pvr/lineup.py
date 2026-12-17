"""The channel lineup: which of the box's channel ids are offered, under which channel numbers.

The box has several ids for many channels (other transmitters and regions). ``data/channels.json`` chooses
them explicitly::

    {"channels": [{"id": "1234567"}, {"id": "2345678", "number": "7", "name": "7 Regional"}]}

``number`` and ``name`` are optional; by default they are the box's own. Without the file, every recordable,
visible TV channel is offered, one id per channel number (preferring the box's primary id, then HD).
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from collections.abc import Iterable, Mapping

from pyfetchtv.api.const.channel_type import ChannelType
from pyfetchtv.api.json_objects.channel import Channel

logger = logging.getLogger(__name__)

LOGO_SIZE = (360, 203)


@dataclass(frozen=True)
class LineupChannel:
    channel_id: str
    number: str
    name: str
    epg_id: int
    service_id: int | None
    multiplex: str | None
    logo_url: str
    hd: bool

    @classmethod
    def from_channel(cls, channel: Channel, number: str | None = None,
                     name: str | None = None) -> LineupChannel:
        return cls(channel_id=str(channel.id),
                   number=number or str(channel.number),
                   name=name or channel.name,
                   epg_id=int(channel.epg_id),
                   service_id=channel.service_id,
                   multiplex=channel.multiplex,
                   logo_url=channel.logo_url(*LOGO_SIZE),
                   hd=bool(channel.high_definition))


class LineupError(ValueError):
    pass


def load_channel_config(path: Path) -> list[dict] | None:
    """The channel entries of channels.json, or None if there is no such file"""
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as error:
        raise LineupError(f'{path} could not be read: {error}') from None
    entries = data.get('channels') if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise LineupError(f'{path} needs a "channels" list')
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get('id'), (str, int)):
            raise LineupError(f'{path}: every channel needs an "id": {entry!r}')
        for key in ('number', 'name'):
            if key in entry and not isinstance(entry[key], (str, int)):
                raise LineupError(f'{path}: "{key}" must be text: {entry!r}')
    return entries


def is_offerable(channel: Channel) -> bool:
    """A TV channel the box can record, shown in its own guide, with a channel number"""
    return (channel.channel_type == ChannelType.Television and bool(channel.is_recordable)
            and bool(channel.is_visible) and channel.number is not None)


def _preference(channel: Channel) -> tuple:
    return (not channel.is_primary, not channel.high_definition, str(channel.id))


def auto_select(channels: Iterable[Channel]) -> list[LineupChannel]:
    """One channel id per channel number: the box's primary id, then HD"""
    by_number: dict[int, list[Channel]] = {}
    for channel in channels:
        if is_offerable(channel):
            by_number.setdefault(channel.number, []).append(channel)
    return [LineupChannel.from_channel(min(candidates, key=_preference))
            for _, candidates in sorted(by_number.items())]


def from_config(channels: Mapping[str, Channel], entries: list[dict]) -> list[LineupChannel]:
    lineup: list[LineupChannel] = []
    numbers: set[str] = set()
    for entry in entries:
        channel = channels.get(str(entry['id']))
        if channel is None:
            logger.warning('Channel id %s in channels.json is not on the box; skipped', entry['id'])
            continue
        number = str(entry.get('number') or channel.number or '')
        if not number:
            logger.warning('Channel id %s has no number; give it one in channels.json', entry['id'])
            continue
        if number in numbers:
            logger.warning('Channel number %s is used twice in channels.json; id %s skipped', number, entry['id'])
            continue
        numbers.add(number)
        lineup.append(LineupChannel.from_channel(channel, number, str(entry['name']) if entry.get('name') else None))
    return lineup


def build_lineup(channels: Mapping[str, Channel], config_path: Path) -> list[LineupChannel]:
    entries = load_channel_config(config_path)
    if entries is None:
        lineup = auto_select(channels.values())
        logger.info('No %s: offering %d channels chosen automatically', config_path, len(lineup))
    else:
        lineup = from_config(channels, entries)
        logger.info('Offering %d channels from %s', len(lineup), config_path)
    return lineup
