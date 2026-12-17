#!/usr/bin/env python3
"""
FetchTV headless-PVR feasibility probe.

Gathers the facts needed to decide whether a Docker app can act as a PVR backend
(guide, timers, series, recordings, pseudo-live TV and timeshift) on top of a
stock FetchTV box, using pyfetchtv for control and the box's DLNA server for media.

Tests
  Read-only (safe):
    info        box hardware, tuners, storage, DLNA address, websocket round trip
    channels    channel list, ids, recordable flags, logos
    epg         guide fields, days ahead, gaps/overlaps, metadata completeness
    upnp        DLNA tree (every container, not just Recordings), protocolInfo flags
    playback    finished recording: headers, Range/seek support, throughput, TS contents
  Change things on the box (need --yes; everything created is cancelled/deleted):
    timers      schedule + cancel a future programme; add + cancel a series tag
    live        record the programme on now and stream it while recording:
                start-up delay, live lag, pause/backpressure, Range on a growing
                file, two viewers at once, cleanup
    tuners      start recordings on several channels until the box refuses
    scan        record ~20 s from each duplicate channel id: reception errors, codec, bitrate,
                and a suggested id per channel name
    boundary    record the current and next programme on one channel and measure
                the overlap/gap at the change-over (long running)
    cleanup     cancel/delete anything a previous run left behind

  safe = info channels epg upnp playback

It never uses play_channel/record_channel or remote keys, so the TV picture on the
box is not changed.

Usage examples (credentials from ACTIVATION_CODE / PIN in the environment or .env):
  python fetchtv_pvr_probe.py safe
  python fetchtv_pvr_probe.py live --channel "ABC TV" --yes
  python fetchtv_pvr_probe.py tuners --channels "ABC TV,ABC Kids,SBS,Seven,Nine,10" --yes
  python fetchtv_pvr_probe.py boundary --channel "SBS" --max-wait 40 --yes
  python fetchtv_pvr_probe.py cleanup --yes

Each run appends its results to the JSON report (default probe_report.json).
Requires Python 3.12+, pyfetchtv >= 0.6.0 and requests.
"""
import argparse
import datetime as dt
import json
import logging
import os
import queue
import re
import signal
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlparse, urlunparse
from xml.etree import ElementTree

import requests

from pyfetchtv.api.fetchtv import FetchTV
from pyfetchtv.api.fetchtv_box_interface import RecordProgramParameters, RecordSeriesParameters
from pyfetchtv.api.const.message_types import MessageTypeIn
from pyfetchtv.api.json_objects.epg import Program

UTC = dt.timezone.utc
TS = 188
STATE_FILE = Path("probe_state.json")
IN_PROGRESS_LENGTH = 4398046510080  # content-length the box reports for a recording in progress

log = logging.getLogger("probe")


# ----------------------------------------------------------------------------------------------
# Output helpers
# ----------------------------------------------------------------------------------------------

def now_utc():
    return dt.datetime.now(UTC)


def ms_to_local(ms):
    return dt.datetime.fromtimestamp(ms / 1000).strftime("%a %H:%M")


def say(msg=""):
    print(msg, flush=True)


def heading(title):
    say()
    say("=" * 78)
    say(title)
    say("=" * 78)


def result_line(name, ok, detail=""):
    mark = {True: "PASS", False: "FAIL", None: "INFO"}[ok]
    say(f"  [{mark}] {name}" + (f": {detail}" if detail else ""))


def load_dotenv():
    for path in (Path(".env"), Path(__file__).with_name(".env")):
        if path.is_file():
            for line in path.read_text().splitlines():
                m = re.match(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)\s*$", line)
                if m and m.group(1) not in os.environ:
                    os.environ[m.group(1)] = m.group(2).strip().strip('"').strip("'")


# ----------------------------------------------------------------------------------------------
# MPEG-TS analysis (incremental): PAT/PMT, PCR, keyframes, TDT/TOT broadcast clock, scrambling
# ----------------------------------------------------------------------------------------------

STREAM_TYPES = {
    0x01: "MPEG-1 video", 0x02: "MPEG-2 video", 0x03: "MPEG-1 audio", 0x04: "MPEG-2 audio",
    0x06: "private (AC-3/subs/teletext)", 0x0F: "AAC", 0x11: "AAC-LATM", 0x1B: "H.264",
    0x24: "HEVC", 0x81: "AC-3", 0x87: "E-AC-3", 0x05: "private sections", 0x0B: "DSM-CC",
}
VIDEO_TYPES = {0x01, 0x02, 0x1B, 0x24}


def mjd_bcd_to_datetime(b):
    mjd = (b[0] << 8) | b[1]

    def bcd(x):
        return (x >> 4) * 10 + (x & 0x0F)
    try:
        return (dt.datetime(1858, 11, 17, tzinfo=UTC) + dt.timedelta(days=mjd)).replace(
            hour=bcd(b[2]), minute=bcd(b[3]), second=bcd(b[4]))
    except ValueError:
        return None


class TsAnalyzer:
    def __init__(self):
        self.buf = b""
        self.packets = 0
        self.bytes = 0
        self.sync_losses = 0
        self.programs = {}          # program_number -> pmt_pid
        self.streams = {}           # pmt_pid -> {pid: stream_type}
        self.pcr_pid = None
        self.first_pcr = None
        self.last_pcr = None
        self.pcr_wraps_or_jumps = 0
        self.discontinuity_flags = 0
        self.keyframes = 0
        self.first_keyframe_offset = None
        self.scrambled = 0
        self.first_tdt = None
        self.last_tdt = None
        self.last_tdt_at = None     # local wall clock when last TDT arrived
        self.pid_counts = {}
        self.tei = 0                # transport_error_indicator set by the demodulator (bad reception)
        self.cc_errors = 0          # continuity counter gaps (lost packets)
        self._cc = {}

    # Feed raw bytes as they arrive
    def feed(self, data):
        self.buf += data
        i = 0
        n = len(self.buf)
        while n - i >= TS:
            if self.buf[i] != 0x47:
                self.sync_losses += 1
                j = self.buf.find(b"\x47", i + 1)
                if j < 0:
                    i = n
                    break
                i = j
                continue
            self._packet(self.buf[i:i + TS])
            i += TS
        self.buf = self.buf[i:]

    def _packet(self, p):
        offset = self.bytes
        self.bytes += TS
        self.packets += 1
        pid = ((p[1] & 0x1F) << 8) | p[2]
        self.pid_counts[pid] = self.pid_counts.get(pid, 0) + 1
        pusi = bool(p[1] & 0x40)
        if p[1] & 0x80:
            self.tei += 1
        if p[3] & 0xC0:
            self.scrambled += 1
        afc = (p[3] >> 4) & 0x3
        if pid != 0x1FFF and afc & 0x1:
            cc = p[3] & 0x0F
            last = self._cc.get(pid)
            disc = bool(afc & 0x2 and p[4] > 0 and p[5] & 0x80)
            if last is not None and not disc and cc != last and cc != (last + 1) % 16:
                self.cc_errors += 1
            self._cc[pid] = cc
        pos = 4
        if afc & 0x2:
            af_len = p[4]
            if af_len > 0:
                flags = p[5]
                if flags & 0x80:
                    self.discontinuity_flags += 1
                if flags & 0x40 and self._is_video_pid(pid):
                    self.keyframes += 1
                    if self.first_keyframe_offset is None:
                        self.first_keyframe_offset = offset
                if flags & 0x10 and af_len >= 7:
                    base = (p[6] << 25) | (p[7] << 17) | (p[8] << 9) | (p[9] << 1) | (p[10] >> 7)
                    ext = ((p[10] & 1) << 8) | p[11]
                    pcr = (base * 300 + ext) / 27_000_000
                    if self.pcr_pid is None:
                        self.pcr_pid = pid
                    if pid == self.pcr_pid:
                        if self.last_pcr is not None and not (0 <= pcr - self.last_pcr < 1.0):
                            self.pcr_wraps_or_jumps += 1
                        if self.first_pcr is None:
                            self.first_pcr = pcr
                        self.last_pcr = pcr
            pos = 5 + af_len
        if not (afc & 0x1) or pos >= TS:
            return
        payload = p[pos:]
        if pid == 0 and pusi:
            self._pat(payload)
        elif pid in self.programs.values() and pusi:
            self._pmt(pid, payload)
        elif pid == 0x14 and pusi:
            self._tdt(payload)

    def _is_video_pid(self, pid):
        return any(pid in s and s[pid] in VIDEO_TYPES for s in self.streams.values())

    @staticmethod
    def _section(payload):
        ptr = payload[0]
        sec = payload[1 + ptr:]
        if len(sec) < 3:
            return None
        length = ((sec[1] & 0x0F) << 8) | sec[2]
        return sec[:3 + length]

    def _pat(self, payload):
        sec = self._section(payload)
        if not sec or sec[0] != 0x00 or len(sec) < 12:
            return
        body = sec[8:-4]
        programs = {}
        for k in range(0, len(body) - 3, 4):
            num = (body[k] << 8) | body[k + 1]
            pmt = ((body[k + 2] & 0x1F) << 8) | body[k + 3]
            if num != 0:
                programs[num] = pmt
        if programs:
            self.programs = programs

    def _pmt(self, pid, payload):
        sec = self._section(payload)
        if not sec or sec[0] != 0x02 or len(sec) < 16:
            return
        info_len = ((sec[10] & 0x0F) << 8) | sec[11]
        k = 12 + info_len
        end = len(sec) - 4
        streams = {}
        while k + 5 <= end:
            stype = sec[k]
            epid = ((sec[k + 1] & 0x1F) << 8) | sec[k + 2]
            es_len = ((sec[k + 3] & 0x0F) << 8) | sec[k + 4]
            streams[epid] = stype
            k += 5 + es_len
        self.streams[pid] = streams

    def _tdt(self, payload):
        sec = self._section(payload)
        if not sec or sec[0] not in (0x70, 0x73) or len(sec) < 8:
            return
        t = mjd_bcd_to_datetime(sec[3:8])
        if t:
            if self.first_tdt is None:
                self.first_tdt = t
            self.last_tdt = t
            self.last_tdt_at = now_utc()

    def live_lag_s(self):
        """Seconds between broadcast time in the newest TDT and our clock when it arrived."""
        if self.last_tdt is None:
            return None
        return (self.last_tdt_at - self.last_tdt).total_seconds()

    def summary(self):
        pcr_span = (self.last_pcr - self.first_pcr) if self.first_pcr is not None else None
        out = {
            "bytes": self.bytes,
            "packets": self.packets,
            "sync_losses": self.sync_losses,
            "programs_in_pat": sorted(self.programs),
            "pmt_streams": {f"pmt_pid_{p}": {f"pid_{e}": STREAM_TYPES.get(t, hex(t)) for e, t in s.items()}
                            for p, s in self.streams.items()},
            "pcr_pid": self.pcr_pid,
            "pcr_span_s": round(pcr_span, 2) if pcr_span is not None else None,
            "first_pcr_s": round(self.first_pcr, 3) if self.first_pcr is not None else None,
            "last_pcr_s": round(self.last_pcr, 3) if self.last_pcr is not None else None,
            "pcr_jumps": self.pcr_wraps_or_jumps,
            "discontinuity_flags": self.discontinuity_flags,
            "keyframes": self.keyframes,
            "first_keyframe_offset": self.first_keyframe_offset,
            "scrambled_packets": self.scrambled,
            "transport_errors": self.tei,
            "continuity_errors": self.cc_errors,
            "video_codec": next((STREAM_TYPES.get(t) for s in self.streams.values() for t in s.values()
                                 if t in VIDEO_TYPES), None),
            "first_tdt_utc": self.first_tdt.isoformat() if self.first_tdt else None,
            "last_tdt_utc": self.last_tdt.isoformat() if self.last_tdt else None,
            "distinct_pids": len(self.pid_counts),
        }
        if pcr_span and pcr_span > 0:
            out["bitrate_mbps_by_pcr"] = round(self.bytes * 8 / pcr_span / 1e6, 2)
        return out


