"""MPEG transport stream helpers: packet alignment, PAT rewriting and PCR reading.

Fetch recordings carry one channel's audio and video, but their PAT still lists every service on the
multiplex. Clients that pick the first programme then find nothing, so the PAT is rewritten to list only the
channel's own service.
"""
from __future__ import annotations

import logging
from collections.abc import Iterator

PACKET_SIZE = 188
SYNC_BYTE = 0x47
PAT_PID = 0x0000
NULL_PID = 0x1FFF
PCR_MODULUS = (1 << 33) * 300  # PCR is a 33-bit 90 kHz base times 300 plus a 9-bit extension

logger = logging.getLogger(__name__)


def _crc32_table() -> list[int]:
    table = []
    for byte in range(256):
        crc = byte << 24
        for _ in range(8):
            crc = ((crc << 1) ^ 0x04C11DB7) if crc & 0x80000000 else (crc << 1)
        table.append(crc & 0xFFFFFFFF)
    return table


_CRC_TABLE = _crc32_table()


def crc32_mpeg(data: bytes) -> int:
    """The CRC-32/MPEG-2 used by PSI sections"""
    crc = 0xFFFFFFFF
    for byte in data:
        crc = ((crc << 8) & 0xFFFFFFFF) ^ _CRC_TABLE[((crc >> 24) ^ byte) & 0xFF]
    return crc


def packet_pid(packet: bytes | memoryview) -> int:
    return ((packet[1] & 0x1F) << 8) | packet[2]


def iter_packets(data: bytes | memoryview) -> Iterator[memoryview]:
    """The packets of sync-aligned data (whole packets only)"""
    view = memoryview(data)
    for pos in range(0, len(view) - PACKET_SIZE + 1, PACKET_SIZE):
        yield view[pos:pos + PACKET_SIZE]


class PacketAligner:
    """Turns arbitrary byte chunks into whole, sync-aligned transport stream packets."""

    def __init__(self):
        self._buffer = bytearray()
        self.dropped_bytes = 0

    def reset(self) -> None:
        """Forget any partial packet (when switching to another source)"""
        self._buffer.clear()

    def feed(self, data: bytes) -> bytes:
        """Add data and return the whole packets now available (possibly empty)"""
        buffer = self._buffer
        buffer.extend(data)
        out = bytearray()
        pos = 0
        while len(buffer) - pos >= PACKET_SIZE:
            follower = pos + PACKET_SIZE
            if buffer[pos] == SYNC_BYTE and (follower >= len(buffer) or buffer[follower] == SYNC_BYTE):
                out += buffer[pos:pos + PACKET_SIZE]
                pos += PACKET_SIZE
                continue
            resync = self._find_sync(buffer, pos + 1)
            if resync is None:
                break
            self.dropped_bytes += resync - pos
            pos = resync
        del buffer[:pos]
        return bytes(out)

    @staticmethod
    def _find_sync(buffer: bytearray, start: int) -> int | None:
        """The next position that starts a packet whose successor also starts with a sync byte"""
        pos = buffer.find(SYNC_BYTE, start)
        while pos != -1:
            follower = pos + PACKET_SIZE
            if follower >= len(buffer) or buffer[follower] == SYNC_BYTE:
                return pos
            pos = buffer.find(SYNC_BYTE, pos + 1)
        return None


class Pat:
    """A parsed program association table section"""

    def __init__(self, transport_stream_id: int, version: int, programs: list[tuple[int, int]]):
        self.transport_stream_id = transport_stream_id
        self.version = version
        self.programs = programs  # (program_number, pmt_pid); program 0 points at the NIT

    @classmethod
    def parse(cls, packet: bytes | memoryview) -> Pat | None:
        """The PAT carried by a single packet, or None if it is not a complete, valid PAT section"""
        if packet_pid(packet) != PAT_PID or not packet[1] & 0x40:
            return None
        payload = _payload(packet)
        if not payload:
            return None
        start = 1 + payload[0]  # skip the pointer field
        section = payload[start:]
        if len(section) < 12 or section[0] != 0x00:
            return None
        length = ((section[1] & 0x0F) << 8) | section[2]
        if 3 + length > len(section) or length < 9:
            return None
        section = bytes(section[:3 + length])
        if crc32_mpeg(section) != 0:  # the CRC over a section including its own CRC is 0
            return None
        body = section[8:-4]
        programs = [(int.from_bytes(body[i:i + 2], 'big'), int.from_bytes(body[i + 2:i + 4], 'big') & 0x1FFF)
                    for i in range(0, len(body) - 3, 4)]
        return cls(int.from_bytes(section[3:5], 'big'), (section[5] >> 1) & 0x1F, programs)

    def to_packet(self, continuity_counter: int) -> bytes:
        body = b''.join(number.to_bytes(2, 'big') + (0xE000 | pid).to_bytes(2, 'big')
                        for number, pid in self.programs)
        length = 5 + len(body) + 4
        section = bytes([0x00, 0xB0 | (length >> 8), length & 0xFF]) + self.transport_stream_id.to_bytes(2, 'big')
        section += bytes([0xC1 | (self.version << 1), 0x00, 0x00]) + body
        section += crc32_mpeg(section).to_bytes(4, 'big')
        header = bytes([SYNC_BYTE, 0x40, 0x00, 0x10 | (continuity_counter & 0x0F), 0x00])
        packet = header + section
        return packet + b'\xff' * (PACKET_SIZE - len(packet))


