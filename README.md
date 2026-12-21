# FetchTV-PVR

Makes a stock Fetch TV box (tested on a Fetch Mighty, M616T) look like an **HDHomeRun network tuner** with an
**XMLTV guide**, so Jellyfin, Plex, Emby and Channels DVR can show its free-to-air channels: live TV, the guide
and the media server's own DVR. It can also be a **NextPVR backend**, so Jellyfin shows the box's own recordings,
plays them from the box, and schedules recordings and series on the box.

> Not affiliated with Fetch TV. It uses Fetch's unofficial API through
> [pyfetchtv](https://github.com/jinxo13/pyfetchtv), and has only been tested on a Mighty (M616T).

## How it works

The box has no live stream a client can open, but it can record, and its DLNA server serves a recording while it
is still being written. When a client tunes a channel, FetchTV-PVR asks the box to record the programme on now
and streams the growing recording (about 3–7 seconds to the first picture). Before the programme ends it books the
next one and joins the two recordings on the broadcaster's clock (PCR), so viewing carries on across programmes.
Viewers of the same channel share one recording. When the last viewer leaves, the recordings it made are
cancelled and deleted after `IDLE_SECONDS`. It never changes what is on the TV.

Before sending a live booking, the server saves the request in `data/state.json`. If the last viewer leaves
during a programme change, cleanup waits for the in-flight request. Unconfirmed requests are checked against
the box on exit, at startup and during periodic cleanup. Without a confirmed recording ID, recovery requires
a unique new recording for the same box, channel and programme created close to the request time.
Keep the data directory across restarts.

The box's control connection drops now and then, and a cancel or delete sent while it is down is lost without an
error. A live TV recording therefore stays on the server's list (and in `data/state.json`) until the box confirms
deleting it; one it has not confirmed is cancelled and deleted again every 30 seconds, and the status page lists it.
When the box does not answer a booking in time, the server looks out for that recording until the programme ends
and deletes it if the box took the booking after all. When the box takes a booking but never records it (its tuners
can get stuck that way until it is restarted), no new channel is started for two minutes, so media servers trying
again do not pile up bookings; the status page says so. The log is also kept in `data/logs/fetchtv-pvr.log` (5 MB,
and three older files), so it outlives the container.

Recordings are made per multiplex: the box has 3 tuners and up to 6 recordings. `TUNER_COUNT` (default 2) limits
how many channels can be watched at once, leaving a tuner for the box's own scheduled recordings. Your own
recordings are never cancelled or deleted: if the programme is already being recorded, that recording is used.

Pressing Record in NextPVR mode keeps the live recording from when tuning began. The reader stays available
for up to a minute after saving if the player reconnects, unless another channel needs the tuner. A fresh live
tune into an ongoing recording probes for the latest written data. Opening the recording itself still supports
playback from the beginning and seeking.

See [docs/findings.md](docs/findings.md) for the testing behind this.

## Two ways to use it

Each media server uses one of these; you choose which front ends to switch on (both can be on at once, for
different media servers).

| | Tuner mode (`HDHOMERUN`, on by default) | NextPVR mode (`NEXTPVR`, off by default) |
|---|---|---|
| Media server adds | an HDHomeRun tuner and an XMLTV guide | a NextPVR backend (Jellyfin's NextPVR plugin) |
| Recordings | made by the media server's own DVR and kept by it | made by the box and kept on the box |
| The box's existing recordings | not shown | shown and played from the box |
| Series | the media server's | Fetch series recordings (all episodes on a channel) |
| Works with | Jellyfin, Plex, Emby, Channels DVR | Jellyfin |

In tuner mode one copy of each recording is kept, by the media server; the box's copy is temporary. In NextPVR
mode the recordings stay only on the box. **NextPVR clients can delete any recording on the box**, including ones
made on the box itself, when the user deletes it from the media server; set `NEXTPVR_PIN`. Add only one mode to
each media server: adding both to one Jellyfin shows every channel twice. Plex only supports tuners.

## Run it

1. Put your Fetch activation code and PIN in `.env` (see `.env.example`).
2. Choose your channels: run the channel scan (see [Channels](#channels)), or write `data/channels.json`.
3. Start it with Docker Compose (the build installs [pyfetchtv](https://pypi.org/project/pyfetchtv/) 0.8.0 or newer
   from PyPI; build with `--no-cache` to take a newer release):

   ```sh
   docker compose build --build-arg FETCHTV_PVR_VERSION="$(git describe --tags --match 'v[0-9]*' 2>/dev/null || true)"
   docker compose up -d
   ```

4. Open `http://<host>:5004/` for the status page. Media servers on the same network find the tuner by themselves
   (HDHomeRun discovery on UDP port 65001); otherwise add `http://<host>:5004` as an HDHomeRun tuner. Add
   `http://<host>:5004/guide.xml` as an XMLTV guide.

To test a local pyfetchtv build, put one `pyfetchtv-*.whl` in `local-wheels/` and rebuild.
Docker installs that wheel over the PyPI version, even when their version numbers match.
The wheel is ignored by Git and stays in effect on subsequent local builds, including
`--no-cache` builds. Move it out of the directory and rebuild to return to PyPI.

The Compose file uses host networking, because discovery is a UDP broadcast that Docker's bridge network does not
pass to containers. Without discovery (`DISCOVERY=false`), host networking is not needed: replace
`network_mode: host` with `ports: ["5004:5004"]`.

### Jellyfin

Dashboard → Live TV → Tuner devices → add **HD Homerun**. Jellyfin should find the tuner and list it under
"Detected devices" when its server is on the same network; if not, enter the URL `http://<host>:5004`. (Jellyfin in
Docker needs host networking too to hear discovery.) Then TV guide data providers →
add **XMLTV**, file or URL `http://<host>:5004/guide.xml`. The channel numbers match, so no mapping is needed.

### Jellyfin in NextPVR mode

Set `NEXTPVR=true` and `NEXTPVR_PIN` (4 to 12 digits) in `.env`, and restart. In Jellyfin: Dashboard → Plugins →
Catalog → install **NextPVR**, restart Jellyfin, then in the plugin's settings give the URL `http://<host>:5004` and
the PIN. Don't add the HDHomeRun tuner or the XMLTV guide to the same Jellyfin. The box's recordings appear under
"NextPVR Recordings"; recordings and series scheduled from Jellyfin's guide are made on the box. A series records
every episode of the programme on its channel (Fetch's series recording), so Jellyfin's "this time only" and "any
channel" choices are refused. Kodi's pvr.nextpvr add-on is not supported yet (it uses the XML form of the API).

### Show and movie pictures (TMDB)

Fetch's guide has no programme pictures, so they can come from [TMDB](https://www.themoviedb.org/): create a free
account, request an API key (Settings → API) and set `TMDB_API_KEY` in `.env` (the API key or the API read access
token). A title is looked up the first time a client asks for its picture; matches and pictures are kept in
`data/artwork/`. News and sport get no picture. In tuner mode the XMLTV guide gives each programme a picture; in
NextPVR mode recordings (series episodes included) and guide programmes get one: the server tells the plugin to ask
for guide pictures, which it reads when it connects, so restart Jellyfin once after setting the key. A title matches a
TMDB show or movie of the same name, also allowing for a leading "The", spacing and British spellings. Wrong matches
can be corrected on the server's Artwork page (`/artwork`, linked from the status page): **Search TMDB** next to a
title opens a search of TMDB (with the title, or other words) listing shows and movies with their posters, exact
titles first and then the closest matches, each with a match score (fuzzy matching with RapidFuzz); choose **Use
this** on the right one, or **No picture**. Jellyfin keeps its own copy of a picture, so refresh the
item's images there after a correction. `/artwork/details?title=…` gives what TMDB says about a title's show or
movie as JSON (overview, genres, TMDB rating, seasons, network, first and last aired), kept for a week; FetchTVWeb
shows it. Titles are sent to TMDB; nothing else is.

The server also looks up every title in the guide and the recordings in the background (its match and its details),
whenever either changes, and Jellyfin gets more about each programme, in tuner mode (the XMLTV guide) and in NextPVR
mode (guide listings and recordings). Fetch's guide never marks movies: a programme that matches a TMDB movie gets the
genre "Movie", so Jellyfin files it under movies, and the movie's year. That needs a programme without season or
episode numbers that runs at least 75 minutes, unless the match was chosen on the Artwork page. TMDB's genres follow
the guide's own (its "Kids" genre files a show under kids), and TMDB's overview of the show or movie is used when
Fetch has no description. The XMLTV guide also gives a wide picture when TMDB has one. The guide and the listings use
only what is already kept, so they never wait for TMDB. TMDB's score is not passed on: Jellyfin's XMLTV reader does
not read star ratings, and its NextPVR plugin has no field for one.

### Plex

Settings → Live TV & DVR → **Set up Plex DVR**. Plex should find the tuner; if not, choose to enter its address
and give `<host>:5004`. When asked for guide data, choose the XMLTV option and give
`http://<host>:5004/guide.xml`. Recording is Plex's own DVR: Plex records the stream into your existing TV Shows
and Movies libraries, so those must exist. Plex's DVR needs a Plex Pass. Recordings made through Plex use a tuner
for as long as they run, like watching.

### Behind a reverse proxy (HTTPS)

You can open the status page through a reverse proxy such as Caddy, e.g. at `https://pvr.example.lan`. Give media
servers the direct address (`http://<host>:5004`) all the same: real HDHomeRun tuners only speak HTTP, media
servers may not trust a private certificate authority, and the streams gain nothing from the extra hop. Leave
`BASE_URL` empty (setting it would send media servers to the proxy too) and set `TRUSTED_PROXIES` to the proxy's
address, so pages opened through it use its address while media servers keep the direct one. With host
networking, a proxy in a Docker container reaches the server at the host's address:

```
pvr.example.lan {
    reverse_proxy <host-ip>:5004 {
        flush_interval -1    # pass live TV on as it arrives
    }
}
```

and in `.env`: `TRUSTED_PROXIES=172.16.0.0/12` (Docker's networks, where the proxy's requests come from).

## Settings (environment)

| Variable | Default | Meaning |
|---|---|---|
| `ACTIVATION_CODE`, `PIN` | (required) | Fetch account credentials |
| `PORT` | `5004` | HTTP port |
| `BASE_URL` | from each request | URL clients should use, e.g. `http://192.168.1.10:5004` |
| `HDHOMERUN` | `true` | the HDHomeRun tuner and XMLTV guide (tuner mode) |
| `NEXTPVR` | `false` | the NextPVR backend (NextPVR mode) |
| `NEXTPVR_PIN` | `0000` | the PIN NextPVR clients log in with; set your own, they can delete recordings |
| `TMDB_API_KEY` | | TMDB API key or read access token: show and movie pictures (see above) |
| `DISCOVERY` | `true` | answer HDHomeRun discovery on UDP port 65001 (tuner mode) |
| `TRUSTED_PROXIES` | | reverse proxies whose `X-Forwarded-Proto`/`-Host` are used, e.g. `172.16.0.0/12` |
| `TUNER_COUNT` | `2` | channels that can be watched at once |
| `IDLE_SECONDS` | `3` | how long a channel keeps recording after its last viewer leaves: only long enough for a player that reconnects at once (Jellyfin does), so the recording ends when watching stops |
| `TERMINAL_ID` | | which box, if the account has several |
| `TZ` | `Australia/Sydney` | time zone of the guide's times (e.g. `Australia/Perth`) |
| `DATA_DIR` | `data` (`/data` in Docker) | `channels.json`, state, the NextPVR id numbers, TMDB matches, the log, and `device-id` (this server's own id for Fetch, made at first start) |
| `LOG_LEVEL` | `INFO` | `INFO` logs bookings, cancels, deletes, the box's recording messages and running recordings, time to first picture, and NextPVR calls that change something (`DEBUG` adds the rest) |
| `PYFETCHTV_LOG_LEVEL` | `WARNING` | `INFO` also logs every message to and from the box (for tests) |

## Channels

The box lists several ids for many channels (other transmitters and regions), and some of them it cannot receive
where you are. Without `data/channels.json`, every recordable, visible TV channel is offered under the box's own
channel number, one id per number, whether or not it can be received.

### Channel scan

The scan finds the ids that work at your place and writes `data/channels.json` for you:

```sh
docker compose run --rm fetchtv-pvr scan              # about 30 seconds per channel id (most boxes: 30-40 min)
docker compose restart fetchtv-pvr                    # use the new channels.json
```

It makes a 20-second test recording of each channel id, reads it from the box, then cancels and deletes it. It
records which ids the box refuses, which never play, and which play, with their codec, bitrate and stream errors.
Then it groups the ids by channel (by guide id, and by name, with "HD" ignored) and chooses one per channel:

1. not tagged only for other regions (Fetch tags each id with the regions it is meant for),
2. a clean stream (no transport or continuity errors),
3. HD,
4. the lowest channel number.

Your region is worked out from the region tags of the ids that work. To set it, use `--region "Sydney"`.

The scan prints a report (also saved as `data/scan-report.txt`) with the chosen id for each channel, the other
working ids, and the ids that did not work and why. Any existing `channels.json` is kept as a dated `.bak` file.
The results are saved in `data/scan-results.json`, so you can choose again without a new scan, e.g.
`scan --from-results --region "Adelaide"`. Other options: `--dry-run` (report only), `--seconds N`, and
`--only ID,ID` (test some ids; does not write `channels.json`).

The scan only tests while nothing else is recording, and not just before a scheduled recording starts, so busy
tuners are not mistaken for poor reception and your recordings always get a tuner. It waits until the box is idle,
including any live TV the server is showing. It never touches recordings it did not make. If it is stopped
(Ctrl-C), the test recording it was making is removed, then or at the next scan.

### Editing channels.json

```json
{"channels": [{"id": "1234567"}, {"id": "2345678", "number": "7", "name": "7 Regional"}]}
```

`number` and `name` are optional; without them the box's own are used. Other keys (the scan writes `note`) are
ignored. The status page lists the ids in use; `data/scan-report.txt` lists the alternatives.

## Endpoints

| Path | |
|---|---|
| `/discover.json`, `/lineup.json`, `/lineup_status.json`, `/lineup.post`, `/device.xml` | HDHomeRun API |
| `/auto/v<number>` | live stream (MPEG-TS) |
| `/guide.xml` (also `/xmltv.xml`) | XMLTV guide, channel ids are the channel numbers |
| `/service?method=…` | NextPVR API (v5, JSON): sessions, channels, listings, recordings, series, settings |
| `/live?channeloid=<id>`, `/live?recording=<id>` | NextPVR live stream, and recordings played from the box (byte ranges work) |
| `/artwork/poster?title=…`, `/artwork/landscape?title=…`, `/artwork` | show and movie pictures from TMDB, and the page to correct matches (with `TMDB_API_KEY`) |
| `/`, `/status.json`, `/health` | status (the Info tab of the web page, which also has Artwork and Logs tabs) |
| `/logs` | the end of the log, newest first, chosen by level (errors, warnings), kind of event (bookings, the box's reports, connection, live TV, NextPVR, artwork) and text |

## Release version

The wheel, web interface and startup log use the Git release tag. For example,
`v1.1.0` gives `1.1.0`, and one commit later the version looks like
`1.1.0.post1+g97aa28c`. The build command above and `./restart.sh` pass the
Git version into Docker. For a source copy without Git or archive metadata,
supply the release tag as `--build-arg FETCHTV_PVR_VERSION=v1.1.0` when building.
Without version information the fallback is `0.0.0+unknown`.

## Development

```sh
python -m venv .venv && . .venv/bin/activate
pip install -e . coverage ruff   # pyfetchtv comes from PyPI; to work on both: pip install -e ../pyfetchtv
python -m unittest discover -s tests -t .
coverage run -m unittest discover -s tests -t . && coverage xml
tools/sonar_scan.sh            # SonarQube analysis (SONAR_* settings in .env, see .env.example)
python tools/sonar_issues.py fetchtv-pvr   # quality gate, issues and hotspots
```

## Credits

- [libhdhomerun](https://github.com/Silicondust/libhdhomerun) by Silicondust (LGPL-2.1): the HDHomeRun
  discovery protocol on UDP port 65001 (packet layout, field tags, CRC) and the device id checksum come from its
  source. No code is copied; `fetchtv_pvr/discovery.py` is a separate implementation of the protocol.
- Silicondust's HDHomeRun HTTP API (`discover.json`, `lineup.json`, `lineup_status.json`, `/auto/v<channel>`),
  which media servers use to talk to network tuners.
- The [XMLTV](https://github.com/XMLTV/xmltv) format (`xmltv.dtd`) for the guide.
- The NextPVR v5 API, as its clients use it: Jellyfin's
  [NextPVR plugin](https://github.com/jellyfin/jellyfin-plugin-nextpvr) (GPL-2.0) and Kodi's
  [pvr.nextpvr](https://github.com/kodi-pvr/pvr.nextpvr) (GPL-2.0). Their source shows the calls, fields and
  login a NextPVR server must answer. No code is copied; `fetchtv_pvr/nextpvr.py` is a separate implementation.
  Not affiliated with NextPVR.
- ISO/IEC 13818-1 (MPEG-2 transport streams): PAT and PMT sections, PCR and continuity counters, and the
  CRC-32/MPEG-2 used in `fetchtv_pvr/ts.py`.
- Show and movie pictures and their matches come from [TMDB](https://www.themoviedb.org/). This product uses the
  TMDB API but is not endorsed or certified by TMDB.
- [pyfetchtv](https://github.com/jinxo13/pyfetchtv) for the Fetch TV cloud API and box control, and
  [aiohttp](https://github.com/aio-libs/aiohttp) for the web server.

## Licence

MIT