# ----------------------------------------------------------------------------------------------
# HTTP stream reading against the box's DLNA server
# ----------------------------------------------------------------------------------------------

def stream_read(url, seconds, headers=None, pause_after=None, pause_for=0, stop_event=None,
                read_timeout=30, label="stream", max_bytes=None, sample_every=10, origin=None):
    """Read an HTTP stream for `seconds`, optionally pausing reads to test backpressure.

    `origin` (time.monotonic()) is when the recording started; with it each sample also gives
    edge_lag_s = time since the recording started - media time received (PCR span), i.e. how
    far behind the recorder's write position this reader is. Works even without a TDT.
    Returns a dict of timings, rates, how it ended and the TS analysis.
    """
    res = {"label": label, "url": url, "request_headers": headers or {}, "samples": []}
    ts = TsAnalyzer()
    t0 = time.monotonic()
    try:
        r = requests.get(url, stream=True, headers=headers or {}, timeout=(5, read_timeout))
    except requests.RequestException as err:
        res["error"] = f"connect: {err}"
        res["ts"] = ts.summary()
        return res
    res["status"] = r.status_code
    res["response_headers"] = dict(r.headers)
    res["connect_s"] = round(time.monotonic() - t0, 2)
    if r.status_code >= 400:
        r.close()
        res["end"] = "http_error"
        res["ts"] = ts.summary()
        return res
    first_byte = None
    total = 0
    last_sample_t, last_sample_b = t0, 0
    paused = False
    end = "time_limit"
    it = r.iter_content(65536)
    try:
        while True:
            el = time.monotonic() - t0
            if el >= seconds:
                break
            if stop_event is not None and stop_event.is_set():
                end = "stopped"
                break
            if pause_after is not None and not paused and el >= pause_after:
                paused = True
                p0 = time.monotonic()
                res["pause"] = {"at_s": round(el, 1), "for_s": pause_for, "bytes_before": total}
                time.sleep(pause_for)
                res["pause"]["actual_s"] = round(time.monotonic() - p0, 1)
                pr = time.monotonic()
            try:
                chunk = next(it)
            except StopIteration:
                end = "eof"
                break
            if not chunk:
                continue
            if first_byte is None:
                first_byte = time.monotonic() - t0
            total += len(chunk)
            ts.feed(chunk)
            if paused and "after" not in res["pause"]:
                # how much backlog arrives quickly after resuming
                if time.monotonic() - pr >= 5:
                    res["pause"]["after"] = {"bytes_in_5s_after_resume": total - res["pause"]["bytes_before"]}
            now = time.monotonic()
            if now - last_sample_t >= sample_every:
                lag = ts.live_lag_s()
                edge = None
                if origin is not None and ts.first_pcr is not None:
                    edge = round((now - origin) - (ts.last_pcr - ts.first_pcr), 1)
                res["samples"].append({
                    "edge_lag_s": edge,
                    "t_s": round(now - t0, 1),
                    "bytes": total,
                    "rate_mbps": round((total - last_sample_b) * 8 / (now - last_sample_t) / 1e6, 2),
                    "live_lag_s": round(lag, 1) if lag is not None else None,
                })
                last_sample_t, last_sample_b = now, total
            if max_bytes and total >= max_bytes:
                end = "max_bytes"
                break
    except requests.exceptions.ConnectionError as err:
        end = f"connection_error: {type(err).__name__}"
    except requests.exceptions.Timeout:
        end = f"read_timeout_{read_timeout}s (no data)"
    except Exception as err:  # keep going: a probe should report, not crash
        end = f"error: {type(err).__name__}: {err}"
    finally:
        r.close()
    dur = time.monotonic() - t0
    res.update({
        "end": end,
        "duration_s": round(dur, 1),
        "first_byte_s": round(first_byte, 2) if first_byte is not None else None,
        "bytes": total,
        "avg_rate_mbps": round(total * 8 / dur / 1e6, 2) if dur > 0 else None,
        "live_lag_s_at_end": round(ts.live_lag_s(), 1) if ts.live_lag_s() is not None else None,
        "ts": ts.summary(),
    })
    return res


def http_probe(url, headers=None, read=4096):
    """Single small request: status and headers, first bytes checked for TS sync."""
    out = {"request_headers": headers or {}}
    t0 = time.monotonic()
    try:
        with requests.get(url, stream=True, headers=headers or {}, timeout=(5, 20)) as r:
            out["status"] = r.status_code
            out["headers"] = dict(r.headers)
            data = b""
            try:
                for chunk in r.iter_content(read):
                    data += chunk
                    if len(data) >= read:
                        break
            except requests.RequestException as err:
                out["error"] = str(err)
                out["got_bytes_before_error"] = len(data)
            out["first_byte_s"] = round(time.monotonic() - t0, 2)
            out["got_bytes"] = len(data)
            out["ts_sync_at_0"] = bool(data) and data[0] == 0x47
            out["ts_sync_found"] = (data.find(b"\x47") if data else -1)
    except requests.RequestException as err:
        out["error"] = str(err)
    return out


def head_probe(url):
    try:
        r = requests.head(url, timeout=(5, 10))
        return {"status": r.status_code, "headers": dict(r.headers)}
    except requests.RequestException as err:
        return {"error": str(err)}


# ----------------------------------------------------------------------------------------------
# Minimal UPnP ContentDirectory browse (self-contained)
# ----------------------------------------------------------------------------------------------

NS = {
    "d": "urn:schemas-upnp-org:device-1-0",
    "didl": "urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/",
    "dc": "http://purl.org/dc/elements/1.1/",
    "upnp": "urn:schemas-upnp-org:metadata-1-0/upnp/",
}


class Upnp:
    def __init__(self, ip, port):
        self.base = f"http://{ip}:{port}"
        xml = ElementTree.fromstring(requests.get(f"{self.base}/MediaServer.xml", timeout=10).text)
        self.device = {k: (xml.findtext(f".//d:device/d:{k}", default="", namespaces=NS))
                       for k in ("friendlyName", "manufacturer", "modelName", "modelNumber", "modelDescription")}
        self.control = None
        self.service = None
        for svc in xml.findall(".//d:service", NS):
            stype = svc.findtext("d:serviceType", default="", namespaces=NS)
            if "ContentDirectory" in stype:
                ctrl = svc.findtext("d:controlURL", default="", namespaces=NS)
                self.control = self.base + (ctrl if ctrl.startswith("/") else "/" + ctrl)
                self.service = stype
        if not self.control:
            raise RuntimeError("No ContentDirectory service on the box")

    def browse(self, object_id="0", start=0, count=200):
        body = f"""<?xml version="1.0" encoding="utf-8"?>
<s:Envelope s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/" xmlns:s="http://schemas.xmlsoap.org/soap/envelope/">
<s:Body><u:Browse xmlns:u="{self.service}"><ObjectID>{object_id}</ObjectID>
<BrowseFlag>BrowseDirectChildren</BrowseFlag><Filter>*</Filter><StartingIndex>{start}</StartingIndex>
<RequestedCount>{count}</RequestedCount><SortCriteria></SortCriteria></u:Browse></s:Body></s:Envelope>"""
        r = requests.post(self.control, data=body.encode(), timeout=(5, 30), headers={
            "SOAPACTION": f'"{self.service}#Browse"', "Content-Type": 'text/xml; charset="utf-8"'})
        r.raise_for_status()
        env = ElementTree.fromstring(r.text)
        didl = env.findtext(".//Result") or ""
        total = env.findtext(".//TotalMatches")
        return (ElementTree.fromstring(didl) if didl else None), int(total or 0)

    def children(self, object_id="0"):
        out, start = [], 0
        for _ in range(100):
            didl, total = self.browse(object_id, start)
            nodes = list(didl) if didl is not None else []
            out.extend(nodes)
            start += len(nodes)
            if not nodes or (total and start >= total):
                break
        return out

    @staticmethod
    def describe(node):
        tag = node.tag.split("}")[1]
        d = {
            "kind": tag,
            "id": node.get("id"),
            "title": node.findtext("dc:title", default="", namespaces=NS),
            "class": node.findtext("upnp:class", default="", namespaces=NS),
            "childCount": node.get("childCount"),
        }
        res = node.find("didl:res", NS)
        if res is not None:
            d["res"] = {"url": (res.text or "").strip(), **dict(res.attrib)}
        return d