def _payload(packet: bytes | memoryview) -> bytes:
    control = (packet[3] >> 4) & 0x03
    if not control & 0x01:
        return b''
    start = 4
    if control & 0x02:
        start += 1 + packet[4]
    return bytes(packet[start:PACKET_SIZE]) if start < PACKET_SIZE else b''


def read_pcr(packet: bytes | memoryview) -> int | None:
    """The packet's program clock reference in 27 MHz ticks, or None if it carries none"""
    if not packet[3] & 0x20 or packet[4] == 0 or not packet[5] & 0x10:
        return None
    base = (packet[6] << 25) | (packet[7] << 17) | (packet[8] << 9) | (packet[9] << 1) | (packet[10] >> 7)
    extension = ((packet[10] & 0x01) << 8) | packet[11]
    return base * 300 + extension


def pcr_after(pcr: int, reference: int) -> bool:
    """True if pcr is later than reference, allowing for the counter wrapping (about every 26.5 hours)"""
    difference = (pcr - reference) % PCR_MODULUS
    return 0 < difference < PCR_MODULUS // 2


class PatRewriter:
    """Rewrites each PAT to list only one service, keeping every other packet unchanged."""

    def __init__(self, service_id: int | None):
        self.service_id = service_id
        self._source: bytes | None = None
        self._replacement: Pat | None = None
        self._warned = False

    def process(self, packets: bytes) -> bytes:
        if self.service_id is None:
            return packets
        out = bytearray(packets)
        for pos in range(0, len(out) - PACKET_SIZE + 1, PACKET_SIZE):
            if packet_pid(out[pos:pos + 3]) != PAT_PID:
                continue
            replacement = self._replacement_for(bytes(out[pos:pos + PACKET_SIZE]))
            if replacement is not None:
                out[pos:pos + PACKET_SIZE] = replacement.to_packet(out[pos + 3] & 0x0F)
        return bytes(out)

    def _replacement_for(self, packet: bytes) -> Pat | None:
        payload = packet[4:]
        if payload == self._source:
            return self._replacement
        pat = Pat.parse(packet)
        if pat is None:
            return self._replacement  # a damaged or continued PAT: reuse the last good one, if any
        programs = [(number, pid) for number, pid in pat.programs if number == self.service_id]
        if not programs:
            if not self._warned:
                logger.warning('Service %s is not in the PAT %s; passing the PAT on unchanged',
                               self.service_id, [number for number, _ in pat.programs])
                self._warned = True
            return None
        self._source = payload
        self._replacement = Pat(pat.transport_stream_id, pat.version, programs)
        return self._replacement


class ContinuityRestamper:
    """
    Keeps each PID's continuity counter running across a join of two recordings.

    Each recording numbers its packets independently, so after a join every PID would show a continuity error.
    From the join on, each PID's counter is offset so that it follows on from the last packet sent.
    """

    def __init__(self):
        self._last: dict[int, int] = {}
        self._offsets: dict[int, int] = {}
        self._joining = False

    def start_join(self) -> None:
        self._offsets.clear()
        self._joining = True

    def process(self, packets: bytes) -> bytes:
        out = bytearray(packets)
        for pos in range(0, len(out) - PACKET_SIZE + 1, PACKET_SIZE):
            if not out[pos + 3] & 0x10:  # no payload: the counter does not advance
                continue
            pid = packet_pid(out[pos:pos + 3])
            if pid == NULL_PID:
                continue
            counter = out[pos + 3] & 0x0F
            if self._joining and pid not in self._offsets:
                previous = self._last.get(pid)
                self._offsets[pid] = 0 if previous is None else (previous + 1 - counter) % 16
            counter = (counter + self._offsets.get(pid, 0)) % 16
            out[pos + 3] = (out[pos + 3] & 0xF0) | counter
            self._last[pid] = counter
        return bytes(out)


