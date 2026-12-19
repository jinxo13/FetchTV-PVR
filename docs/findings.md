# FetchTV-PVR: feasibility findings and plan

Notes from feasibility testing from 17 Dec 2026 against one Fetch Mighty (M616T), using a probe script
(pyfetchtv 0.6.0 for control, plain HTTP for the box's DLNA server; the script is not in this repository). Results that identify the test box (its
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
- **Null packets in every answer (found 18 Dec 2026).** Each answer starts with a null packet (PID 0x1FFF), and
  while a file is still being recorded the box puts another null packet before each block it sends: every
  1,048,476 bytes (5,577 packets) of an answer, and after each wait for new data near the write position. The
  broadcasts themselves carry none (a finished 128 MB file had no other null packet). With the null packets
  dropped, an answer from offset B is the file's data from B, byte for byte, finished or growing; a request
  without a Range header has one more null packet at the start. A Range that does not start on a packet
  boundary gets garbled data. The partial packet that ends most files is never sent, though the reported
  size counts it. So: always request an open-ended range from a packet boundary, drop null packets, and count
  offsets in data bytes (a finished file's data size is its reported size rounded down to whole packets, less
  one packet). Before this, live TV's resume after an early end could repeat or skip a packet.
- No DLNA time seek (`TimeSeekRange` ignored). DLNA flags: byte seek yes, connection stalling yes.
- Finished-recording download speed: about 284 Mbit/s.
- The DLNA tree has only `Recordings` and `Movies` (empty). In-progress items have `size="-1"`.

## Tuners

- `tuners_available=3`, `max_recordings=6`. Recording works per multiplex: 5 recordings on 3 multiplexes
  worked (ABC TV + ABC Kids + ABC NEWS share one). A 4th multiplex was refused (`RECORD_PROGRAM_FAILURE` in
  0.7 s). The box's own TV uses a separate tuner.
- That was measured with the box in standby. On 18 Dec 2026, with the box awake and recording one programme
  itself, it took recordings on only **two** multiplexes: a third was refused (`RECORD_PROGRAM_FAILURE`) or,
  more often, accepted and then never recorded (its file stays 404, with no failure event). Live TV therefore
  stops channels nobody is watching before it books another, waits for a channel's release before booking it
  again, and gives up on a recording that is not playable after 15 s.
- 19 Dec 2026, box awake and showing live TV, recording nothing itself, no other service holding a recording:
  test bookings of the programme on now on one channel of each of the 7 multiplexes. Every booking was accepted
  and listed within 2 s, but only **two** multiplexes recorded (playable in 4 s); the other five stayed 404 for
  30–45 s with no failure event. That included the multiplex the TV itself was showing. The two that worked
  were the multiplexes of the last live recordings made some minutes earlier, which suggests the box keeps
  tuners on multiplexes after their recordings are cancelled and deleted, and records only on those until
  something releases them. Restarting the box (power off and on) cleared it: afterwards every multiplex
  recorded, playable in 3–7 s (once 16 s). Front-ends should treat "listed but still 404 after ~15 s" as a
  failed booking and say so (stop and delete it) rather than wait.
- After a power cycle the box's DLNA server is back within a minute or two, but it answers nothing on the
  control websocket (no PONG, no replies to bookings, which are simply lost) for about 10 minutes; it sends one
  NOW_PLAYING as it boots. pyfetchtv recovers by itself: it keeps pinging, and the first PONG from an unknown box
  makes it send ARE_YOU_ALIVE. For the first couple of minutes after that, bookings were unreliable (one never
  listed, one listed but never recorded); after that all worked.
- **Lost messages and lockups (19 Dec 2026).** With FetchTV-PVR in use the box sometimes stopped recording and
  could not show channels until it was restarted; FetchTVWeb alone has not done that. No log of such a lockup was
  kept, so the cause is not proven, but the code had ways to leave recordings running. The control websocket
  drops now and then (three times in the PVR's first 20 minutes after a restart; FetchTVWeb, on the same account,
  three times in a day, once two minutes after the PVR connected: the two may disconnect each other). pyfetchtv's
  `send_message` returns False when the socket is closed, but `cancel_recording` and `delete_recordings` drop
  that, so a cancel or delete sent then is lost silently; the PVR forgot the recording anyway, which then ran on to
  the end of its programme plus padding, holding a tuner, and stayed on the box. A booking the box confirmed after
  the 10 s wait was also left running, and listed as the user's. Now live TV keeps a recording until the box
  confirms deleting it (`PENDING_DELETE_RECORDINGS_BY_ID_SUCCESS`, which pyfetchtv passes on as
  `RECORDINGS_DELETE` without marking the recordings pending delete) and releases it again every 30 s; it looks
  for an unconfirmed booking until the programme ends; and after a booking that never records it starts no new
  channel for two minutes. The box's `RECORDINGS_UPDATE` carries its active recordings, so a stopped recording
  leaves `recordings.active` with its stop event.
- Channels on the same multiplex have identical PAT programme lists, which can be used for tuner planning.
- **Leftover bookings and missed updates (19 Dec 2026).** A booking for a programme that has not started yet
  (live TV books the next programme two minutes before the current one ends) is answered with `RECORD_PROGRAM_CANCEL`
  when it is cancelled, while a recording under way gets `RECORD_PROGRAM_STOP`. The box makes no file for such a
  booking, so a delete of it is answered with a `PENDING_DELETE_RECORDINGS_BY_ID_SUCCESS` that lists nothing;
  pyfetchtv still lists the booking, and FetchTV-PVR kept sending the delete every 30 s until it learnt to count a
  booking cancelled before it started as gone once its delete has been sent. After FetchTVWeb's message connection
  dropped and came back 5 s later, the box's next update (a recording stopping, 24 s after the reconnect) did not
  reach it, though later ones did, so it showed that recording as still under way while the box was recording
  nothing; pyfetchtv now asks each box for its whole state and future recordings after a reconnect. Each message
  names its `sender`: the box's terminal id for the box's own messages, and `<account id>|<client id>` for commands
  from another app on the account, which every other app receives too. Whether a box's reply names the app that
  asked is not known, as pyfetchtv reads only the sender and the message.

## Control API (pyfetchtv) timings

- Login about 0.13 s, box found about 1.1 s, ping round trip about 0.04 s.
- Book a future programme: `RECORD_PROGRAM_SUCCESS` about 1.4 s. Cancel: `RECORD_PROGRAM_CANCEL` about 0.7 s.
- Dropped connections (20 Dec 2026). The websocket to Fetch drops often and usually reconnects within seconds;
  pyfetchtv (since 0.7.4) then asks each box for its whole state (`I_AM_ALIVE`). Before 0.8.0 that made a **new box
  object**, and only the new copy followed the box's messages: a service that kept the first copy saw no new
  recordings after a reconnect (live TV's confirmed booking was missing from `recordings.items`, a `KeyError` on its
  DLNA address, and the recording was left on the box untracked). The box also sends nothing for what happened while
  the connection was down, so a cancel or stop it carried out then never arrived. Since 0.8.0 pyfetchtv updates the
  same box in place and publishes the differences as the usual messages (`RECORD_PROGRAM_STOP`, `CANCEL`, `SUCCESS`,
  `START`, `RECORDINGS_DELETE`, series added or cancelled), then `BOX_FOUND`; and each command returns `False` when
  it was not sent (it is not sent later). The service raises `NotSent` for those: live TV fails a booking at once
  (chaining to the next programme retries), leaves a release to the 30 s sweep, and the NextPVR API reports the
  failure. A user's delete that was sent but that the box still ignores 30 s later, when it next resends its state,
  is shown again so it can be retried. A confirmed recording is waited for up to 10 s to be listed; one never listed
  counts as unconfirmed, and is removed once the box lists it.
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
  `static.fetchtv.com.au/v4/images/?image_url=...&size=WxH` (webp). Checked again 19 Dec 2026: `programslist`
  returns the same fields whatever `extended` or `fields` asks for, its `catchup` part was empty, detail paths
  (`/v2/epg/program/<id>` and similar) are 404, the VOD catalogue is Fetch's store, and neither the box's recordings
  nor its DLNA items (no `albumArtURI`) carry a picture. The guide has no movie genre (movies come as Comedy,
  Action & Adventure, Similar...) and `flags` does not mark them; season/episode numbers and length are the hints.
  Pictures come from TMDB instead (`fetchtv_pvr/artwork.py`). Jellyfin's NextPVR plugin always asks for a
  recording's picture with `channel.show.artwork&prefer=landscape&name=<title>`, and for guide programmes only with
  its `GetEpisodeImage` setting on (poster, plus a landscape backdrop; a listing's `deferredartwork` URL replaces
  the backdrop). The plugin sets `GetEpisodeImage` itself at each session start from the backend's
  `setting.get&key=/Settings/General/ArtworkFromSchedulesDirect` ("true" turns it on), so the server answers "true"
  when TMDB artwork is configured. Jellyfin's XMLTV reader takes a programme's `<icon src>`. In a first test about
  60% of guide titles matched TMDB exactly; misses were mostly infomercials, filler and local specials, plus
  spelling and naming differences (British spellings, a leading "The", "Name's Show" prefixes, run-together words)
  that the looser second comparison now covers. Some spin-offs have no TMDB entry of their own (a season of the
  parent show): those need a correction.
- **What Jellyfin reads about a programme** (from the sources of its NextPVR plugin and XMLTV reader, checked
  19 Dec 2026). Both set movie, kids, news and sport from genres matched exactly (case aside) against lists in their
  settings: the plugin's defaults are Movie/Film, Kids/Children, News, and Sports with some sport names; for XMLTV the
  lists are per guide provider. The plugin marks every listing a series unless it is a movie. It reads `year`
  (production year), `original` (original air date), `significance` (containing "Premiere" or "Live"), `firstrun`
  (repeat) and `deferredartwork` (backdrop) from a listing, and `genres`, `year` and `original` from a recording; it
  has no field for a star rating, and makes its picture addresses itself. The XMLTV reader takes `<date>` (four to 14
  digits, so `2008` works and `2008-10-10` does not) as the production year, every `<category>` in the preferred
  language (or all, if none is in it), `<image type="backdrop|still">` for the backdrop and thumbnail, and
  `<icon src>` for the picture. It never gives a community rating: it parses the part of a `<star-rating>` value
  from the `/` on ("/10"), which fails. The server now adds, from what TMDB has kept: "Movie" and the year for a
  programme matching a TMDB movie (no season or episode numbers and at least 75 minutes, or a match chosen by the
  user), TMDB's genres, TMDB's overview where Fetch has no description, and in XMLTV a backdrop. Possible later:
  TMDB's episode details (air date, still) for `original`, a thumbnail and a better repeat flag.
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

Still needed (19 Dec 2026): return whether a message was sent from the box's commands (`cancel_recording`,
`delete_recordings`, `record_program`), so a lost one can be sent again at once; and mark the recordings in a
`PENDING_DELETE_RECORDINGS_BY_ID_SUCCESS` as pending delete. Made on pyfetchtv's `device-id` branch (not
released yet): `FetchTV(device_id=...)`. Every pyfetchtv client sent `X-FTV-DeviceID: xxxx` at login, so FetchTVWeb
and FetchTV-PVR looked like one device to Fetch, which may be why their message connections dropped; the PVR now
sends its own id. Whether that stops the drops is still to be seen.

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