def dlna_flags(protocol_info):
    """Decode the DLNA.ORG_OP / ORG_FLAGS seek capabilities from a protocolInfo string."""
    out = {}
    m = re.search(r"DLNA\.ORG_OP=(\d)(\d)", protocol_info or "")
    if m:
        out["time_seek"] = m.group(1) == "1"
        out["byte_range_seek"] = m.group(2) == "1"
    m = re.search(r"DLNA\.ORG_FLAGS=([0-9A-Fa-f]{8})", protocol_info or "")
    if m:
        f = int(m.group(1), 16)
        for bit, name in ((31, "sender_paced"), (30, "limited_time_seek"), (29, "limited_byte_seek"),
                          (27, "s0_increasing (start moves)"), (26, "sn_increasing (growing end)"),
                          (24, "streaming_transfer_mode"), (22, "background_transfer_mode"),
                          (21, "connection_stalling (pause by not reading)"), (20, "dlna_v1_5")):
            out[name] = bool(f & (1 << bit))
    return out


# ----------------------------------------------------------------------------------------------
# Probe: login, events, state tracking
# ----------------------------------------------------------------------------------------------

class Probe:
    def __init__(self, args):
        self.args = args
        self.events = queue.Queue()
        self.event_log = []
        self.client = None
        self.box = None
        self.report = {"started_utc": now_utc().isoformat(), "tests": {}}
        self.state = self._load_state()

    # --- state of things we created, so a crash can be cleaned up later ---
    @staticmethod
    def _load_state():
        if STATE_FILE.is_file():
            try:
                return json.loads(STATE_FILE.read_text())
            except ValueError:
                pass
        return {"programs": [], "recordings": [], "series": []}

    def _save_state(self):
        STATE_FILE.write_text(json.dumps(self.state, indent=2))

    def track(self, program_id=None, recording_id=None, series=None):
        if program_id and str(program_id) not in self.state["programs"]:
            self.state["programs"].append(str(program_id))
        if recording_id and int(recording_id) not in self.state["recordings"]:
            self.state["recordings"].append(int(recording_id))
        if series and series not in self.state["series"]:
            self.state["series"].append(series)
        self._save_state()

    def untrack(self, program_id=None, recording_id=None, series=None):
        if program_id and str(program_id) in self.state["programs"]:
            self.state["programs"].remove(str(program_id))
        if recording_id and int(recording_id) in self.state["recordings"]:
            self.state["recordings"].remove(int(recording_id))
        if series and series in self.state["series"]:
            self.state["series"].remove(series)
        self._save_state()

    # --- connection ---
    def connect(self):
        load_dotenv()
        code, pin = os.environ.get("ACTIVATION_CODE"), os.environ.get("PIN")
        if not code or not pin:
            sys.exit("Set ACTIVATION_CODE and PIN (environment or .env)")
        self.client = FetchTV()
        self.client.add_subscriber("probe", self._on_event)
        t0 = time.monotonic()
        if not self.client.login(code, pin):
            sys.exit(f"Login failed ({self.client.login_error})")
        self.report["login_s"] = round(time.monotonic() - t0, 2)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and not self.client.get_boxes():
            time.sleep(0.5)
        boxes = self.client.get_boxes()
        if not boxes:
            sys.exit("No box found. Is it online?")
        if self.args.terminal_id:
            self.box = boxes.get(self.args.terminal_id) or sys.exit("Unknown --terminal-id")
        elif len(boxes) > 1:
            sys.exit("Several boxes; pass --terminal-id one of: " + ", ".join(boxes))
        else:
            self.box = next(iter(boxes.values()))
        self.report["box_found_s"] = round(time.monotonic() - t0, 2)
        say(f"Connected to box '{self.box.label}' ({self.box.terminal_id})")

    def close(self):
        if self.client:
            self.client.close()

    def _on_event(self, msg):
        entry = (time.monotonic(), now_utc(), msg)
        self.events.put(entry)
        rec = msg.message if isinstance(msg.message, dict) else {}
        self.event_log.append({
            "utc": entry[1].isoformat(timespec="seconds"),
            "command": msg.command.name,
            "group": msg.group.name,
            "recording_id": rec.get("id"),
            "program_id": rec.get("program_id"),
            "name": rec.get("name"),
        })

    def drain(self):
        while not self.events.empty():
            self.events.get_nowait()

    def wait_event(self, predicate, timeout):
        """Wait for an event matching predicate(SubscriberMessage). Returns (monotonic, msg) or None."""
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            try:
                t, _, msg = self.events.get(timeout=min(left, 1))
            except queue.Empty:
                continue
            if predicate(msg):
                return t, msg

    # --- helpers on top of pyfetchtv ---
    def stream_url(self, recording):
        url = recording.dlna_url + ".mpg"
        if self.args.box_ip:
            p = urlparse(url)
            port = f":{p.port}" if p.port else ""
            url = urlunparse(p._replace(netloc=f"{self.args.box_ip}{port}"))
        return url

    def dlna_host_port(self):
        ip = self.args.box_ip
        port = self.args.dlna_port
        if self.box.dlna_url:
            p = urlparse(self.box.dlna_url)
            ip = ip or p.hostname
            port = port or p.port
        return ip or self.box.ip_address, port or 49152

    def find_channel(self, name):
        """Channel by id or name. Several matches: prefer recordable TV with a programme on now."""
        chans = list(self.box.dvb_channels.values())
        by_id = [c for c in chans if str(c.id) == name.strip()]
        if by_id:
            return by_id[0]
        cands = [c for c in chans if c.name.lower() == name.lower()] or \
                [c for c in chans if name.lower() in c.name.lower()]
        if not cands:
            sys.exit(f"No channel matching '{name}'. Run the 'channels' test to list them.")
        tv = [c for c in cands if c.is_recordable and c.channel_type.name == "Television"] or cands
        if len(tv) > 1:
            with_guide = [c for c in tv if self.current_and_next(c)[0]]
            tv = with_guide or tv
        if len({c.name for c in tv}) > 1:
            sys.exit(f"'{name}' matches several channels: " + ", ".join(f"{c.name} ({c.id})" for c in tv)
                     + ". Use the exact name or the id.")
        if len(tv) > 1:
            say(f"  NOTE: '{name}' has {len(tv)} ids {[c.id for c in tv]}; using {tv[0].id}. Pass an id to choose.")
        return tv[0]

    def refresh_future(self, timeout=20):
        """Ask the box for its scheduled list (pyfetchtv's cached list can be stale)."""
        handler = getattr(self.box, "_FetchTvBox__msg_handler", None)
        if handler is None or not hasattr(handler, "send_future_recordings"):
            return False
        self.drain()
        handler.send_future_recordings(self.box.terminal_id)
        return bool(self.wait_event(lambda m: m.command == MessageTypeIn.FUTURE_RECORDINGS_LIST, timeout))

    def wait_epg(self, timeout=60):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            epg = self.client.epg
            if epg and "channels" in epg:
                return epg
            time.sleep(1)
        return None

    def programmes(self, channel):
        """All loaded programmes for a channel, sorted by start (Program objects)."""
        epg = self.wait_epg()
        if not epg:
            return []
        progs = self.client.get_epg(dt.datetime.now() - dt.timedelta(hours=6))
        # get_epg only covers 2 days; that is enough for timers/live/boundary
        return sorted(progs.get(str(channel.epg_id), []), key=lambda p: p.start)

    def current_and_next(self, channel):
        now_ms = time.time() * 1000
        progs = self.programmes(channel)
        cur = next((p for p in progs if p.start <= now_ms < p.end), None)
        nxt = next((p for p in progs if cur and p.start >= cur.end), None)
        return cur, nxt

    def existing_ids(self):
        return set(self.box.recordings.items.keys())

    def start_recording(self, channel, prog, timeout=60, lead=None, lag=None):
        """record_program and wait for the box to confirm. Returns dict with timings and recording id."""
        out = {"channel": channel.name, "programme": prog.title, "program_id": str(prog.program_id),
               "programme_start": ms_to_local(prog.start), "programme_end": ms_to_local(prog.end)}
        params = RecordProgramParameters(channel_id=channel.id, epg_program_id=prog.epg_program_id,
                                         program_id=prog.program_id)
        if lead is not None:
            params.lead_time_min = lead
        if lag is not None:
            params.lag_time_min = lag
        before = self.existing_ids()
        self.drain()
        t0 = time.monotonic()
        self.track(program_id=prog.program_id)
        self.box.record_program(params)
        pid = str(prog.program_id)

        def mine(msg):
            m = msg.message if isinstance(msg.message, dict) else {}
            return str(m.get("program_id", "")) == pid or msg.command in (
                MessageTypeIn.RECORD_PROGRAM_FAILURE, MessageTypeIn.COMMAND_ERROR,
                MessageTypeIn.ERR_CONCURRENCY_LIMIT)

        got = {}
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not ("RECORD_PROGRAM_START" in got or "failure" in got):
            ev = self.wait_event(mine, deadline - time.monotonic())
            if not ev:
                break
            t, msg = ev
            name = msg.command.name
            if msg.command in (MessageTypeIn.RECORD_PROGRAM_FAILURE, MessageTypeIn.COMMAND_ERROR,
                               MessageTypeIn.ERR_CONCURRENCY_LIMIT):
                got["failure"] = {"command": name, "after_s": round(t - t0, 2), "message": msg.message}
                break
            got.setdefault(name, round(t - t0, 2))
            if isinstance(msg.message, dict) and msg.message.get("id"):
                out["recording_id"] = msg.message["id"]
            # A programme already on air may start immediately; future ones only get SUCCESS
            if name == "RECORD_PROGRAM_SUCCESS" and prog.start > time.time() * 1000 + 60_000:
                break
        out["events_after_s"] = got
        if "recording_id" not in out:
            new = [r for i, r in self.box.recordings.items.items()
                   if i not in before and str(r.program_id) == pid]
            if new:
                out["recording_id"] = new[0].id
        if out.get("recording_id"):
            self.track(recording_id=out["recording_id"])
        out["ok"] = "failure" not in got and bool(out.get("recording_id"))
        return out

    def stop_and_delete(self, program_id, recording_id, timeout=45):
        out = {}
        if program_id:
            self.drain()
            t0 = time.monotonic()
            self.box.cancel_recording(program_id)
            ev = self.wait_event(lambda m: isinstance(m.message, dict)
                                 and str(m.message.get("program_id", "")) == str(program_id)
                                 and m.command in (MessageTypeIn.RECORD_PROGRAM_STOP,
                                                   MessageTypeIn.RECORD_PROGRAM_CANCEL), timeout)
            out["cancel"] = {"event": ev[1].command.name, "after_s": round(ev[0] - t0, 2)} if ev else "no event"
            self.untrack(program_id=program_id)
        if recording_id:
            self.drain()
            t0 = time.monotonic()
            self.box.delete_recordings([int(recording_id)])
            ev = self.wait_event(lambda m: m.command == MessageTypeIn.RECORDINGS_DELETE, timeout)
            out["delete"] = {"after_s": round(ev[0] - t0, 2)} if ev else "no event"
            self.untrack(recording_id=recording_id)
        return out

    def recording(self, recording_id, wait_disk=30):
        """The pyfetchtv Recording, waiting until it has a disk id (needed for its URL)."""
        deadline = time.monotonic() + wait_disk
        while True:
            rec = self.box.recordings.items.get(recording_id)
            if rec and rec.disk_id:
                return rec
            if time.monotonic() > deadline:
                return rec
            time.sleep(0.5)

    def regions_for(self, epg_id):
        """Guide regions an epg id belongs to, e.g. ['Sydney NSW']."""
        try:
            ch = self.client.epg_channels.get(str(epg_id)) if self.client.epg_channels else None
            regs = self.client.epg_regions or {}
        except AttributeError:
            return []
        if not ch:
            return []
        out = []
        for rid in ch.regions or []:
            reg = regs.get(str(rid))
            out.append(f"{reg.location} {reg.state}".strip() if reg else str(rid))
        return out

    def wait_playable(self, rec, timeout=30):
        """URL of a recording once the box serves data for it (it 404s for a few seconds after start)."""
        url = self.stream_url(rec)
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            pr = http_probe(url, read=TS * 10)
            if pr.get("status") in (200, 206) and pr.get("got_bytes"):
                return url, round(time.monotonic() - t0, 2)
            time.sleep(0.5)
        return None, None

    def save_report(self):
        path = Path(self.args.report)
        existing = []
        if path.is_file():
            try:
                existing = json.loads(path.read_text())
                if not isinstance(existing, list):
                    existing = [existing]
            except ValueError:
                existing = []
        self.report["finished_utc"] = now_utc().isoformat()
        self.report["events"] = self.event_log
        existing.append(self.report)
        path.write_text(json.dumps(existing, indent=2, default=str))
        say(f"\nReport appended to {path.resolve()}")