class PcrJoiner:
    """
    Joins the next recording of a channel onto the current one without re-timing.

    Both recordings carry the broadcaster's PCR, and the next one starts before the current one ends.
    Packets of the next recording are dropped until its PCR passes the last PCR sent from the current one.
    """

    def __init__(self):
        self.pcr_pid: int | None = None
        self.last_pcr: int | None = None
        self._joining = False

    def observe(self, packets: bytes) -> None:
        """Track the PCR of packets being sent"""
        for packet in iter_packets(packets):
            pcr = read_pcr(packet)
            if pcr is None:
                continue
            pid = packet_pid(packet)
            if self.pcr_pid is None:
                self.pcr_pid = pid
            if pid == self.pcr_pid:
                self.last_pcr = pcr

    def start_join(self) -> None:
        """The following packets come from the next recording"""
        self._joining = self.last_pcr is not None

    @property
    def joining(self) -> bool:
        return self._joining

    def filter(self, packets: bytes) -> bytes:
        """While joining, drop packets until the PCR passes the last one sent; afterwards pass everything"""
        if not self._joining:
            self.observe(packets)
            return packets
        for offset in range(0, len(packets) - PACKET_SIZE + 1, PACKET_SIZE):
            packet = packets[offset:offset + PACKET_SIZE]
            pcr = read_pcr(packet)
            if pcr is not None and packet_pid(packet) == self.pcr_pid and pcr_after(pcr, self.last_pcr):
                self._joining = False
                rest = packets[offset:]
                self.observe(rest)
                return rest
        return b''


STREAM_TYPES = {0x01: 'MPEG-1 video', 0x02: 'MPEG-2 video', 0x1B: 'H.264', 0x24: 'HEVC',
                0x03: 'MPEG-1 audio', 0x04: 'MPEG-2 audio', 0x0F: 'AAC', 0x11: 'AAC-LATM', 0x81: 'AC-3',
                0x87: 'E-AC-3'}
VIDEO_STREAM_TYPES = {0x01, 0x02, 0x1B, 0x24}


def _psi_section(packet: bytes | memoryview, table_id: int) -> bytes | None:
    """A complete PSI section that starts in this packet and fits in it, with a valid CRC"""
    if not packet[1] & 0x40:
        return None
    payload = _payload(packet)
    if not payload:
        return None
    section = payload[1 + payload[0]:]
    if len(section) < 12 or section[0] != table_id:
        return None
    length = ((section[1] & 0x0F) << 8) | section[2]
    if 3 + length > len(section):
        return None
    section = section[:3 + length]
    return section if crc32_mpeg(section) == 0 else None


def parse_pmt(packet: bytes | memoryview) -> list[tuple[int, int]] | None:
    """The (stream_type, pid) list of a PMT carried in one packet, or None if it is not one"""
    section = _psi_section(packet, 0x02)
    if section is None:
        return None
    position = 12 + (((section[10] & 0x0F) << 8) | section[11])
    streams = []
    while position + 5 <= len(section) - 4:
        stream_type = section[position]
        pid = ((section[position + 1] & 0x1F) << 8) | section[position + 2]
        streams.append((stream_type, pid))
        position += 5 + (((section[position + 3] & 0x0F) << 8) | section[position + 4])
    return streams


class StreamCheck:
    """
    Quality figures for a recording, from its packets: transport errors, continuity errors, scrambling, and
    the codecs of the service.
    """

    def __init__(self, service_id: int | None):
        self.service_id = service_id
        self.packets = 0
        self.transport_errors = 0
        self.continuity_errors = 0
        self.scrambled = 0
        self.services: list[int] = []
        self.streams: list[tuple[int, int]] = []
        self._pmt_pid: int | None = None
        self._last_counter: dict[int, int] = {}
        self._repeated: set[int] = set()

    def feed(self, packets: bytes) -> None:
        for packet in iter_packets(packets):
            self.packets += 1
            if packet[1] & 0x80:
                self.transport_errors += 1
                continue
            if packet[3] & 0xC0:
                self.scrambled += 1
            pid = packet_pid(packet)
            self._continuity(packet, pid)
            if pid == PAT_PID and not self.services:
                self._pat(packet)
            elif pid == self._pmt_pid and not self.streams:
                self.streams = parse_pmt(packet) or []

    def _pat(self, packet: memoryview) -> None:
        pat = Pat.parse(packet)
        if pat is None:
            return
        self.services = [number for number, _ in pat.programs if number]
        wanted = [pid for number, pid in pat.programs if number and number == self.service_id]
        others = [pid for number, pid in pat.programs if number]
        if wanted:
            self._pmt_pid = wanted[0]
        elif len(others) == 1:  # a single-service stream: its service id need not be known
            self._pmt_pid = others[0]

    def _continuity(self, packet: memoryview, pid: int) -> None:
        if pid == NULL_PID or not packet[3] & 0x10:
            return
        counter = packet[3] & 0x0F
        discontinuity = packet[3] & 0x20 and packet[4] and packet[5] & 0x80
        last = self._last_counter.get(pid)
        if last is not None and not discontinuity and counter != (last + 1) % 16:
            if counter == last and pid not in self._repeated:
                self._repeated.add(pid)  # one repeated packet is allowed
                return
            self.continuity_errors += 1
        self._repeated.discard(pid)
        self._last_counter[pid] = counter

    @property
    def errors(self) -> int:
        return self.transport_errors + self.continuity_errors

    @property
    def video(self) -> str | None:
        types = [stream_type for stream_type, _ in self.streams if stream_type in VIDEO_STREAM_TYPES]
        return STREAM_TYPES.get(types[0], hex(types[0])) if types else None

    @property
    def audio(self) -> list[str]:
        return [STREAM_TYPES[t] for t, _ in self.streams if t in STREAM_TYPES and t not in VIDEO_STREAM_TYPES]


