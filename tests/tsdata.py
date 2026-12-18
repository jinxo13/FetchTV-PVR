"""Builders for synthetic transport stream packets used by the tests."""
from fetchtv_pvr.ts import PACKET_SIZE, SYNC_BYTE, Pat, crc32_mpeg


def packet(pid: int, payload: bytes = b'', continuity: int = 0, start: bool = False) -> bytes:
    header = bytes([SYNC_BYTE, (0x40 if start else 0) | (pid >> 8), pid & 0xFF, 0x10 | (continuity & 0x0F)])
    return (header + payload + b'\xff' * PACKET_SIZE)[:PACKET_SIZE]


def pcr_packet(pid: int, pcr: int, continuity: int = 0) -> bytes:
    """A packet whose adaptation field carries a PCR (27 MHz ticks)"""
    base, extension = divmod(pcr, 300)
    field = bytes([0x10, (base >> 25) & 0xFF, (base >> 17) & 0xFF, (base >> 9) & 0xFF, (base >> 1) & 0xFF,
                   ((base & 1) << 7) | 0x7E | (extension >> 8), extension & 0xFF])
    header = bytes([SYNC_BYTE, pid >> 8, pid & 0xFF, 0x30 | (continuity & 0x0F), len(field)])
    return (header + field + b'\xff' * PACKET_SIZE)[:PACKET_SIZE]


def pat_packet(programs, continuity: int = 0, tsid: int = 100, version: int = 3) -> bytes:
    return Pat(tsid, version, list(programs)).to_packet(continuity)


MULTIPLEX_PAT = [(0, 16), (704, 258), (709, 263), (710, 260)]


def pmt_packet(pid: int, program_number: int, streams, continuity: int = 0) -> bytes:
    """A PMT for one service: streams is a list of (stream_type, pid)"""
    body = b''.join(bytes([stream_type]) + (0xE000 | stream_pid).to_bytes(2, 'big') + b'\xf0\x00'
                    for stream_type, stream_pid in streams)
    length = 9 + len(body) + 4
    section = bytes([0x02, 0xB0 | (length >> 8), length & 0xFF]) + program_number.to_bytes(2, 'big')
    section += bytes([0xC1, 0x00, 0x00]) + (0xE000 | streams[0][1]).to_bytes(2, 'big') + b'\xf0\x00' + body
    section += crc32_mpeg(section).to_bytes(4, 'big')
    header = bytes([SYNC_BYTE, 0x40 | (pid >> 8), pid & 0xFF, 0x10 | (continuity & 0x0F), 0x00])
    return (header + section + b'\xff' * PACKET_SIZE)[:PACKET_SIZE]


def keyframe_packet(pid: int, payload: bytes = b'', continuity: int = 0) -> bytes:
    """A packet that starts a PES and whose adaptation field sets the random access indicator"""
    header = bytes([SYNC_BYTE, 0x40 | (pid >> 8), pid & 0xFF, 0x30 | (continuity & 0x0F), 1, 0x40])
    return (header + payload + b'\xff' * PACKET_SIZE)[:PACKET_SIZE]
