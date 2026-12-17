# FetchTV-PVR: feasibility findings and plan

Notes from feasibility testing from 17 Dec 2026 against one Fetch Mighty (M616T), using `tools/probe.py`
(pyfetchtv 0.6.0 for control, plain HTTP for the box's DLNA server). Results that identify the test box (its
address, region and channel ids) are kept out of git, in `docs/local/`.

## Goal

A Docker app that makes a stock Fetch box look like a standard PVR backend:

- **Phase 1:** HDHomeRun-compatible tuner (`discover.json`, `lineup.json`, `lineup_status.json`,
  `/auto/v<ch>`) plus an XMLTV guide built from Fetch's guide. Live TV, timeshift and the media server's
  own DVR in Jellyfin, Plex, Emby and Channels DVR.
- **Phase 2:** a NextPVR-style API so Jellyfin, Kodi and Emby can schedule Fetch-side recordings, use series
  recording and browse the box's recordings library (existing recordings included), played from the box.
- **Two ways to use it, chosen by the user (decided 18 Dec 2026).** Each front end has its own on/off setting
  (planned `HDHOMERUN`, `NEXTPVR`), and each media server is pointed at one of them:
  - *NextPVR backend:* recordings live only on the Fetch box; the media server schedules them there and plays
    them from there. Not possible for Plex, which only supports tuners with its own DVR.
  - *Tuners only (HDHomeRun):* the media server records with its own DVR and keeps the recordings itself; the
    box's copy is temporary and deleted when the stream ends. One lasting copy either way, unless the same
    programme is also scheduled on the box.
  For Plex, FetchTV-Helpers can still copy box recordings into a library folder; a WebDAV "recordings folder"
  served from the box without copying is a possible later addition.
- **Deleting in NextPVR mode (decided 18 Dec 2026):** the user can delete any recording on the box from their
  media server, including ones the box made itself. Only an explicit delete from the user does this; the
  service's own automatic clean-up still never touches recordings it did not make.
- **Setting up:** each media server uses one front end. In Jellyfin, NextPVR mode means installing the NextPVR
  plugin and pointing it at this server (no tuner and no XMLTV guide added); tuner mode means adding the
  HDHomeRun tuner and XMLTV guide. Adding both to one Jellyfin would show every channel twice. Kodi uses its
  pvr.nextpvr add-on; Plex can only use tuner mode.
- **Web UI:** replaces FetchTVWeb for setup: channel scan, choosing IDs, channel numbers and status.

Related repos: `jinxo13/pyfetchtv` (Fetch cloud API), `FetchTV-Helpers` (UPnP/DLNA download),
`FetchTVWeb` (current Flask UI). HDFetchRun (fetchtv-info) replaces the box firmware instead; not used here.

## How live TV works (proven)

Live TV = record the programme on now and stream the growing file:

1. `box.record_program(RecordProgramParameters(channel_id, epg_program_id, program_id))` for the current
   programme. **Never** use `record_channel`/`play_channel`, because they change the TV picture on the box.
2. `RECORD_PROGRAM_START` arrives about 1.4 s later. The stream URL is `recording.dlna_url + ".mpg"`
   (for example `http://<box-ip>:49152/web/<disk_id>.mpg`). It returns 404 for 1–5 s, then serves data.
3. Record command to playable: about 6 s (sometimes about 3 s). The reader follows about 5 s behind the
   box's write position.
4. While recording: chunked transfer, keep-alive, no Content-Length. The connection stays open while the
   file grows. Range requests work (`206`, `Content-Range: bytes N-4398046510079/4398046510080`, which is
   the in-progress size marker). Several readers can read at once.
5. **Pause works on the box connection:** 45 s without reading, then it resumes and catches up (16 MB in
   5 s). Rewind = Range request to an earlier offset.
6. **Never request a Range past the written end** (returns a trickle, 1.5 KB in 15 s).
7. Stop: `cancel_recording(program_id)` gives `RECORD_PROGRAM_STOP` in about 1 s. Then
   `delete_recordings([id])`, about 0.2 s. **Deletes look soft:** the URL still returned 200 afterwards.
   Watch the box's free space while testing.

## Chaining to the next programme (proven)

- The box ignores the requested lead/lag. The next recording starts at programme start (about -2 s). The
  current one stops between +60 s and +240 s after programme end. Overlap 1–4 min.
