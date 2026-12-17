# FetchTV-PVR

Makes a stock Fetch TV box (tested on a Fetch Mighty, M616T) look like an **HDHomeRun network tuner** with an
**XMLTV guide**, so Jellyfin, Plex, Emby and Channels DVR can show its free-to-air channels: live TV, the guide
and the media server's own DVR.

> Not affiliated with Fetch TV. It uses Fetch's unofficial API through
> [pyfetchtv](https://github.com/jinxo13/pyfetchtv), and has only been tested on a Mighty (M616T).

## How it works

The box has no live stream a client can open, but it can record, and its DLNA server serves a recording while it
is still being written. When a client tunes a channel, FetchTV-PVR asks the box to record the programme on now
and streams the growing recording (about 3–7 seconds to the first picture). Before the programme ends it books the
next one and joins the two recordings on the broadcaster's clock (PCR), so viewing carries on across programmes.
Viewers of the same channel share one recording. When the last viewer leaves, the recordings it made are
cancelled and deleted after `IDLE_SECONDS`. It never changes what is on the TV.

Recordings are made per multiplex: the box has 3 tuners and up to 6 recordings. `TUNER_COUNT` (default 2) limits
how many channels can be watched at once, leaving a tuner for the box's own scheduled recordings. Your own
recordings are never cancelled or deleted: if the programme is already being recorded, that recording is used.

See [docs/findings.md](docs/findings.md) for the testing behind this.

## Run it

1. Put your Fetch activation code and PIN in `.env` (see `.env.example`).
2. Choose your channels: run the channel scan (see [Channels](#channels)), or write `data/channels.json`.
3. Start it with Docker Compose (the build fetches [pyfetchtv](https://github.com/jinxo13/pyfetchtv) v0.7.0 from
   GitHub):

   ```sh
   docker compose up -d --build
   ```

4. Open `http://<host>:5004/` for the status page. Media servers on the same network find the tuner by themselves
   (HDHomeRun discovery on UDP port 65001); otherwise add `http://<host>:5004` as an HDHomeRun tuner. Add
   `http://<host>:5004/guide.xml` as an XMLTV guide.

The Compose file uses host networking, because discovery is a UDP broadcast that Docker's bridge network does not
pass to containers. Without discovery (`DISCOVERY=false`), host networking is not needed: replace
`network_mode: host` with `ports: ["5004:5004"]`.

### Jellyfin

Dashboard → Live TV → Tuner devices → add **HD Homerun**. Jellyfin should find the tuner and list it under
"Detected devices" when its server is on the same network; if not, enter the URL `http://<host>:5004`. (Jellyfin in
Docker needs host networking too to hear discovery.) Then TV guide data providers →
add **XMLTV**, file or URL `http://<host>:5004/guide.xml`. The channel numbers match, so no mapping is needed.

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
| `DISCOVERY` | `true` | answer HDHomeRun discovery on UDP port 65001 |
| `TRUSTED_PROXIES` | | reverse proxies whose `X-Forwarded-Proto`/`-Host` are used, e.g. `172.16.0.0/12` |
| `TUNER_COUNT` | `2` | channels that can be watched at once |
| `IDLE_SECONDS` | `20` | how long a channel keeps recording after its last viewer leaves |
| `TERMINAL_ID` | | which box, if the account has several |
| `TZ` | `Australia/Sydney` | time zone of the guide's times (e.g. `Australia/Perth`) |
| `DATA_DIR` | `data` (`/data` in Docker) | `channels.json` and state |
| `LOG_LEVEL` | `INFO` | |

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
| `/`, `/status.json`, `/health` | status |

## Development

```sh
python -m venv .venv && . .venv/bin/activate
pip install -e . coverage ruff   # pyfetchtv comes from GitHub; to work on both: pip install -e ../pyfetchtv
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
- ISO/IEC 13818-1 (MPEG-2 transport streams): PAT and PMT sections, PCR and continuity counters, and the
  CRC-32/MPEG-2 used in `fetchtv_pvr/ts.py`.
- [pyfetchtv](https://github.com/jinxo13/pyfetchtv) for the Fetch TV cloud API and box control, and
  [aiohttp](https://github.com/aio-libs/aiohttp) for the web server.

## Licence

MIT