# ----------------------------------------------------------------------------------------------
# Tests
# ----------------------------------------------------------------------------------------------

def test_info(p):
    heading("info: box, tuners, storage, websocket")
    b = p.box
    hw = b.hardware
    r = {
        "label": b.label, "terminal_id": b.terminal_id, "ip": b.ip_address,
        "hardware_name": hw.name, "hardware_type": hw.type, "is_pvr": hw.is_pvr,
        "tuners_available": hw.tuners_available, "max_recordings": hw.max_recordings,
        "free_space": b.storage.free_space, "recordings_space": b.storage.recordings_space,
        "dlna_url": b.dlna_url, "dlna_port": b.dlna_port,
        "play_state": b.state.play_state.name if b.state else None,
        "channel_on_tv": b.state.channel_id if b.state else None,
        "recordings": len(b.recordings.items), "scheduled": len(b.recordings.future),
        "active_recordings": list(b.recordings.active), "series_tags": len(b.recordings.series),
        "login_s": p.report.get("login_s"), "box_found_s": p.report.get("box_found_s"),
    }
    for k, v in r.items():
        result_line(k, None, str(v))
    # websocket command round trip: PING -> PONG through Fetch's servers
    rtts = []
    for _ in range(3):
        p.drain()
        t0 = time.monotonic()
        b.ping()
        ev = p.wait_event(lambda m: m.command == MessageTypeIn.PONG, 15)
        if ev:
            rtts.append(round(ev[0] - t0, 2))
        time.sleep(1)
    r["ping_rtt_s"] = rtts
    result_line("command round trip (cloud -> box -> cloud)", bool(rtts), f"{rtts} s")
    p.report["tests"]["info"] = r


def test_channels(p):
    heading("channels")
    chans = sorted(p.box.dvb_channels.values(), key=lambda c: c.name.lower())
    rows = []
    for c in chans:
        rows.append({"id": c.id, "epg_id": c.epg_id, "name": c.name, "recordable": c.is_recordable,
                     "type": c.channel_type.name, "hd": c.high_definition, "logo": bool(c.image_url)})
        say(f"  {str(c.id):>6}  epg {str(c.epg_id):>6}  {'R' if c.is_recordable else '-'} "
            f"{c.channel_type.name[:5]:5} {'HD' if c.high_definition else '  '} {'logo' if c.image_url else '    '}  {c.name}")
    ids = [c.id for c in chans]
    names = [c.name for c in chans]
    r = {
        "count": len(chans),
        "recordable": sum(1 for c in chans if c.is_recordable),
        "with_logo": sum(1 for c in chans if c.image_url),
        "duplicate_ids": len(ids) - len(set(ids)),
        "duplicate_names": sorted({n for n in names if names.count(n) > 1}),
        "has_lcn_field": False,  # Channel has no LCN in pyfetchtv; noted as a gap
        "sample_logo_url": next((c.image_url for c in chans if c.image_url), None),
        "channels": rows,
    }
    result_line("channels", None, f"{r['count']} ({r['recordable']} recordable, {r['with_logo']} with logo)")
    result_line("unique ids", r["duplicate_ids"] == 0)
    result_line("channel numbers (LCN) available", False, "not in pyfetchtv's Channel; ids/names only")
    if r["sample_logo_url"]:
        logo = r["sample_logo_url"]
        if not logo.startswith("http"):
            logo = "https://static.fetchtv.com.au/" + logo.lstrip("/")  # guess for relative paths
            r["logo_url_tried"] = logo
        h = head_probe(logo)
        r["logo_fetch"] = h
        result_line("logo URL fetchable", h.get("status") == 200, f"{h.get('status')} {logo}")
    # Regions per guide id, plus last scan results from the report, to pick one id per name
    p.wait_epg(60)
    scan_rows = {}
    try:
        for run in json.loads(Path(p.args.report).read_text()):
            for row in (run.get("tests", {}).get("scan") or {}).get("rows", []):
                scan_rows[str(row["id"])] = row
    except (OSError, ValueError):
        pass
    want = (p.args.region or "").lower()
    heading("channels: one id per name (regions + last scan)")
    say(f"  {'name':22} {'id':>12}  {'scan':14} {'video':12} region(s)")
    picks = {}
    for c in chans:
        if c.channel_type.name != "Television" or not c.is_recordable:
            continue
        regs = p.regions_for(c.epg_id)
        sr = scan_rows.get(str(c.id), {})
        res = sr.get("result", "not scanned")
        row = {"id": str(c.id), "regions": regs, "scan": res, "video": sr.get("video")}
        r["channels"][[x["id"] for x in r["channels"]].index(c.id)]["regions"] = regs
        say(f"  {c.name:22} {str(c.id):>12}  {res:14} {str(sr.get('video') or ''):12} {', '.join(regs) or '-'}")
        dead = res in ("record failed", "never playable", "no programme in guide")
        key = (dead,
               bool(want) and not any(want in x.lower() for x in regs),   # outside the wanted region
               res != "clean",
               sr.get("video") not in ("H.264", None))
        if c.name not in picks or key < picks[c.name][0]:
            picks[c.name] = (key, row)
    say(f"\n  Suggested id per name{(' for region ' + repr(p.args.region)) if want else ''}:")
    for name in sorted(picks, key=str.lower):
        key, row = picks[name]
        note = "NOT RECEIVABLE" if key[0] else ("other region" if key[1] else row["scan"])
        say(f"    {name:22} {row['id']:>12}  {note:14} {', '.join(row['regions']) or '-'}")
    r["suggested"] = {n: v[1] for n, v in picks.items()}
    p.report["tests"]["channels"] = r


def test_epg(p):
    heading("epg: coverage and metadata")
    t0 = time.monotonic()
    epg = p.wait_epg(90)
    if not epg:
        result_line("EPG loaded", False, "nothing after 90 s")
        p.report["tests"]["epg"] = {"loaded": False}
        return
    r = {"loaded": True, "load_wait_s": round(time.monotonic() - t0, 1)}
    meta = epg.get("__meta__", {})
    fields = meta.get("program_fields", [])
    r["program_fields"] = fields
    r["meta_keys"] = sorted(meta.keys())
    r["top_level_keys"] = sorted(epg.keys())
    result_line("programme fields", None, ", ".join(fields))
    idx = {f: i for i, f in enumerate(fields)}
    now_ms = time.time() * 1000
    box_epg_ids = {str(c.epg_id) for c in p.box.dvb_channels.values()}
    chans = epg.get("channels", {})
    synopses = epg.get("synopses", {})
    per = {}
    tot = {"programmes": 0, "synopsis": 0, "series_link": 0, "episode_no": 0, "genre": 0, "episode_title": 0}
    gaps = overlaps = 0
    for cid, progs in chans.items():
        progs = sorted(progs, key=lambda x: x[idx["start"]])
        ahead_h = (progs[-1][idx["end"]] - now_ms) / 3_600_000 if progs else 0
        first = progs[0][idx["start"]] if progs else None
        for a, b in zip(progs, progs[1:]):
            d = b[idx["start"]] - a[idx["end"]]
            if d > 60_000:
                gaps += 1
            elif d < -60_000:
                overlaps += 1
        for raw in progs:
            tot["programmes"] += 1
            try:
                pr = Program(raw, synopses)
                tot["synopsis"] += bool(pr.synopsis)
                tot["series_link"] += bool(pr.series_link)
                tot["episode_no"] += bool(pr.episode_no)
                tot["genre"] += bool(pr.genre)
                tot["episode_title"] += bool(pr.episode_title)
            except (IndexError, TypeError):
                pass
        per[cid] = {"programmes": len(progs), "hours_ahead": round(ahead_h, 1),
                    "first_start": ms_to_local(first) if first else None}
    hours = [v["hours_ahead"] for v in per.values() if v["programmes"]]
    r.update({
        "epg_channels_loaded": len(chans),
        "box_channels_without_epg": sorted(box_epg_ids - set(chans)),
        "hours_ahead_min": min(hours) if hours else 0,
        "hours_ahead_max": max(hours) if hours else 0,
        "gaps_over_1min": gaps, "overlaps_over_1min": overlaps,
        "completeness_pct": {k: round(100 * v / max(1, tot["programmes"]), 1) for k, v in tot.items() if k != "programmes"},
        "programmes": tot["programmes"],
        "per_channel": per,
        "image_like_fields": [f for f in fields if re.search(r"(^|_)(image|images|img|art|artwork|poster|thumb|thumbnail|logo)($|_)", f, re.I)],
    })
    result_line("channels with guide", not r["box_channels_without_epg"],
                f"{len(chans)} loaded; missing for epg ids {r['box_channels_without_epg'] or 'none'}")
    result_line("days ahead", r["hours_ahead_min"] >= 48,
                f"{r['hours_ahead_min'] / 24:.1f} to {r['hours_ahead_max'] / 24:.1f} days")
    result_line("gaps / overlaps > 1 min", None, f"{gaps} / {overlaps}")
    result_line("metadata completeness %", None, json.dumps(r["completeness_pct"]))
    result_line("programme artwork field", bool(r["image_like_fields"]), str(r["image_like_fields"] or "none"))
    # A sample programme via the pyfetchtv API, as the backend would see it
    sample = None
    for c in p.box.dvb_channels.values():
        cur, nxt = p.current_and_next(c)
        if cur:
            sample = {"channel": c.name, "title": cur.title, "start": ms_to_local(cur.start),
                      "end": ms_to_local(cur.end), "program_id": cur.program_id,
                      "epg_program_id": cur.epg_program_id, "series_link": cur.series_link,
                      "season": cur.series_no, "episode": cur.episode_no, "episode_title": cur.episode_title,
                      "genre": cur.genre, "synopsis": (cur.synopsis or "")[:120],
                      "next": nxt.title if nxt else None}
            break
    r["sample_now"] = sample
    result_line("sample programme on now", bool(sample), json.dumps(sample)[:200] if sample else "")
    p.report["tests"]["epg"] = r