- Both files carry the broadcaster's PCR on the same PID, so **join without re-timing**: switch at the first
  packet in the next file whose PCR is past the last PCR of the current file.
- The current stream ends with a clean EOF when the recording stops. **But one stream hit EOF 2.5 min
  before the recording stopped** (possibly caused by FetchTVWeb browsing at the same time). On EOF, check
  that the recording is no longer active. If it is still active, reconnect with `Range: bytes=<offset>-`.
- Booking the next episode of the **same series** while recording gave no `RECORD_PROGRAM_SUCCESS` (only
  unknown `'frag': 'MESSAGE'` frames), but it was booked. Always confirm against the box's scheduled list.

## Stream details

- One channel per recording, but the **PAT still lists every service on the multiplex** (7–16 programmes),
  so rewrite the PAT to a single programme.
- HD channels: H.264. Some SD channels: MPEG-2, which most clients have to transcode; other SD channels are
  H.264 too. Prefer the HD/H.264 IDs.
- No TDT/TOT (broadcast clock) in recordings; use PCR for timing.
- Responses: upper-case headers, `Connection: close` on finished files, no `Accept-Ranges` (but Range
  works), **random future `Last-Modified`** (don't pass it on).
- **Bounded ranges are truncated to whole 188-byte packets** (`bytes=0-1023` gave 940 bytes, then the
  connection broke). Use open-ended or 188-aligned ranges only.
- No DLNA time seek (`TimeSeekRange` ignored). DLNA flags: byte seek yes, connection stalling yes.
- Finished-recording download speed: about 284 Mbit/s.
- The DLNA tree has only `Recordings` and `Movies` (empty). In-progress items have `size="-1"`.

## Tuners

- `tuners_available=3`, `max_recordings=6`. Recording works per multiplex: 5 recordings on 3 multiplexes
  worked (ABC TV + ABC Kids + ABC NEWS share one). A 4th multiplex was refused (`RECORD_PROGRAM_FAILURE` in
  0.7 s). The box's own TV uses a separate tuner.
- Channels on the same multiplex have identical PAT programme lists, which can be used for tuner planning.

## Control API (pyfetchtv) timings

- Login about 0.13 s, box found about 1.1 s, ping round trip about 0.04 s.
- Book a future programme: `RECORD_PROGRAM_SUCCESS` about 1.4 s. Cancel: `RECORD_PROGRAM_CANCEL` about 0.7 s.
- Series add and cancel: confirmed by **`SERIES_TAG_LIST`** (about 1.2 s), not `SERIES_ADDED`/`SERIES_CANCELLED`.
  pyfetchtv's cached scheduled list goes stale, so re-request it after changes.
- `SERIES_TAG_LIST` (confirmed live 17 Dec 2026): `message.data` is a plain list of series tags with keys
  `id`, `name`, `channelId`, `channelName`, `channelNumber`, `episodesToKeep`, `leadTime`, `lagTime`,
  `latestSeason`, `latestEpisode`, `modifiedDate`, `pinned`, `priority`, `seasonsVal`. The box answers an
  outgoing `SERIES_TAG_LIST` request with it, and sends it about 4 s after a series is tagged or cancelled.
- `RECORDINGS_UPDATE` is a batch (`data.recordingUpdates`) that mixes series and recording updates; each
  update has `eventName` and either `seriesTag` or `recording`. Tagging a series sent `SERIES_TAG_MODIFIED`
  (the other tags), `SERIES_TAG_SET`, then `SERIES_TAGS_RESCHEDULED`; then a separate batch with
  `RECORD_PROGRAM_SUCCESS`, `RECORDING_START_END_ADJUSTED`, `RECORDING_LEAD_TIME_MODIFIED`,
  `RECORDING_LAG_TIME_MODIFIED` for the booked episode. Cancelling the tag sent `RECORD_PROGRAM_CANCEL`
  (`silentNotification: true`) then `SERIES_TAG_CANCELLED` in one batch: cancelling the tag also cancels
  its booked episodes. Recordings carry `seriesCRID`, `programCRID`, `epgProgramId`, `flags`, `channelNumber`.
  pyfetchtv used to read only the first/last update and raised `KeyError` on these; fixed to process each.

## Guide (Fetch)

- 2.1–6.4 days ahead (most channels about 6), no gaps or overlaps, 11.5k programmes.
- Completeness: synopsis 99.9%, genre 92%, series_link 83%, episode title 82%, episode number 77%.
- Programme fields (by name in `__meta__.program_fields`): id, title, start, end, synopsis_id, rating,
  warnings, flags, genre, series_link, episode_title, series_no, episode_no, series_id, program_id,
  series_crid, program_crid, episode_id, team1, team2, match_id, competition_id, sport_id, hashed_program_id.
- No programme artwork. Channel logos come from
  `static.fetchtv.com.au/v4/images/?image_url=...&size=WxH` (webp).
- ~~No channel numbers~~ (corrected 17 Dec 2026): each `dvbChannels` entry in the box's `I_AM_ALIVE` data has
  `number` (the channel number the box shows, which is not always the broadcast channel number) and
  `source.dvb.triplet` = `original_network_id:transport_stream_id:service_id`.
  The transport stream id identifies the multiplex (tuner planning); the service id is the programme number
  in the recording's PAT (confirmed: the triplet's service id is the PAT programme that leads to the PMT). Also `primary`,
  `visible`, `regions`. pyfetchtv exposes these on `Channel`.