DATA_STREAM_TYPES = {0x05, 0x0A, 0x0B, 0x0C, 0x0D, 0x86}  # private sections, DSM-CC, SCTE-35 cues


def random_access(packet: bytes | memoryview) -> bool:
    """True if the packet's adaptation field marks a point where decoding can start (a keyframe)"""
    return bool(packet[3] & 0x20 and packet[4] and packet[5] & 0x40)


def single_service_pmt_pid(pat: Pat) -> int | None:
    """The PMT PID of a PAT that lists exactly one service, or None"""
    pids = [pid for number, pid in pat.programs if number]
    return pids[0] if len(pids) == 1 else None


def video_pid(streams: list[tuple[int, int]]) -> int | None:
    return next((pid for stream_type, pid in streams if stream_type in VIDEO_STREAM_TYPES), None)


class DataStreamFilter:
    """
    Removes data streams (broadcasters' apps and carousels, cue tables) from a single service's PMT and drops
    their packets.

    No player uses them and ffmpeg cannot tell what they are, so before playing it reads 7 s of the stream
    looking for their codec instead of 5 s. Live streams arrive in real time: that is 2 s more before playback.
    A PAT that lists several services, or a PMT that does not fit in one packet, is left alone.
    """

    def __init__(self):
        self.pmt_pid: int | None = None
        self.dropped: set[int] = set()
        self._source: bytes | None = None
        self._replacement: bytes | None = None

    def process(self, packets: bytes) -> bytes:
        out = bytearray()
        for packet in iter_packets(packets):
            pid = packet_pid(packet)
            if pid == PAT_PID and packet[1] & 0x40:
                self._pat(packet)
            elif pid == self.pmt_pid and packet[1] & 0x40:
                out += self._pmt(bytes(packet))
                continue
            elif pid in self.dropped:
                continue
            out += packet
        return bytes(out)

    def _pat(self, packet: memoryview) -> None:
        pat = Pat.parse(packet)
        if pat is None:  # damaged: keep what the last good one said
            return
        pmt_pid = single_service_pmt_pid(pat)
        if pmt_pid != self.pmt_pid:
            self.pmt_pid = pmt_pid
            self.dropped = set()
            self._source = self._replacement = None

    def _pmt(self, packet: bytes) -> bytes:
        if packet[4:] == self._source:
            return packet[:4] + self._replacement
        replacement = self._rewrite(packet)
        if replacement is None:
            return packet
        self._source, self._replacement = packet[4:], replacement
        return packet[:4] + replacement

    def _rewrite(self, packet: bytes) -> bytes | None:
        """The packet's payload with the data streams taken out, or None to leave the packet as it is"""
        if packet[3] & 0x20 or packet[4] != 0:  # an adaptation field or a section continued from before
            return None
        section = _psi_section(packet, 0x02)
        if section is None:
            return None
        pcr_pid = ((section[8] & 0x1F) << 8) | section[9]
        position = 12 + (((section[10] & 0x0F) << 8) | section[11])
        kept, dropped = bytearray(section[8:position]), set()
        while position + 5 <= len(section) - 4:
            end = position + 5 + (((section[position + 3] & 0x0F) << 8) | section[position + 4])
            stream_type = section[position]
            pid = ((section[position + 1] & 0x1F) << 8) | section[position + 2]
            if stream_type in DATA_STREAM_TYPES and pid != pcr_pid:
                dropped.add(pid)
            else:
                kept += section[position:end]
            position = end
        self.dropped = dropped
        if not dropped:
            return packet[4:]
        length = 5 + len(kept) + 4
        rewritten = bytes([0x02, (section[1] & 0xF0) | (length >> 8), length & 0xFF]) + section[3:8] + kept
        rewritten += crc32_mpeg(rewritten).to_bytes(4, 'big')
        payload = b'\x00' + rewritten
        return payload + b'\xff' * (PACKET_SIZE - 4 - len(payload))