def test_upnp(p):
    heading("upnp: DLNA tree and capabilities")
    ip, port = p.dlna_host_port()
    r = {"ip": ip, "port": port}
    try:
        u = Upnp(ip, port)
    except Exception as err:
        result_line("MediaServer.xml", False, str(err))
        r["error"] = str(err)
        p.report["tests"]["upnp"] = r
        return
    r["device"] = u.device
    result_line("device", None, json.dumps(u.device))
    root = [Upnp.describe(n) for n in u.children("0")]
    r["root"] = root
    for c in root:
        result_line(f"root container '{c['title']}'", None, f"id {c['id']}, children {c['childCount']}")
    # Walk two levels of every container (not just Recordings) to look for live channels etc.
    tree = {}
    sample_items = []
    for c in root:
        if c["kind"] != "container":
            continue
        kids = [Upnp.describe(n) for n in u.children(c["id"])]
        tree[c["title"]] = {"children": len(kids), "sample": kids[:5]}
        for k in kids:
            if k["kind"] == "item" and len(sample_items) < 5:
                sample_items.append(k)
            elif k["kind"] == "container" and len(sample_items) < 5:
                for g in u.children(k["id"])[:3]:
                    d = Upnp.describe(g)
                    if d["kind"] == "item":
                        sample_items.append(d)
    r["tree"] = tree
    r["sample_items"] = sample_items
    non_rec = [t for t in tree if t.lower() != "recordings"]
    result_line("containers other than Recordings", None, ", ".join(non_rec) or "none")
    live_like = [t for t in tree if re.search(r"live|channel|tv", t, re.I)]
    result_line("anything that looks like live channels", bool(live_like), ", ".join(live_like) or "none")
    for it in sample_items[:3]:
        pi = it.get("res", {}).get("protocolInfo", "")
        flags = dlna_flags(pi)
        it["dlna_flags"] = flags
        result_line(f"item '{it['title'][:40]}'", None, f"protocolInfo={pi} flags={flags}")
    p.report["tests"]["upnp"] = r