- Ratings (`rating`): 0, 20, 40, 60, 65, 70 by frequency 3602/3810/3000/828/253/9, read as unclassified, G,
  PG, M, MA15+, AV15+ (inferred, not confirmed).
- `flags` is a bit field (common values 0x10403, 0x10001, 0x30433, 0x593); meaning still unknown.
- Guide regions per epg id come from `client.epg_channels[epg_id].regions` mapped via `client.epg_regions`.

## Channel selection (automatable)

The box lists several ids for many channels: other transmitters and neighbouring regions, plus 20/40-prefixed
duplicates. Many cannot be received where the box is. Candidates come from `box.dvb_channels`. For each ID, do
a 20 s test recording:

- Instant `RECORD_PROGRAM_FAILURE`: not tunable. Mostly the 20/40-prefixed duplicates.
- Accepted but never playable (404 for the whole 45 s): nothing received. Not always reception: on the test box
  some silent services sat on multiplexes whose other services worked in the same scan, and one that worked on
  one day was silent the next. So such a service sent nothing at the time (off air, or the box's details for it
  are stale).
- Some ids (including some SD duplicates and unnamed "Unknown Channel" ids) have no guide programme, so they
  cannot be booked, nor watched through this service.
- Otherwise check transport errors, continuity errors and codec. Every working id on the test box was clean.

