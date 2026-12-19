"""Fetch's programme guide, indexed by guide channel, and its XMLTV form."""
from __future__ import annotations

import bisect
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, tzinfo, UTC
from collections.abc import Callable, Iterable, Mapping

from pyfetchtv.api.json_objects.epg import Program

from fetchtv_pvr.lineup import LineupChannel

# Fetch's rating values, in increasing order. Inferred from their frequencies across the guide:
# 0 is unclassified (news, sport, current affairs).
RATINGS = {20: 'G', 40: 'PG', 60: 'M', 65: 'MA15+', 70: 'AV15+', 80: 'R18+'}
XMLTV_TIME = '%Y%m%d%H%M%S %z'


class Guide:
    """The programmes of each guide channel, sorted by start time (times in milliseconds since the epoch)"""

    def __init__(self, epg: Mapping):
        self.source = epg
        fields = epg.get('__meta__', {}).get('program_fields') or None
        synopses = epg.get('synopses') or {}
        self._programmes: dict[str, list[Program]] = {}
        self._starts: dict[str, list[int]] = {}
        for epg_id, rows in (epg.get('channels') or {}).items():
            programmes = sorted((Program(row, synopses, fields) for row in rows), key=lambda p: p.start)
            self._programmes[str(epg_id)] = programmes
            self._starts[str(epg_id)] = [p.start for p in programmes]

    def __len__(self) -> int:
        return sum(len(programmes) for programmes in self._programmes.values())

    def all(self) -> Iterable[Program]:
        """Every programme of every guide channel"""
        for programmes in self._programmes.values():
            yield from programmes

    def programmes(self, epg_id) -> list[Program]:
        return self._programmes.get(str(epg_id), [])

    def at(self, epg_id, when_ms: int) -> Program | None:
        """The programme on at a time"""
        starts = self._starts.get(str(epg_id), [])
        index = bisect.bisect_right(starts, when_ms) - 1
        if index < 0:
            return None
        programme = self._programmes[str(epg_id)][index]
        return programme if programme.start <= when_ms < programme.end else None

    def after(self, epg_id, programme: Program) -> Program | None:
        """The programme that follows one (starting at or after its end)"""
        starts = self._starts.get(str(epg_id), [])
        index = bisect.bisect_left(starts, programme.end)
        programmes = self._programmes.get(str(epg_id), [])
        return programmes[index] if index < len(programmes) else None


def _number(value) -> int | None:
    """A series or episode number from the guide ('' or text when unknown)"""
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and re.fullmatch(r'\d{1,5}', value.strip()):
        number = int(value)
        return number if number > 0 else None
    return None


def _text(parent: ET.Element, tag: str, value, **attributes) -> None:
    if value not in (None, ''):
        element = ET.SubElement(parent, tag, attributes)
        element.text = str(value)


def _time(milliseconds: int, zone: tzinfo) -> str:
    return datetime.fromtimestamp(milliseconds / 1000, UTC).astimezone(zone).strftime(XMLTV_TIME)


@dataclass(frozen=True)
class Extras:
    """More about a programme than the guide has (from TMDB): read by Jellyfin's XMLTV listings"""
    genres: tuple[str, ...] = ()  # categories after the guide's own ('Movie' files it under movies)
    year: int | None = None  # <date>: Jellyfin's production year
    overview: str = ''  # the description when the guide has none
    backdrop: str | None = None  # the address of a wide picture


def _episode_numbers(element: ET.Element, season: int | None, episode: int | None) -> None:
    if season or episode:
        xmltv_ns = f"{season - 1 if season else ''}.{episode - 1 if episode else ''}."
        _text(element, 'episode-num', xmltv_ns, system='xmltv_ns')
        onscreen = (f'S{season:02d}' if season else '') + (f'E{episode:02d}' if episode else '')
        _text(element, 'episode-num', onscreen, system='onscreen')


def _programme(tv: ET.Element, channel: LineupChannel, programme: Program, zone: tzinfo, icon=None,
               extras: Extras | None = None) -> None:
    extras = extras or Extras()
    element = ET.SubElement(tv, 'programme', {'start': _time(programme.start, zone),
                                              'stop': _time(programme.end, zone),
                                              'channel': channel.number})
    _text(element, 'title', programme.title, lang='en')
    _text(element, 'sub-title', programme.episode_title, lang='en')
    _text(element, 'desc', programme.synopsis or extras.overview, lang='en')
    _text(element, 'date', extras.year)
    seen = set()
    for genre in (programme.genre, *extras.genres):
        if genre and genre.casefold() not in seen:
            seen.add(genre.casefold())
            _text(element, 'category', genre, lang='en')
    _episode_numbers(element, _number(programme.series_no), _number(programme.episode_no))
    if programme.program_crid:
        _text(element, 'episode-num', programme.program_crid, system='crid')
    picture = icon(programme) if icon is not None else None
    if picture:
        ET.SubElement(element, 'icon', {'src': picture})
    rating = RATINGS.get(programme.rating) if isinstance(programme.rating, int) else None
    if rating:
        rating_element = ET.SubElement(element, 'rating', {'system': 'ACMA'})
        _text(rating_element, 'value', rating)
    _text(element, 'image', extras.backdrop, type='backdrop', orient='L')


def to_xmltv(lineup: Iterable[LineupChannel], guide: Guide, zone: tzinfo, since_ms: int = 0,
             icon: Callable[[Program], str | None] | None = None,
             extras: Callable[[Program], Extras | None] | None = None) -> bytes:
    """An XMLTV document for the lineup. Channel ids are the lineup's channel numbers (its GuideNumber).
    icon gives a programme's picture address, if any, and extras what else is known about it."""
    lineup = list(lineup)
    tv = ET.Element('tv', {'generator-info-name': 'FetchTV-PVR', 'source-info-name': 'Fetch TV'})
    for channel in lineup:
        element = ET.SubElement(tv, 'channel', {'id': channel.number})
        _text(element, 'display-name', channel.name, lang='en')
        _text(element, 'display-name', channel.number)
        if channel.logo_url:
            ET.SubElement(element, 'icon', {'src': channel.logo_url})
    for channel in lineup:
        for programme in guide.programmes(channel.epg_id):
            if programme.end > since_ms:
                _programme(tv, channel, programme, zone, icon, extras(programme) if extras is not None else None)
    ET.indent(tv, space=' ')
    return b'<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE tv SYSTEM "xmltv.dtd">\n' + ET.tostring(tv, 'utf-8')
