# FetchTV-PVR

A Docker app that makes a stock Fetch TV box look like a standard PVR backend (HDHomeRun tuner and XMLTV
guide first, then a NextPVR-style API and a web UI).

**Read [docs/findings.md](docs/findings.md) before working on anything here.** It holds the results from
testing a real Fetch Mighty (M616T): how live TV works (record the current programme and stream the growing
DLNA file), stream quirks, tuner limits, guide fields, channel selection, phase 1 results, the planned
architecture and the open questions. Update it when new testing changes or adds to what is known, in general
terms. Results that identify a particular box (its address, region, channel ids) go in `docs/local/` instead,
which is git-ignored; read it too if it exists.

## Layout

- `fetchtv_pvr/`: the service (asyncio + aiohttp).
  - `fetch.py`: pyfetchtv (threaded) bridged to asyncio: login, events, booking/cancelling recordings.
  - `live.py`: live TV sessions: book, stream the growing recording, chain/join the next programme, share
    between viewers, release recordings when idle; state file for crash cleanup.
  - `ts.py`: MPEG-TS: packet alignment, PAT rewrite, PCR join, continuity restamping.
  - `nextpvr.py`: the NextPVR backend (v5 JSON API): sessions, channels, listings, the box's recordings,
    scheduling, series, deletes; `ids.py` numbers Fetch's large ids for its clients.
  - `playback.py`: reading the box's files exactly (null packets, packet-aligned ranges) and the recording proxy.
  - `artwork.py`: show and movie pictures and details from TMDB, matched by title, kept in `data/artwork/`, user
    corrections; `facts` gives the guide and the NextPVR API what is kept (movie, year, genres, overview).
  - `guide.py` (guide index + XMLTV), `lineup.py` (channels.json / automatic), `web.py` (HTTP), `config.py`,
    `logview.py` (the `/logs` page: reads the log file and sorts entries into kinds of event).
- `tests/`: offline unittest suite (fakes of pyfetchtv and of the box's DLNA server).
- `tools/sonar_scan.sh`, `tools/sonar_issues.py`: SonarQube scan and report.
- `data/` (git-ignored): `channels.json`, `state.json`, `nextpvr-ids.json`, `nextpvr-sessions.json`, `logs/`, `artwork/`
  (TMDB matches in `index.json`, and the pictures).

## Commands

```sh
python -m unittest discover -s tests -t .                             # tests (after pip install -e .)
ruff check fetchtv_pvr tests                                          # lint (config in pyproject.toml)
coverage run -m unittest discover -s tests -t . && coverage xml && tools/sonar_scan.sh   # Sonar
docker compose build --build-arg FETCHTV_PVR_VERSION="$(git describe --tags --match 'v[0-9]*' 2>/dev/null || true)"
docker compose up -d                                          # deploy (port 5004)
```

## Related repos (local checkouts under `~/git`)

- `pyfetchtv`: Fetch cloud API and websocket control library. The image and `pip install` take it from PyPI,
  0.8.0 or newer (`pyproject.toml`). Fixes listed under "pyfetchtv changes needed" in the findings are made in the
  local checkout, with offline tests, and released with a new tag (a GitHub release publishes it to PyPI); raise
  the lower bound when this project needs the fix.
- `FetchTV-Helpers`: UPnP/DLNA download of recordings.
- `FetchTVWeb`: the current Flask UI, to be replaced by this project's web UI.

## Rules

- Code must pass the SonarQube quality gate with no new issues; run the scan (server settings in `.env`, see
  `tools/sonar_scan.sh`).
- Keep local details out of git: box addresses, region, channel ids, host names. Box-specific notes go in
  `docs/local/` (git-ignored); tests use made-up values.
- Never use `record_channel`/`play_channel` for live TV: they change the picture on the box.
- Never cancel or delete a recording this service did not make (`Booking.owned`) on its own initiative. The one
  exception is a delete the user explicitly asks for through the NextPVR API (phase 2), which may remove any
  recording on the box.
- Never commit credentials (`ACTIVATION_CODE`, `PIN`, `SONAR_TOKEN` live in `.env`, which is git-ignored),
  and never let them into the Docker image.
- Not affiliated with Fetch TV; it uses an unofficial API.