Group IDs by `epg_id` (same service from different transmitters) and by name with "HD" ignored (regional and
HD/SD variants). Prefer: not tagged only for other regions > clean > the box's HD flag > H.264 > lowest number.
The codec does not mark HD (many SD channels are H.264). Some different ids carry the same programme stream
(e.g. a network's capital-city and regional affiliates); the scan does not detect that yet.

### Guide regions (checked 18 Dec 2026, read-only)

- `client.epg_regions` lists 45 regions nationally as (state, location), e.g. 28 = NSW Sydney, 19 = VIC
  Melbourne, 10 = SA Adelaide. Two are odd ones: 22 "Fetch TV" and 45 "FetchTV".
  `client.epg_channels` has 741 guide channels for all of Australia, each with its region ids.
- `box.dvb_channels` holds only the box's own ids (62 TV and 18 radio on the test box), each with its own
  `regions` list: the regions around the box, not the whole country. A box elsewhere has different ids.
- Region tags say where a service is meant for, not whether the box receives it. On the test box every tagged
  TV id included the box's region, so a majority vote finds the region easily, but filtering by region barely
  narrows the list: an id the box could not receive was tagged with its region too.
- Some ids have no region at all, including a working HD channel, so a filter that requires a region tag would
  drop good channels.
- A narrower tag (only the box's region) often marks the local transmitter, but not always.
- Conclusion: a region setting can only break ties. Reception has to be tested (the scan).

### Channel scan (built 18 Dec 2026: `python -m fetchtv_pvr scan`)

- Automates the procedure above; a full scan of 60 TV ids took about 22 minutes (about 40 working, 10
  refused at once, 5 never playable, 5 with no guide programme on the test box). Bitrates 0.9–7.2 Mb/s.
- Recording start times (`startDate`, `record_start`) are epoch milliseconds, as FetchTVWeb uses them.
- Region inference needs many working ids: with only one channel working, neighbouring regions tie. The
  report says when the region is uncertain.
- Against a hand-made list the scan chose the same id for most channels; where it differed, both ids worked
  and the choice was between transmitters or affiliates with the same region tags (the lower number wins).

## HDHomeRun discovery (18 Dec 2026)

- UDP port 65001, libhdhomerun's packet format: type and length (big-endian), TLV fields (one- or two-byte
  lengths), CRC-32 (zlib) little-endian. The server answers discover requests for a tuner, any device or its own
  id with device type, device id, tuner count, base URL, lineup URL and device auth.
- libhdhomerun rejects device ids that fail its checksum (nibbles alternately looked up and XORed). Phase 1
  ids (a hash of the terminal id) could fail it; ids now have the last digit set to pass, so after upgrading,
  media servers see a new tuner once and it must be added again.
- Docker's bridge network does not pass broadcasts to containers, so the Compose file uses host networking.

## pyfetchtv changes needed

All five were made on pyfetchtv's `pvr-support` branch (17 Dec 2026), with tests:

1. Parse `SERIES_TAG_LIST` and keep `recordings.series` up to date; emit series added and cancelled events.
2. Public method to request the scheduled list (`send_future_recordings`) and wait for it.
3. Read guide fields by name from `program_fields`. Field 14 is named `program_id` in the live data, but
   pyfetchtv calls it `epg_program_id` and reads it by position.
4. Expose `series_crid`, `program_crid` and `flags` (decode new/repeat/live for "new episodes only").
5. Log the type and contents of unknown messages (the empty `'frag': 'MESSAGE'` frames). These may come from
   another client on the same account.

## FetchTV-Helpers

- `is_recording()` looks for Content-Length == 4398046510080, but a plain GET of an in-progress recording is
  chunked with no length. DLNA `size="-1"` is a better signal. Verify this.

## Open questions (test before or during phase 1)

1. Does recording, and the DLNA server, work while the box is in **standby**?
2. Behaviour while someone is watching the box's own TV or using Fetch apps.
3. Do the soft-deleted live recordings use disk space, and are they purged automatically?
4. Jellyfin and Plex tuner start timeouts with a 3–6 s start. Send the TS header packets early.
5. What the `flags` field in the guide means (new/repeat/live).

## Phase 1 results (17 Dec 2026)

Built and deployed (Docker, port 5004); tested with curl/ffprobe and Jellyfin 12.4:

- Tune to first byte about 1.6 s after the HTTP request (booking ~1.5 s), picture in Jellyfin about 7 s.
- Rewritten PAT has only the channel's service; 0 continuity errors within a recording.
- Chaining (one news channel across the 23:00 programme change): next booked at 22:58, the old recording stopped at
  23:01:26, the join by PCR showed no PCR jump. Before the fix: a 23.6 s stall (the box stops writing some
  time before it closes the connection) and 3 continuity errors at the join (each file numbers its own
  packets). Fixed by giving a stopped recording 2 s to drain and restamping continuity counters after a join.
- After the fix (deployed container, 11 min each on two channels at once, both tuners, each
  across a programme boundary): 0 continuity errors, 0 dropped bytes, no stalls after the first 3–5 s.
  Idle channels released and deleted all four recordings 20 s after the viewers left.
- Killing the server leaves its recording; the state file let the next start cancel and delete it.
- Jellyfin needs no channel mapping: XMLTV channel ids are the lineup's GuideNumbers.

## Proxy architecture (planned)

Single container, Python (asyncio), built on pyfetchtv:

- **Fetch control:** pyfetchtv: guide, bookings, events, scheduled-list refresh.
- **Channel manager:** scan, region inference, ID choice, channel numbers, multiplex groups.
- **Tuner planner:** at most 3 multiplexes and 6 recordings; protect scheduled recordings.
- **Stream layer:** DLNA proxy: PAT rewrite, header clean-up, reconnect on early EOF, PCR join.
- **Live sessions:** record now, follow, chain the next programme, share between viewers, delete when idle.
- **Front-ends:** HDHomeRun API, `/guide.xml` (XMLTV from Fetch: same channel IDs and numbers as the
  lineup, episode-num xmltv_ns and on-screen, categories, logos, +1000 offsets), web UI; later NextPVR API.

Never commit credentials (`ACTIVATION_CODE`, `PIN` in `.env`). The README should say: not affiliated with
Fetch TV, uses an unofficial API, tested on Mighty M616T only.