## Phase 2 results (18 Dec 2026)

Built the NextPVR backend (`NEXTPVR=true`) and tested it on the box, through the API directly and from
Jellyfin 12.4 with its NextPVR plugin (version 15):

- **Clients and ids.** Jellyfin's plugin uses the v5 JSON API: `session.initiate`/`session.login` (md5 of
  `:` + md5(PIN) + `:` + salt), `setting.list`, `channel.list`, `channel.listings`, `recording.list`
  (`filter=ready|pending`), `recording.lastupdated` (polled), `recording.save`/`delete`,
  `recording.recurring.list`/`save`/`delete`, and `/live?channeloid=` or `/live?recording=` with the session id.
  It reads every id as a 32-bit integer, but Fetch's ids are far larger (programme ids about 4e10, recording
  ids about 1e15, channel ids about 1e10), so the server numbers them itself and keeps the numbers in
  `data/nextpvr-ids.json`. Kodi's pvr.nextpvr add-on uses the XML form of the same API: not supported yet.
- **Recordings list.** The box's list includes recordings deleted earlier (`pendingDelete`), live TV's own
  temporary ones, cancelled bookings (still listed, with a start in the future) and occasionally one with no
  data (size 0). The first three are hidden; the empty one is reported as failed (Jellyfin hides those).
  Series tags and recordings name a Fetch channel id that is often not the lineup's id for that channel; they
  are matched to the lineup through the guide channel (epg id).