def test_playback(p):
    heading("playback: finished recording, seeking, throughput, stream contents")
    items = p.box.recordings.items
    active = set(p.box.recordings.active)
    rec = None
    if p.args.recording_id:
        rec = items.get(p.args.recording_id)
    else:
        done = [x for x in items.values() if x.id not in active and not x.pending_delete and x.disk_id]
        done.sort(key=lambda x: x.record_end or 0, reverse=True)
        rec = done[0] if done else None
    if not rec:
        result_line("a finished recording to test with", False, "none found")
        p.report["tests"]["playback"] = {"error": "no recording"}
        return
    url = p.stream_url(rec)
    r = {"recording": rec.name, "recording_id": rec.id, "url": url, "size_reported": rec.size,
         "duration_s": (rec.record_end - rec.record_start) / 1000 if rec.record_end else None}
    result_line("recording", None, f"{rec.name} ({rec.id}) {url}")
    r["head"] = head_probe(url)
    result_line("HEAD", r["head"].get("status") == 200, str(r["head"].get("status") or r["head"].get("error")))
    r["get_start"] = http_probe(url)
    h = {k.lower(): v for k, v in r["get_start"].get("headers", {}).items()}
    length = int(h.get("content-length", 0) or 0)
    result_line("GET", r["get_start"].get("status") == 200,
                f"first byte {r['get_start'].get('first_byte_s')} s, length {length}, "
                f"type {h.get('content-type')}, Accept-Ranges {h.get('accept-ranges')}, "
                f"Connection {h.get('connection')}, Last-Modified {h.get('last-modified')}")
    for hk in ("transfermode.dlna.org", "contentfeatures.dlna.org", "timeseekrange.dlna.org"):
        if hk in h:
            result_line(f"header {hk}", None, h[hk])
    mid = (length // 2 // TS) * TS if length else 10 * 1024 * 1024
    r["range_mid"] = http_probe(url, {"Range": f"bytes={mid}-"})
    rm = r["range_mid"]
    cr = {k.lower(): v for k, v in rm.get("headers", {}).items()}.get("content-range")
    result_line("byte Range seek (middle)", rm.get("status") == 206,
                f"status {rm.get('status')}, Content-Range {cr}, first byte {rm.get('first_byte_s')} s, "
                f"TS sync at 0: {rm.get('ts_sync_at_0')}")
    r["range_small"] = http_probe(url, {"Range": "bytes=0-1023"})
    rs = r["range_small"]
    got = rs.get("got_bytes", rs.get("got_bytes_before_error"))
    result_line("bounded Range bytes=0-1023", rs.get("status") == 206 and got == 1024,
                f"status {rs.get('status')}, got {got} of 1024"
                + (" (box sends whole 188-byte packets only)" if got and got % TS == 0 and got != 1024 else ""))
    r["range_small_aligned"] = http_probe(url, {"Range": f"bytes=0-{TS * 6 - 1}"})
    ra = r["range_small_aligned"]
    result_line(f"bounded Range aligned to packets (0-{TS * 6 - 1})",
                ra.get("got_bytes") == TS * 6, f"got {ra.get('got_bytes', ra.get('got_bytes_before_error'))}")
    r["time_seek"] = http_probe(url, {"TimeSeekRange.dlna.org": "npt=60.0-", "getcontentFeatures.dlna.org": "1"})
    result_line("DLNA TimeSeekRange npt=60-", r["time_seek"].get("status") == 206,
                f"status {r['time_seek'].get('status')}")
    s = stream_read(url, seconds=20, max_bytes=64 * 1024 * 1024, label="playback_read")
    r["read"] = s
    ts = s["ts"]
    result_line("throughput (how fast catch-up/download can run)", None, f"{s.get('avg_rate_mbps')} Mbit/s")
    carried = len(ts["pmt_streams"])
    result_line("programmes listed in PAT vs carried", len(ts["programs_in_pat"]) == 1,
                f"PAT lists {len(ts['programs_in_pat'])}, {carried} with a PMT/data, {ts['distinct_pids']} PIDs"
                + (" -> one channel, original PAT left in (rewrite needed)" if carried == 1 and len(ts["programs_in_pat"]) > 1 else ""))
    result_line("elementary streams", None, json.dumps(ts["pmt_streams"]))
    result_line("bitrate (PCR)", None, f"{ts.get('bitrate_mbps_by_pcr')} Mbit/s")
    result_line("scrambled packets", ts["scrambled_packets"] == 0, str(ts["scrambled_packets"]))
    result_line("broadcast clock (TDT) present", bool(ts["first_tdt_utc"]), str(ts["first_tdt_utc"]))
    result_line("keyframe markers (random access)", ts["keyframes"] > 0, str(ts["keyframes"]))
    p.report["tests"]["playback"] = r


def test_timers(p):
    heading("timers: schedule/cancel a programme, add/cancel a series tag")
    chan = p.find_channel(p.args.channel) if p.args.channel else next(
        c for c in p.box.dvb_channels.values() if c.is_recordable)
    progs = p.programmes(chan)
    now_ms = time.time() * 1000
    scheduled_pids = {str(x.program_id) for x in p.box.recordings.future.values()}
    tagged = {s.series_link for s in p.box.recordings.series}
    future = [x for x in progs if x.start > now_ms + 2 * 3600_000 and str(x.program_id) not in scheduled_pids]
    r = {"channel": chan.name}
    if not future:
        result_line("future programme to schedule", False, "none in guide")
        p.report["tests"]["timers"] = r
        return
    # 1. single timer
    prog = future[0]
    t = p.start_recording(chan, prog, timeout=45)
    r["schedule"] = t
    in_future = any(str(x.program_id) == str(prog.program_id) for x in p.box.recordings.future.values())
    result_line(f"schedule '{prog.title}' {ms_to_local(prog.start)}", t["ok"] or in_future,
                f"events {t['events_after_s']}")
    result_line("appears in scheduled list", in_future)
    c = p.stop_and_delete(prog.program_id, None)
    r["cancel"] = c
    gone = not any(str(x.program_id) == str(prog.program_id) for x in p.box.recordings.future.values())
    result_line("cancel", gone, json.dumps(c))
    # a future timer has a recording id in pyfetchtv; make sure it is not left as a stub
    if t.get("recording_id"):
        p.untrack(recording_id=t["recording_id"])
    # 2. series tag (skip anything already tagged so a real series is never cancelled)
    sprog = next((x for x in future if x.series_link and x.series_link not in tagged), None)
    if not sprog:
        result_line("series programme to tag", None, "none suitable on this channel; try another --channel")
    else:
        p.drain()
        p.track(series=f"{sprog.program_id}|{sprog.series_link}")
        t0 = time.monotonic()
        p.box.record_series(RecordSeriesParameters(series_link=sprog.series_link, channel_id=chan.id,
                                                   epg_program_id=sprog.epg_program_id,
                                                   program_id=sprog.program_id))
        # The box confirms with SERIES_TAG_LIST (pyfetchtv does not parse it) and/or SERIES_ADDED
        ev = p.wait_event(lambda m: m.command in (MessageTypeIn.SERIES_ADDED, MessageTypeIn.SERIES_TAG_LIST,
                                                  MessageTypeIn.COMMAND_ERROR), 45)
        confirm = ev[1].command.name if ev else None
        time.sleep(5)
        refreshed = p.refresh_future()

        def episodes():
            return [x for x in p.box.recordings.future.values()
                    if x.series_id == sprog.series_link or str(x.program_id) == str(sprog.program_id)]
        eps = episodes()
        for x in eps:
            p.track(program_id=x.program_id)   # so cleanup can cancel them if anything goes wrong
        r["series"] = {"title": sprog.title, "series_link": sprog.series_link, "confirmation": confirm,
                       "after_s": round(ev[0] - t0, 2) if ev else None, "future_list_refreshed": refreshed,
                       "episodes_scheduled": [(x.name, ms_to_local(x.program_start)) for x in eps]}
        added = confirm in ("SERIES_ADDED", "SERIES_TAG_LIST") and bool(eps)
        result_line(f"series tag '{sprog.title}'", added,
                    f"confirmed by {confirm} after {r['series']['after_s']} s, {len(eps)} episode(s) scheduled")
        p.drain()
        t0 = time.monotonic()
        p.box.cancel_series(sprog.program_id, sprog.series_link)
        ev = p.wait_event(lambda m: m.command in (MessageTypeIn.SERIES_CANCELLED, MessageTypeIn.SERIES_TAG_LIST), 45)
        r["series"]["cancel_confirmation"] = ev[1].command.name if ev else None
        r["series"]["cancel_after_s"] = round(ev[0] - t0, 2) if ev else None
        time.sleep(5)
        p.refresh_future()
        left = episodes()
        r["series"]["episodes_left_after_series_cancel"] = len(left)
        result_line("series cancel", bool(ev),
                    f"confirmed by {r['series']['cancel_confirmation']}; {len(left)} episode(s) still scheduled "
                    f"({'cancelling the tag leaves booked episodes' if left else 'episodes removed too'})")
        for x in left:
            p.drain()
            p.box.cancel_recording(x.program_id)
            ok = p.wait_event(lambda m: m.command == MessageTypeIn.RECORD_PROGRAM_CANCEL, 20)
            if ok:
                p.untrack(program_id=x.program_id)
        p.refresh_future()
        final = episodes()
        r["series"]["episodes_left_at_end"] = len(final)
        result_line("nothing left scheduled for this series", not final,
                    "" if not final else "still scheduled: run 'cleanup --yes' and check the box")
        if r["series"]["cancel_confirmation"]:
            p.untrack(series=f"{sprog.program_id}|{sprog.series_link}")
        for x in eps:
            if not final:
                p.untrack(program_id=x.program_id)
    p.report["tests"]["timers"] = r


def test_live(p):
    heading("live: record what's on now and stream it while recording")
    chan = p.find_channel(p.args.channel)
    cur, nxt = p.current_and_next(chan)
    if not cur:
        sys.exit("No programme on now for that channel in the guide")
    mins_left = (cur.end - time.time() * 1000) / 60000
    say(f"  Channel {chan.name}: '{cur.title}' until {ms_to_local(cur.end)} ({mins_left:.0f} min left)")
    need = (p.args.seconds + 150) / 60
    if mins_left < need:
        say(f"  WARNING: programme ends in {mins_left:.0f} min; the test needs about {need:.0f} min. "
            f"Results near the end may show the recording stopping.")
    r = {"channel": chan.name, "programme": cur.title, "minutes_left": round(mins_left, 1)}
    wall0 = time.monotonic()
    rec_info = None
    try:
        rec_info = p.start_recording(chan, cur, timeout=60)
        r["start"] = rec_info
        result_line("recording started", rec_info["ok"], f"events {rec_info['events_after_s']}")
        if not rec_info.get("recording_id"):
            return
        rec = p.recording(rec_info["recording_id"])
        if not rec or not rec.disk_id:
            result_line("recording has a disk id / URL", False)
            return
        url = p.stream_url(rec)
        r["url"] = url
        # 1. time until the URL serves data
        t_url = None
        for _ in range(60):
            pr = http_probe(url, read=TS * 10)
            if pr.get("status") in (200, 206) and pr.get("got_bytes"):
                t_url = time.monotonic() - wall0
                r["first_probe"] = pr
                break
            time.sleep(0.5)
        r["record_cmd_to_playable_s"] = round(t_url, 2) if t_url else None
        result_line("record command -> stream playable", bool(t_url) and t_url < 10, f"{r['record_cmd_to_playable_s']} s")
        if not t_url:
            return
        h = {k.lower(): v for k, v in r["first_probe"].get("headers", {}).items()}
        r["in_progress_headers"] = h
        result_line("in-progress Content-Length", None,
                    f"{h.get('content-length')} ({'in-progress marker' if h.get('content-length') == str(IN_PROGRESS_LENGTH) else 'other'})")
        # 2. DLNA view of the growing item
        try:
            ip, port = p.dlna_host_port()
            u = Upnp(ip, port)
            found = None
            for c in u.children("0"):
                if Upnp.describe(c)["title"].lower() == "recordings":
                    for f in u.children(c.get("id")):
                        for it in u.children(f.get("id")) if f.tag.endswith("container") else [f]:
                            d = Upnp.describe(it)
                            if d.get("res", {}).get("url", "").rstrip("/").endswith(str(rec.disk_id)) or \
                                    str(rec.disk_id) in d.get("res", {}).get("url", ""):
                                found = d
            if found:
                found["dlna_flags"] = dlna_flags(found.get("res", {}).get("protocolInfo", ""))
            r["dlna_item_while_recording"] = found
            result_line("visible in DLNA while recording", bool(found),
                        json.dumps(found.get("res", {}) if found else {})[:200])
            if found:
                result_line("DLNA flags while recording", None, json.dumps(found["dlna_flags"]))
        except Exception as err:
            r["dlna_item_while_recording"] = f"error: {err}"
        # 3. main read: does it follow the live edge? includes a pause to test backpressure
        secs = p.args.seconds
        pause_after = min(60, secs / 3)
        started = rec_info["events_after_s"].get("RECORD_PROGRAM_START")
        origin = wall0 + started if started is not None else None
        s = stream_read(url, seconds=secs, pause_after=pause_after, pause_for=p.args.pause,
                        label="live_follow", read_timeout=30, origin=origin)
        r["follow"] = s
        lagged = [x["live_lag_s"] for x in s["samples"] if x["live_lag_s"] is not None]
        result_line("connection stays open at the live edge", s["end"] == "time_limit",
                    f"ended: {s['end']} after {s['duration_s']} s, {s['bytes'] / 1e6:.1f} MB")
        edges = [x["edge_lag_s"] for x in s["samples"] if x.get("edge_lag_s") is not None]
        result_line("live lag behind broadcast (TDT)", None,
                    f"samples {lagged[:12]} ... end {s.get('live_lag_s_at_end')} s" if lagged
                    else "no TDT in the recording (box strips it); see edge lag")
        result_line("lag behind recording start (PCR)", None, f"samples {edges[:15]} s")
        result_line("rate per 10 s (should settle to the channel bitrate)", None,
                    str([x["rate_mbps"] for x in s["samples"]][:15]))
        if "pause" in s:
            result_line(f"paused reading for {p.args.pause} s then resumed", s["end"] == "time_limit",
                        json.dumps(s["pause"]))
        result_line("channels carried in stream", len(s["ts"]["pmt_streams"]) == 1,
                    f"PAT lists {len(s['ts']['programs_in_pat'])}, carried {len(s['ts']['pmt_streams'])}")
        result_line("first keyframe offset", s["ts"]["first_keyframe_offset"] is not None,
                    f"{s['ts']['first_keyframe_offset']} bytes")
        # 4. re-open part way with Range (what a tailing reader would do after EOF)
        offset = (s["bytes"] // TS) * TS
        rr = stream_read(url, seconds=20, headers={"Range": f"bytes={offset}-"}, label="range_resume")
        r["range_resume"] = rr
        cr = {k.lower(): v for k, v in rr.get("response_headers", {}).items()}.get("content-range")
        result_line("Range resume on growing file", rr.get("status") == 206,
                    f"status {rr.get('status')}, Content-Range {cr}, first byte {rr.get('first_byte_s')} s, "
                    f"{rr.get('bytes', 0) / 1e6:.1f} MB in 20 s, ended {rr.get('end')}")
        back = (min(offset // 2, 10_000_000) // TS) * TS
        rb = stream_read(url, seconds=8, headers={"Range": f"bytes={back}-"}, label="seek_back")
        r["seek_back_in_growing_file"] = {k: rb.get(k) for k in ("status", "first_byte_s", "bytes", "end")}
        result_line("seek back (rewind) inside the growing file", rb.get("status") == 206 and rb.get("bytes", 0) > 0,
                    f"Range from {back}: status {rb.get('status')}, {rb.get('bytes', 0) / 1e6:.1f} MB in 8 s "
                    f"(faster than the channel bitrate = can catch up)")
        rr_tail = stream_read(url, seconds=15, headers={"Range": f"bytes={offset + 50_000_000}-"}, label="range_beyond_end")
        r["range_beyond_written"] = {k: rr_tail.get(k) for k in ("status", "first_byte_s", "bytes", "end", "response_headers")}
        result_line("Range beyond what's written so far", None,
                    f"status {rr_tail.get('status')}, bytes {rr_tail.get('bytes')}, ended {rr_tail.get('end')}")
        # 5. two viewers at once
        res = {}

        def viewer(n):
            res[n] = stream_read(url, seconds=20, label=f"viewer_{n}")
        th = [threading.Thread(target=viewer, args=(n,)) for n in (1, 2)]
        for t in th:
            t.start()
        for t in th:
            t.join()
        r["two_viewers"] = {n: {k: v.get(k) for k in ("status", "bytes", "avg_rate_mbps", "end")} for n, v in res.items()}
        both = all(v.get("bytes", 0) > 0 for v in res.values())
        result_line("two simultaneous readers", both, json.dumps(r["two_viewers"]))
        # 6. tuner state while recording
        r["active_recordings_during"] = list(p.box.recordings.active)
    finally:
        if rec_info and (rec_info.get("program_id") or rec_info.get("recording_id")):
            c = p.stop_and_delete(rec_info.get("program_id"), rec_info.get("recording_id"))
            r["cleanup"] = c
            result_line("stop + delete", c.get("delete") != "no event", json.dumps(c))
            if r.get("url"):
                time.sleep(3)
                after = head_probe(r["url"])
                r["url_after_delete"] = after.get("status")
                rec = p.box.recordings.items.get(rec_info.get("recording_id"))
                r["pending_delete_after"] = getattr(rec, "pending_delete", None)
                result_line("URL after delete", None,
                            f"{after.get('status')} (pending_delete={r['pending_delete_after']}; "
                            f"200 means a soft delete: the file stays until the box purges it)")
        p.report["tests"]["live"] = r


def test_tuners(p):
    heading("tuners: concurrent recordings until the box refuses")
    names = [n.strip() for n in (p.args.channels or "").split(",") if n.strip()]
    if not names:
        sys.exit("--channels is required, e.g. --channels \"ABC TV,ABC Kids,SBS,Seven,Nine,10\"")
    hw = p.box.hardware
    r = {"tuners_available": hw.tuners_available, "max_recordings": hw.max_recordings,
         "tv_state": p.box.state.play_state.name if p.box.state else None, "attempts": []}
    say(f"  Box reports tuners_available={hw.tuners_available}, max_recordings={hw.max_recordings}")
    started = []
    try:
        for name in names:
            chan = p.find_channel(name)
            cur, _ = p.current_and_next(chan)
            if not cur:
                r["attempts"].append({"channel": chan.name, "skipped": "no programme now"})
                continue
            t = p.start_recording(chan, cur, timeout=45)
            t["active_after"] = list(p.box.recordings.active)
            r["attempts"].append(t)
            result_line(f"#{len(started) + 1} {chan.name}: '{cur.title}'", t["ok"],
                        f"events {t['events_after_s']}, active now {len(t['active_after'])}")
            if t.get("program_id") or t.get("recording_id"):
                started.append(t)
            if not t["ok"]:
                break
            time.sleep(3)
        # Can every running recording be read at the same time?
        okrecs = [t for t in started if t["ok"]]
        reads = {}

        def reader(t):
            rec = p.recording(t["recording_id"], wait_disk=15)
            if rec and rec.disk_id:
                url, waited = p.wait_playable(rec)
                if not url:
                    reads[t["channel"]] = {"status": "never playable"}
                    return
                s = stream_read(url, seconds=15, label=t["channel"])
                reads[t["channel"]] = {k: s.get(k) for k in ("status", "bytes", "avg_rate_mbps", "end")}
                reads[t["channel"]]["waited_for_url_s"] = waited
                reads[t["channel"]]["programs_in_pat"] = s["ts"]["programs_in_pat"]
        th = [threading.Thread(target=reader, args=(t,)) for t in okrecs]
        for x in th:
            x.start()
        for x in th:
            x.join()
        r["concurrent_reads"] = reads
        result_line("all recordings readable at once", all(v.get("bytes") for v in reads.values()) and bool(reads),
                    json.dumps(reads))
        r["succeeded"] = len(okrecs)
        muxes = {}
        for ch, v in reads.items():
            if v.get("programs_in_pat"):
                muxes.setdefault(tuple(v["programs_in_pat"]), []).append(ch)
        r["channels_per_multiplex"] = [chs for chs in muxes.values()]
        result_line("concurrent recordings achieved", None,
                    f"{len(okrecs)} recordings on {len(muxes)} multiplex(es): "
                    + " | ".join(", ".join(chs) for chs in muxes.values()))
        failed = [a for a in r["attempts"] if a.get("ok") is False]
        if failed:
            result_line("first refusal", None, f"{failed[0]['channel']} after {len(okrecs)} recordings "
                        f"on {len(muxes)} multiplexes (tuners_available={hw.tuners_available})")
    finally:
        for t in started:
            p.stop_and_delete(t.get("program_id"), t.get("recording_id"))
        result_line("cleanup", None, f"{len(started)} recording(s) stopped and deleted")
        p.report["tests"]["tuners"] = r


PCR_WRAP = (1 << 33) / 90000  # seconds


def test_boundary(p):
    heading("boundary: chaining the current and next programme")
    chan = p.find_channel(p.args.channel)
    cur, nxt = p.current_and_next(chan)
    if not cur or not nxt:
        sys.exit("Need both a current and a next programme in the guide")
    mins_left = (cur.end - time.time() * 1000) / 60000
    if mins_left > p.args.max_wait:
        sys.exit(f"Current programme ends in {mins_left:.0f} min (> --max-wait {p.args.max_wait}). "
                 f"Pick a channel whose programme ends sooner, or raise --max-wait.")
    say(f"  '{cur.title}' ends {ms_to_local(cur.end)}, next '{nxt.title}' starts {ms_to_local(nxt.start)}")
    say(f"  This runs until about {ms_to_local(cur.end + 10 * 60000)}; progress is printed every minute.")
    r = {"channel": chan.name, "channel_id": str(chan.id), "current": cur.title, "next": nxt.title,
         "current_end": ms_to_local(cur.end), "next_start": ms_to_local(nxt.start)}
    a = b = None
    readers = {}
    stop = threading.Event()
    try:
        a = p.start_recording(chan, cur, timeout=60)
        r["current_rec"] = a
        result_line("current recording", a["ok"], f"events {a['events_after_s']}")
        b = p.start_recording(chan, nxt, timeout=20)
        r["next_rec"] = b
        p.refresh_future()
        booked = any(str(x.program_id) == str(nxt.program_id) for x in p.box.recordings.future.values())
        r["next_in_scheduled_list"] = booked
        result_line("next programme booked", booked,
                    f"confirmation events {b['events_after_s'] or 'none'}; in the box's scheduled list: {booked}")
        if not booked:
            say("  The next programme is not in the box's scheduled list; nothing to chain. Stopping.")
            return

        def read_until_end(key, rec, limit_s):
            url, _ = p.wait_playable(rec)
            if url:
                readers[key] = stream_read(url, seconds=limit_s, stop_event=stop,
                                           label=key, read_timeout=60, sample_every=30)
        limit = mins_left * 60 + 15 * 60
        rec_a = p.recording(a["recording_id"]) if a.get("recording_id") else None
        if rec_a and rec_a.disk_id:
            threading.Thread(target=read_until_end, args=("current", rec_a, limit), daemon=True).start()
        b_pid = str(nxt.program_id)
        t_start_b = stop_a = None
        deadline = time.monotonic() + limit
        give_up = nxt.start / 1000 + 180          # wall clock: next should have started by now
        last_note = 0
        while time.monotonic() < deadline and (t_start_b is None or stop_a is None):
            if time.monotonic() - last_note >= 60:
                last_note = time.monotonic()
                say(f"  {dt.datetime.now().strftime('%H:%M:%S')} waiting: next started={bool(t_start_b)}, "
                    f"current stopped={bool(stop_a)}, current read "
                    f"{(readers.get('current') or {}).get('bytes', 'in progress')}")
            if t_start_b is None and time.time() > give_up:
                result_line("next recording started", False, "not started 3 min after its start time")
                break
            ev = p.wait_event(lambda m: isinstance(m.message, dict) and m.command in (
                MessageTypeIn.RECORD_PROGRAM_START, MessageTypeIn.RECORD_PROGRAM_STOP), 20)
            if not ev:
                continue
            m = ev[1].message
            if ev[1].command == MessageTypeIn.RECORD_PROGRAM_START and str(m.get("program_id")) == b_pid:
                t_start_b = now_utc()
                b["recording_id"] = m.get("id")
                p.track(recording_id=b["recording_id"])
                r["next_started_utc"] = t_start_b.isoformat()
                r["next_started_vs_programme_s"] = round(t_start_b.timestamp() - nxt.start / 1000, 1)
                result_line("next recording started", True, f"{t_start_b.astimezone():%H:%M:%S} "
                            f"({r['next_started_vs_programme_s']:+} s vs programme start)")
            if ev[1].command == MessageTypeIn.RECORD_PROGRAM_STOP and str(m.get("program_id")) == str(cur.program_id):
                stop_a = now_utc()
                r["current_stopped_utc"] = stop_a.isoformat()
                r["current_stopped_vs_programme_s"] = round(stop_a.timestamp() - cur.end / 1000, 1)
                result_line("current recording stopped", True, f"{stop_a.astimezone():%H:%M:%S} "
                            f"({r['current_stopped_vs_programme_s']:+} s vs programme end)")
        tb = None
        if b.get("recording_id") and t_start_b:
            rec_b = p.recording(b["recording_id"])
            if rec_b and rec_b.disk_id:
                tb = threading.Thread(target=read_until_end, args=("next", rec_b, 120), daemon=True)
                tb.start()
        if t_start_b and stop_a:
            r["overlap_s_by_events"] = round((stop_a - t_start_b).total_seconds(), 1)
            result_line("overlap between recordings (events)", r["overlap_s_by_events"] >= 0,
                        f"{r['overlap_s_by_events']} s (negative = gap)")
        if tb:
            tb.join(150)
        # let the current reader reach EOF (it ends when the recording stops)
        for _ in range(30):
            if "current" in readers and readers["current"].get("end"):
                break
            time.sleep(1)
        stop.set()
        time.sleep(2)
        ra, rb = readers.get("current", {}), readers.get("next", {})
        r["reader_current"] = {k: ra.get(k) for k in ("end", "bytes", "duration_s")} | {"ts": ra.get("ts")}
        r["reader_next"] = {k: rb.get(k) for k in ("end", "bytes", "duration_s")} | {"ts": rb.get("ts")}
        result_line("current recording's stream ended by itself (EOF)", ra.get("end") == "eof", str(ra.get("end")))
        ta_, tb_ = ra.get("ts") or {}, rb.get("ts") or {}
        if ta_.get("last_pcr_s") is not None and tb_.get("first_pcr_s") is not None:
            same_pcr_pid = ta_.get("pcr_pid") == tb_.get("pcr_pid")
            ov = (ta_["last_pcr_s"] - tb_["first_pcr_s"]) % PCR_WRAP
            if ov > PCR_WRAP / 2:
                ov -= PCR_WRAP
            r["overlap_s_by_pcr"] = round(ov, 2)
            r["same_pcr_pid"] = same_pcr_pid
            result_line("content overlap by the broadcaster's clock (PCR)", ov >= 0,
                        f"{ov:.2f} s ({'overlap' if ov >= 0 else 'GAP: content missing'}); "
                        f"same PCR PID in both files: {same_pcr_pid}")
            result_line("join without re-timing", same_pcr_pid and ov >= 0,
                        "both files carry the broadcast PCR, so the second can be joined at the first "
                        "packet past the first file's last PCR" if same_pcr_pid and ov >= 0 else
                        "time bases differ or there is a gap: needs a remux at the join")
    finally:
        stop.set()
        for x in (a, b):
            if x:
                p.stop_and_delete(x.get("program_id"), x.get("recording_id"))
        p.report["tests"]["boundary"] = r


def test_cleanup(p):
    heading("cleanup: things a previous run created")
    st = p.state
    say(f"  programmes {st['programs']}, recordings {st['recordings']}, series {st['series']}")
    for s in list(st["series"]):
        pid, link = s.split("|", 1)
        p.box.cancel_series(pid, link)
        p.untrack(series=s)
    for pid in list(st["programs"]):
        p.box.cancel_recording(pid)
        p.untrack(program_id=pid)
    time.sleep(5)
    if st["recordings"]:
        ids = list(st["recordings"])
        p.box.delete_recordings(ids)
        for i in ids:
            p.untrack(recording_id=i)
    result_line("done", True)
    p.report["tests"]["cleanup"] = {"done": True}


def test_scan(p):
    heading("scan: compare duplicate channel ids by reception and stream quality")
    chans = [c for c in p.box.dvb_channels.values() if c.is_recordable and c.channel_type.name == "Television"]
    if p.args.channels:
        wanted = [n.strip().lower() for n in p.args.channels.split(",") if n.strip()]
        chans = [c for c in chans if c.name.lower() in wanted or str(c.id) in wanted]
    elif not p.args.all_channels:
        names = [c.name for c in chans]
        chans = [c for c in chans if names.count(c.name) > 1]   # default: only names with several ids
    chans.sort(key=lambda c: (c.name.lower(), str(c.id)))
    say(f"  {len(chans)} channel ids to test, about {len(chans) * (p.args.seconds + 12) / 60:.0f} min")
    rows = []
    for c in chans:
        cur, _ = p.current_and_next(c)
        row = {"name": c.name, "id": str(c.id), "epg_id": c.epg_id, "hd": c.high_definition,
               "on_now": cur.title if cur else None}
        if not cur:
            row["result"] = "no programme in guide"
            rows.append(row)
            result_line(f"{c.name} ({c.id})", False, "no programme on now in the guide")
            continue
        t = None
        try:
            t = p.start_recording(c, cur, timeout=30)
            row["start_events"] = t["events_after_s"]
            if not t["ok"]:
                row["result"] = "record failed"
                result_line(f"{c.name} ({c.id})", False, f"record failed {t['events_after_s']}")
                continue
            rec = p.recording(t["recording_id"], wait_disk=15)
            if not rec or not rec.disk_id:
                row["result"] = "no file"
                result_line(f"{c.name} ({c.id})", False, "recording has no file")
                continue
            url, waited = p.wait_playable(rec)
            if not url:
                row["result"] = "never playable"
                result_line(f"{c.name} ({c.id})", False, "recording never became playable")
                continue
            row["waited_for_url_s"] = waited
            s = stream_read(url, seconds=p.args.seconds, read_timeout=15, label=str(c.id))
            ts = s["ts"]
            row.update({
                "first_byte_s": s.get("first_byte_s"), "bytes": s.get("bytes"), "end": s.get("end"),
                "bitrate_mbps": ts.get("bitrate_mbps_by_pcr"), "video": ts.get("video_codec"),
                "transport_errors": ts.get("transport_errors"), "continuity_errors": ts.get("continuity_errors"),
                "keyframes": ts.get("keyframes"),
                "streams": sum(len(v) for v in ts.get("pmt_streams", {}).values()),
            })
            good = bool(s.get("bytes")) and not ts.get("transport_errors") and not ts.get("continuity_errors")
            row["result"] = "clean" if good else ("no data" if not s.get("bytes") else "errors")
            result_line(f"{c.name} ({c.id})", good,
                        f"{row['video']} {row['bitrate_mbps']} Mbit/s, TEI {row['transport_errors']}, "
                        f"CC {row['continuity_errors']}, on now '{cur.title[:30]}'")
        finally:
            if t:
                p.stop_and_delete(t.get("program_id"), t.get("recording_id"))
            rows.append(row)
    # Recommendation per name: clean first, HD/H.264 first, then fewest errors, then highest bitrate
    best = {}
    for r in rows:
        if r.get("result") not in ("clean", "errors"):
            continue
        key = (r["result"] != "clean", r.get("video") != "H.264",
               (r.get("transport_errors") or 0) + (r.get("continuity_errors") or 0), -(r.get("bitrate_mbps") or 0))
        if r["name"] not in best or key < best[r["name"]][0]:
            best[r["name"]] = (key, r)
    say("\n  Suggested id per channel name:")
    for name in sorted(best, key=str.lower):
        r = best[name][1]
        say(f"    {name:22} {r['id']:>12}  {r.get('video')}, {r.get('bitrate_mbps')} Mbit/s, {r['result']}")
    groups = {}
    for r in rows:
        groups.setdefault(r["epg_id"], set()).add(r["id"])
    p.report["tests"]["scan"] = {"rows": rows, "suggested": {n: v[1]["id"] for n, v in best.items()},
                                 "ids_sharing_a_guide": {str(k): sorted(v) for k, v in groups.items() if len(v) > 1}}


TESTS = {
    "info": (test_info, False), "channels": (test_channels, False), "epg": (test_epg, False),
    "upnp": (test_upnp, False), "playback": (test_playback, False),
    "timers": (test_timers, True), "live": (test_live, True), "tuners": (test_tuners, True),
    "boundary": (test_boundary, True), "scan": (test_scan, True), "cleanup": (test_cleanup, True),
}
GROUPS = {"safe": ["info", "channels", "epg", "upnp", "playback"]}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("tests", nargs="+", help="tests to run: " + ", ".join(list(TESTS) + list(GROUPS)))
    ap.add_argument("--yes", action="store_true", help="allow tests that create/cancel/delete recordings")
    ap.add_argument("--terminal-id", help="box to use when the account has several")
    ap.add_argument("--box-ip", help="override the box IP used for DLNA URLs (e.g. 192.168.1.20)")
    ap.add_argument("--dlna-port", type=int, help="DLNA port if not reported (default 49152)")
    ap.add_argument("--channel", help="channel name for live/timers/boundary")
    ap.add_argument("--channels", help="comma-separated channel names for the tuners test")
    ap.add_argument("--region", help="channels: prefer ids whose guide region contains this, e.g. Sydney")
    ap.add_argument("--seconds", type=int, default=None,
                    help="live: how long to follow the stream (default 180); scan: seconds per channel (default 20)")
    ap.add_argument("--all-channels", action="store_true", help="scan: test every TV channel, not just duplicates")
    ap.add_argument("--pause", type=int, default=45, help="live: seconds to stop reading mid-stream")
    ap.add_argument("--max-wait", type=int, default=30, help="boundary: max minutes until the programme ends")
    ap.add_argument("--recording-id", type=int, help="playback: recording to use (default newest finished)")
    ap.add_argument("--report", default="probe_report.json")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    run = []
    for t in args.tests:
        run.extend(GROUPS.get(t, [t]))
    for t in run:
        if t not in TESTS:
            ap.error(f"unknown test '{t}'")
        if TESTS[t][1] and not args.yes:
            ap.error(f"'{t}' creates and deletes recordings on the box; add --yes to run it")
        if t in ("live", "boundary") and not args.channel:
            ap.error(f"'{t}' needs --channel")
    if args.seconds is None:
        args.seconds = 20 if run == ["scan"] else 180
    p = Probe(args)

    class Capture(logging.Handler):
        def emit(self, record):
            p.report.setdefault("pyfetchtv_warnings", []).append(
                {"utc": now_utc().isoformat(timespec="seconds"), "msg": record.getMessage()[:2000]})
    cap = Capture(level=logging.WARNING)
    logging.getLogger("pyfetchtv").addHandler(cap)

    def on_signal(signum, frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, on_signal)
    try:
        p.connect()
        if p.state["programs"] or p.state["recordings"] or p.state["series"]:
            say(f"NOTE: {STATE_FILE} lists items from an earlier run; run 'cleanup --yes' to remove them.")
        for t in run:
            try:
                TESTS[t][0](p)
            except KeyboardInterrupt:
                raise
            except SystemExit as err:
                result_line(t, False, str(err))
                p.report["tests"][t] = {"aborted": str(err)}
            except Exception as err:
                log.exception("test %s failed", t)
                result_line(t, False, f"{type(err).__name__}: {err}")
                p.report["tests"][t] = {"error": f"{type(err).__name__}: {err}"}
    except KeyboardInterrupt:
        say("\nInterrupted. Items still on the box are listed in probe_state.json; run 'cleanup --yes'.")
        p.report["interrupted"] = True
    finally:
        if p.client:
            p.save_report()
        p.close()


if __name__ == "__main__":
    main()