- **Recordings in progress.** The box gives a recording no size until it ends (0 while it records), and
  Jellyfin listed such a recording under Recorded but could not play it. Tested: the proxy answers its ranges
  with the in-progress size (about 4 TB), so ffprobe, after reading the start, seeks to near that end to measure
  the duration. For a range past the data it has, the box answers 206 and then sends only null packets, a few
  KB a minute, and never ends the answer; the proxy drops null packets, so ffprobe waits for ever (once the
  recording has ended, the same request gets 416). With seeking off (`-seekable 0`) the same probe finishes in
  0.1 s. `filter=ready` therefore lists finished recordings only; one being recorded shows as recording in the
  guide and appears once it ends. Playing one while it records would need the proxy to stop offering ranges
  for it (no `Accept-Ranges`/`Content-Range`), so players treat it as a stream that cannot seek.
- **Scheduling.** `recording.save` books the programme on the box (`RECORD_PROGRAM_SUCCESS` in about 1 s); the
  box fills in the padded start and end only when the recording starts. `recording.delete` of a scheduled
  recording cancels it; of a running one stops it (`RECORD_PROGRAM_STOP` in about 1.5 s) then deletes it; of a
  finished one deletes it. A cancelled booking stays in the box's list.
- **Series.** `recording.recurring.save` with a programme that has a `series_link` tags the series on its
  channel; `SERIES_TAG_LIST` confirms it within about 1 s, and the box then books only the next episode, a few
  seconds later. Cancelling the tag (`DISABLE_SERIES_TAG` with a programme id of the series) also cancels the
  booked episode. Jellyfin's "record series" sends recurring type 2 (all episodes on this channel), which is what
  a Fetch series tag does; the timeslot and any-channel kinds are refused.
- **Playback** of the box's recordings goes through the server (see the null packets under Stream details), so
  seeking works and every range is exact; Jellyfin direct-plays them. Live TV through the plugin worked like
  the HDHomeRun tuner, with about 10 s to open (most of it Jellyfin probing).
- A recording that live TV made and the user then schedules is kept: live TV's clean-up leaves it.

## Live TV start-up time (18 Dec 2026)

Measured with jellyfin-ffmpeg's ffprobe against the server, and with Jellyfin's NextPVR plugin (15–20 s from
pressing play to a picture before the changes below):

- **Where the time goes.** Jellyfin opens the plugin's stream, waits a fixed 3 s, then probes with
  `ffprobe -analyzeduration 3000000 -probesize 1G`. Booking takes about 2.2 s; the box then takes 0.5–4 s more
  before the new recording returns data (the 404 period). The probe reads 3 s of stream, which arrives in real
  time. Only then does the player open its own connection, which also has to read seconds of stream before
  it plays. Jellyfin sometimes reuses an earlier probe of the channel and skips it.
- **Keyframes.** On the channels checked, the video has a keyframe about every 1.1–1.3 s, each marked with the
  random access indicator in the adaptation field and carrying an SPS. A recording does not start at one:
  its first second or so cannot be decoded.
- **Data streams.** Some services carry a private-sections stream (stream type 5, broadcaster app data) that
  ffmpeg cannot identify. With its default settings ffprobe then reads 7 s of stream instead of 5 s (8.6 s
  against 4.3 s of real time on one channel). Jellyfin's explicit 3 s window is not affected.
- **Changes made.** The server takes data streams (types 0x05, 0x0A–0x0D, 0x86) out of the PMT and drops their
  packets; it starts every viewer at a keyframe (after copies of the latest PAT and PMT); and it keeps the last
  6 s of each live channel from a keyframe, so a viewer joining a running channel (Jellyfin's player after its
  probe, a second client, a quick return to the channel) gets them at once. Default ffprobe as the first
  viewer: 10.6 s → 8.4 s; joining a running channel: 8.0 s → 0.1 s; 0 continuity errors.
- **Not changeable here:** Jellyfin's 3 s wait, the booking, the box's 404 period and the 3 s probe window.
- **Measured after the changes (19 Dec 2026).** Four channels started cold the way Jellyfin does (open, probe
  after 3 s with its command): booking 1.4–2.8 s, first data 6.5–7.8 s, probe done 9.5–10.9 s, so first data
  plus Jellyfin's 3 s window. A probe of a channel already running took 0.0–0.1 s. Jellyfin's own log
  for Jellyfin Media Player (which plays the stream directly, no transcode) agrees: "Live tv media info probe
  took" 9.5–16 s cold, 3.0 s joining a running channel, ~0 s when it reused a cached probe; the picture
  followed within about a second. A NextPVR API call takes milliseconds and scheduling about 1.4 s (the box's
  booking), so the protocol is not what is slow. A Jellyfin plugin that declared the streams and skipped the
  probe would save at most the 3 s window; the box's 6.5–8 s before first data is the same for any client.
- **Sessions after a restart.** The plugin keeps its session id (it stores one in its settings) and does not
  always log in again when the server restarts; with sessions only in memory, live TV then got 401 until it
  did (seen once only after restarting Jellyfin). Logged-in sessions are now kept in
  `data/nextpvr-sessions.json` (owner-only, dropped when the PIN changes).

## Proxy architecture (planned)

Single container, Python (asyncio), built on pyfetchtv:

- **Fetch control:** pyfetchtv: guide, bookings, events, scheduled-list refresh.
- **Channel manager:** scan, region inference, ID choice, channel numbers, multiplex groups.
- **Tuner planner:** at most 3 multiplexes and 6 recordings; protect scheduled recordings.
- **Stream layer:** DLNA proxy: PAT rewrite, header clean-up, reconnect on early EOF, PCR join.
- **Live sessions:** record now, follow, chain the next programme, share between viewers, delete when idle.
- **Front-ends:** HDHomeRun API, `/guide.xml` (XMLTV from Fetch: same channel IDs and numbers as the
  lineup, episode-num xmltv_ns and on-screen, categories, logos, +1000 offsets), the NextPVR API (phase 2,
  JSON; XML for Kodi still to do), web UI.

Never commit credentials (`ACTIVATION_CODE`, `PIN` in `.env`). The README should say: not affiliated with
Fetch TV, uses an unofficial API, tested on Mighty M616T only.
