# m5color-trmnl

A TRMNL-like color e-ink display system for a 400x600 portrait color e-paper
panel (Spectra 6 style palette). It consists of:

- A **low-power reference client** (`client.py`) that wakes, reports status,
  fetches a pre-rendered image, displays it, and goes back to deep sleep.
- A **FastAPI backend** that owns all state, scheduling, queueing and
  server-side image rendering.
- A **Telegram bot** for controlling the system and pushing content.

The backend, the background pre-render worker, and the Telegram bot all run in
**one combined asyncio process** (so they share a single SQLite connection and
service layer with no multi-process write contention).

That process can drive **multiple devices at once** -- e.g. an M5 Paper Color
and a Seeed reTerminal E1004 -- each as a fully independent stack with its own
Telegram bot, SQLite database, render queue, settings and data directory.
Requests are routed to the right stack by the `{device_id}` in the URL, and the
only shared resources are the HTTP port and the (locked) headless Chromium
renderer. See [Multiple devices](#multiple-devices).

## Architecture

```
Telegram user sends command / content
  -> bot validates the user
  -> backend updates mode / settings / queue
  -> background worker pre-renders a 400x600 image (Chromium + Pillow)
  -> image stored in /data/rendered
  -> device wakes
  -> device POSTs status + battery
  -> backend returns an action + next_wake_seconds
  -> device downloads the image if needed
  -> device draws the image
  -> device sets its wake timer
  -> device enters deep sleep
```

Key principles:

- **The backend is the scheduling authority.** The device just obeys
  `next_wake_seconds`.
- **The device stays dumb and power-efficient.** It does no scheduling logic
  beyond simple offline fallbacks.
- **The headless browser never runs during a device request.** All rendering
  is done ahead of time by the background worker.
- **The server sends smooth RGB; the panel does the color conversion.** Images
  are rendered/sent as full-color PNGs and the device maps them to its Spectra-6
  palette once (dithering photos, nearest-color for flat text/cards), avoiding
  the muddy double-dithering of quantizing on both sides.
- **Night mode is handled server-side** (default 23:00-06:30 Asia/Jerusalem):
  the device is told to sleep through the night.
- **Images are pre-rendered and cached** on the `/data` volume.

### Component layout

```
app/
  config.py            Settings loaded from environment variables
  db.py                SQLite schema + async access (aiosqlite)
  models.py            Pydantic API contract + internal models
  auth.py              Device token + Telegram user validation
  scheduler.py         next_wake_seconds + night-mode logic
  queue_service.py     Queue + rendered-image bookkeeping
  services.py          Shared service layer (API + bot + worker)
  render/
    image_ops.py       Fit to 400x600 + smooth RGB output (device dithers)
    browser.py         Playwright/Chromium HTML -> PNG
    templates.py       Jinja2 HTML rendering
    templates/         HTML/CSS templates
    worker.py          Background pre-render worker
  modes/               Content modes (plain_text, image, xkcd, quotes, ...)
  artwork.py           Album cover resolution (Cover Art Archive/Apple/Deezer)
  music/
    sources.py         Turntable ingest: MQTT bridge, or Home Assistant polling
    recorder.py        Always-on listening-history recorder
    store.py           Shared history store + album-spin grouping
  api/routes.py        Device + health HTTP endpoints
  api/ui.py            Web control-panel + listening-history JSON API
  telegram/handlers.py aiogram bot commands and content input
  runtime.py           Wires API + per-device worker/bot stacks into one process
server.py              Combined process entrypoint
bot.py                 Standalone bot entrypoint (shares app/ services)
client.py              Mock/reference device client
```

## Local development

Requires Python 3.11+.

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python -m playwright install chromium               # one-time browser download

cp .env.example .env                                # then edit values
# For local testing you can point storage at a local folder:
#   DATA_DIR=./data DATABASE_PATH=./data/trmnl.db RENDERED_IMAGES_DIR=./data/rendered

python server.py
```

The API is then available at `http://localhost:8000` (`/health` to check).

Run the mock client against it:

```bash
export BACKEND_URL=http://localhost:8000
export DEVICE_ID=m5paper-color-01
export DEVICE_TOKEN=please-change-this-device-token   # must match .env

python client.py                       # one wake cycle (timer)
python client.py --wake-reason button  # simulate a button press
python client.py --loop                # repeat; press Enter to wake
```

The mock display image is written to `mock_display/current.png`.

The shelf decides which record a play is filed under, and gets it wrong
quietly, so its logic has a check script. It needs neither network nor server:

```bash
PYTHONPATH=. python scripts/check_music_shelf.py
```

## Web control panel

A React single-page control panel is served by the same process at the site
root (`http://<host-ip>:17555/`). It is a full-control dashboard - everything
the Telegram bot does, plus live telemetry charts:

- **Device selector** - switch between every configured device stack; the
  choice is remembered in the browser.
- **Status** - battery, active mode, night/overlay/collage state, queue depth,
  last wake/seen, presence, with a low-battery callout.
- **Frames** - the image currently on the device (*Now showing*) alongside the
  next one queued (*Up next*), each with a star to add it to Favorites.
- **Favorites** - a gallery of starred pictures. Stars save an **overlay-free**
  copy of the frame, so when the `favorites` mode later replays one it re-fits,
  re-dithers, and re-applies the current overlay fresh. Switch the mode to
  `favorites` to show a random favorite on each wake.
- **Controls** - change mode, interval, night/overlay/collage toggles, works
  per collage (4/6/9), and Next / Skip / Clear queue.
- **Send content** - push a text message, a QR code, or one/many images (an
  album becomes a face-aware collage when collage mode is on).
- **Telemetry** - battery-voltage trend, awake-time budget, draw-consistency,
  and a recent-cycles table over a 1d / 7d / 30d range.
- **Music** - a second top-level tab with the turntable listening history: what
  is spinning now, listening stats, and a day-grouped timeline of album spins
  (expandable to their tracks). Global rather than per-device, so the device
  selector is hidden there. See [Listening history](#listening-history).

It is **unauthenticated**, same as `/stats` - intended for a trusted LAN. Do
not expose the host to the public internet.

In production the panel is built during the Docker image build (a Node stage
compiles `web/` into `web/dist`, which FastAPI serves). For frontend
development, run Vite against a live backend:

```bash
cd web
npm install
npm run dev        # http://localhost:5173, proxies /api to :17555
```

(If the backend runs on a different port, adjust the proxy target in
`web/vite.config.ts`.) The panel is only served when `web/dist` exists, so a
plain `python server.py` without a build simply skips it (the API still works).

## Docker deployment (TrueNAS Scale)

The published image already contains Chromium and all browser dependencies
(it is based on the official Playwright Python image).

1. Copy `.env.example` to `.env` and fill in `DEVICE_TOKEN`,
   `TELEGRAM_BOT_TOKEN`, and `TELEGRAM_ALLOWED_USER_IDS`. Set
   `PUBLIC_BASE_URL` to the host address including the published port
   (e.g. `http://<host-ip>:17555`).
2. The image is public, so no registry login is needed:
   `ghcr.io/ognevoa/m5color-trmnl:latest`.
3. Deploy:

```bash
docker compose pull
docker compose up -d
```

The app listens on port `8000` inside the container and is published on host
port **17555** (see `docker-compose.yml`). Reach the API at
`http://<host-ip>:17555/health`.

Persistent data (SQLite DB, rendered images, uploads) is stored in `./data`
mounted at `/data` in the container. On TrueNAS Scale, point this at a
dataset path.

To build locally instead of pulling, comment out `image:` and uncomment
`build: .` in `docker-compose.yml`.

## CI/CD (GitHub Actions)

`.github/workflows/ci.yml` runs on pushes, tags (`v*`), and pull requests:

- **lint** - byte-compiles all Python sources as a fast sanity check.
- **build-and-push** - builds the Docker image (with Playwright/Chromium) and,
  on `main` / tags, pushes it to **GitHub Container Registry**:
  - `ghcr.io/<owner>/m5color-trmnl:latest`
  - `ghcr.io/<owner>/m5color-trmnl:<git-sha>` and `:<tag>` for version tags

Authentication uses the built-in `GITHUB_TOKEN` (no extra secrets needed).
Pull requests build the image but do not push.

## Environment variables

| Variable | Default | Description |
| --- | --- | --- |
| `APP_ENV` | `production` | Environment label. |
| `DATA_DIR` | `/data` | Base data directory. |
| `DATABASE_PATH` | `/data/trmnl.db` | SQLite database file. |
| `RENDERED_IMAGES_DIR` | `/data/rendered` | Rendered PNG storage. |
| `DEVICE_ID` | `m5paper-color-01` | Device identifier. |
| `DEVICE_TOKEN` | `change-me-...` | Shared bearer token for the device. |
| `DEVICE_TYPE` | `m5` | Panel family: `m5` (400x600 PNG) or `e1004` (1200x1600 packed frame). |
| `DEVICE_<n>_<FIELD>` | _(unset)_ | Optional per-device override for multi-device mode; one stack per index `n` (see [Multiple devices](#multiple-devices)). |
| `PUBLIC_BASE_URL` | `http://localhost:8000` | Public URL of the backend. |
| `TELEGRAM_BOT_TOKEN` | _(empty)_ | Bot token; bot disabled if empty. |
| `TELEGRAM_ALLOWED_USER_IDS` | _(empty)_ | Allowed user IDs (comma/space separated). |
| `DEFAULT_INTERVAL_MINUTES` | `60` | Default polling interval. |
| `TIMEZONE` | `Asia/Jerusalem` | Scheduling timezone. |
| `NIGHT_MODE_START` | `23:00` | Night mode start. |
| `NIGHT_MODE_END` | `06:30` | Night mode end. |
| `HOST` | `0.0.0.0` | Bind host. |
| `PORT` | `8000` | Bind port. |
| `MUSIC_HISTORY_ENABLED` | `true` | Record the turntable listening history (see [Listening history](#listening-history)). |
| `MQTT_HOST` | _(empty)_ | Broker for the history recorder; blank falls back to Home Assistant polling. |
| `MQTT_TOPIC` | `shazam2mqtt/turntable/now_playing/attributes` | Topic carrying each match as JSON. |

Mode-specific settings (weather, Home Assistant, turntable, MQTT) are documented
alongside their features above and listed in full in `.env.example`.

## Multiple devices

By default the process runs one device from the `DEVICE_*` / `TELEGRAM_*` env
vars. To drive several devices at once (e.g. an M5 Paper Color and a reTerminal
E1004), define `DEVICE_<n>_<FIELD>` vars in the same `.env` -- one index `n` per
device, where `<FIELD>` is any setting name:

```dotenv
DEVICE_1_DEVICE_ID=m5paper-color-01
DEVICE_1_DEVICE_TYPE=m5
DEVICE_1_DEVICE_TOKEN=...
DEVICE_1_TELEGRAM_BOT_TOKEN=111:AAA
DEVICE_1_TELEGRAM_ALLOWED_USER_IDS=12345
DEVICE_1_DATA_DIR=/data/m5

DEVICE_2_DEVICE_ID=reterminal-e1004-01
DEVICE_2_DEVICE_TYPE=e1004
DEVICE_2_DEVICE_TOKEN=...
DEVICE_2_TELEGRAM_BOT_TOKEN=222:BBB
DEVICE_2_TELEGRAM_ALLOWED_USER_IDS=12345
DEVICE_2_DATA_DIR=/data/e1004
```

Each index becomes a fully independent stack (own bot, DB, queue, settings, data
dir); global config (timezone, mode API keys, Home Assistant, `PUBLIC_BASE_URL`,
...) is shared from `.env`. `DEVICE_<n>_DEVICE_ID` is required per device;
missing `DEVICE_<n>_DATABASE_PATH` / `DEVICE_<n>_RENDERED_IMAGES_DIR` default to
`<data_dir>/trmnl.db` and `<data_dir>/rendered`. Both device firmwares point at
the same `host:17555`, each with its own `DEVICE_ID` + token. When **any**
`DEVICE_<n>_*` var is present the single `DEVICE_*` block is ignored; with none,
single-device behaviour is unchanged.

## API summary

All device endpoints require `Authorization: Bearer <DEVICE_TOKEN>` (validated
against that device's stack).

| Method | Path | Description |
| --- | --- | --- |
| `POST` | `/api/device/{device_id}/status` | Report status/battery; returns an action + `next_wake_seconds`. |
| `GET` | `/api/device/{device_id}/image/{image_id}` | Download the rendered frame: a 400x600 PNG (M5) or a packed 1200x1600 `.bin` (E1004). |
| `GET` | `/stats` | LAN telemetry view; add `?device=<id>` to pick a device (defaults to the first). |
| `GET` | `/health` | Liveness check (`{"status":"ok"}`). |
| `GET` | `/` | Web control panel SPA (served from `web/dist` when built). |
| `*` | `/api/ui/*` | Unauthenticated control-panel API (devices, status, stats, settings, content, current/next preview, favorites). LAN-only. |

### Status response actions

- `draw` - download `image_url` (E1004 prefers `frame_url`), display it, then sleep.
- `sleep` - do not change the display; set the wake timer and sleep.
- `noop` - no new content; keep the current display and sleep.
- `blank` - display a blank frame, then sleep.

## Telegram bot commands

| Command | Description |
| --- | --- |
| `/start` | Help + current status. |
| `/status` | Mode, last update, wake reason, last image, battery, interval, night mode, overlay, queue size. |
| `/interval N` | Set polling interval to N minutes. |
| `/mode NAME` | Set the active mode. |
| `/queue` | Show queue status. |
| `/clear` | Clear pending queue entries. |
| `/next` | Skip to / generate the next item for the active mode. |
| `/night on\|off\|status` | Control night mode (window stays 23:00-06:30). |
| `/overlay on\|off\|status` | Toggle the info overlay on artwork/photo frames (default off). |
| `/help` | List commands. |

Sending a plain text message displays that text. Sending a photo displays the
image (cropped/resized to 400x600).

Built-in modes: `plain_text`, `image`, `qr_code`, `weather`, `now_playing`
(a poster card for whatever is on the television, see below),
`turntable` (what's spinning on the record player, see below),
`random_friends_quote`, `random_office_quote`, `random_scrubs_quote`,
`random_xkcd`, `favorites` (replays a random picture you starred in the web
panel), the artist modes `van_gogh`, `monet`, `caravaggio`, `klimt` (each a
random, portrait-first public-domain painting by that artist via
Wikidata/Commons), and the NASA modes `nasa_hubble`, `nasa_webb`, `nasa_apollo`,
`nasa_earth`, `nasa_launch`, `apod` (see below) (plus a placeholder for unknown
modes). The mode interface in `app/modes/base.py` makes adding new modes
straightforward.

### NASA

Six modes in the shape of the artist ones: a random photograph each refill,
portrait preferred, captioned with its title and year.

| Mode | Source | Draws from |
| --- | --- | --- |
| `nasa_hubble` / `nasa_webb` | images.nasa.gov | Hubble / James Webb telescope imagery |
| `nasa_apollo` | images.nasa.gov | Apollo programme photography |
| `nasa_earth` | images.nasa.gov | Earth seen from orbit |
| `nasa_launch` | images.nasa.gov | Rocket launches |
| `apod` | api.nasa.gov | Astronomy Picture of the Day, drawn at random from the whole run |

The five archive modes need no API key. `apod` uses `NASA_API_KEY` (free, from
[api.nasa.gov](https://api.nasa.gov/)); left blank it falls back to NASA's shared
`DEMO_KEY`, which allows roughly 30 requests an hour across everyone using it, so
some refills will come up empty.

**Preferring portrait.** The panel is taller than it is wide, so a landscape
photograph is either letterboxed or cropped to its middle third. Neither source
reports image dimensions in its search results, so orientation is measured from
the pixels: the archive publishes a thumbnail of every asset, which is a few
kilobytes and settles the question cheaply, while APOD entries have to be
downloaded to be measured, so those downloads are kept and reused rather than
repeated. Landscape is used only when a batch turns up nothing taller.

Archive modes pick a random page within the first ten of a topic's search
results. Deeper than that, relevance ranking has drifted off the subject; ten
pages is around a thousand photographs per topic. The chosen asset is fetched at
its `~large` rendition rather than `~orig`, since some originals are film scans
running to hundreds of megabytes, and every download is size-capped regardless.

The collage modifier works on all six, the same as for the artist modes.

### Now Playing

`/mode now_playing` draws whatever is on the television as a printed poster: the
credits set small across the top, the title beneath them, and the artwork as a
square filling the bottom three quarters of the panel. Alongside the credits runs
a strip of the five colours the artwork is mostly made of.

A `media_player` entity reports little more than a title and a thumbnail, so the
rest comes from TMDB - the year, the director, the writers, the billed cast, and
artwork at full size (players typically cache a 300px poster, against a 1200px
square to fill). The square prefers a backdrop still, which crops to a square
without cutting heads off, and falls back to the theatrical poster.

| Variable | Default | Description |
| --- | --- | --- |
| `HOME_ASSISTANT_MEDIA_PLAYER_ENTITY` | *(blank)* | The player to watch. Until it is set the mode shows a hint. |
| `TMDB_API_KEY` | *(blank)* | A v3 key or a v4 read access token, either as copied from the TMDB API settings page. |
| `TMDB_LANGUAGE` | `en-US` | Language for titles and credits. |
| `NOW_PLAYING_POLL_SECONDS` | `20` | How often to check what the player is showing. |

Everything degrades rather than fails. Without a key, or for something TMDB
cannot identify, the same card renders from what the player itself reported - a
record played through the same speakers gets its artist and album where a film
would carry its director and cast. Nothing playing (or the same thing still on)
returns no content, so the panel holds its frame instead of reflashing.

**Keeping up with the screen.** The panel sleeps for minutes at a time, and
waking it on every channel change would cost more battery than it is worth. So
changing what is playing does not push anything to the device: it rebuilds the
*next* frame, which means whenever the panel does wake it draws what is on now
rather than what was on when the frame happened to be built. The device's own
wake schedule is untouched.

The info overlay (date, calendar, weather) is never drawn over this card, whether
or not `/overlay` is on.

### Turntable ("Now Spinning")

`/mode turntable` shows whatever record is currently on the platter. It expects a
`shazam2mqtt` bridge listening to the turntable's audio capture (via a USB audio
interface) and publishing recognized tracks into Home Assistant; the mode then
renders a card with the album cover, track, artist, album and year. It reuses
`HOME_ASSISTANT_URL` / `HOME_ASSISTANT_TOKEN`, and the entity defaults match what
that bridge creates, so a standard setup needs no extra configuration:

| Variable | Default | Description |
| --- | --- | --- |
| `TURNTABLE_ENTITY` | `sensor.turntable_shazam_now_playing` | Sensor carrying `title` / `artist` / `artwork_url` / `genres` plus a nested `metadata` dict (Album / Label / Released). |
| `TURNTABLE_STATUS_ENTITY` | `sensor.turntable_shazam_status` | "Is a record spinning" signal (`playing`). Blank it to instead treat any non-empty `now_playing` state as spinning. |
| `TURNTABLE_MIN_CONFIDENCE` | `0` | Drop matches corroborated fewer than N times (0 accepts every match). |
| `TURNTABLE_COVER_LOOKUP` | `true` | Allow the keyless cover lookups below; `false` restricts covers to Shazam's own Apple artwork. |

Nothing spinning (or the same track still playing) returns no content, so the
panel simply holds its current frame instead of reflashing every wake.

**Cover art.** Shazam supplies a 400x400 Apple thumbnail whose master often caps
around 600x600 - fine for the M5's 400x600 panel, soft on the E1004's 1200x1600.
`app/artwork.py` resolves the best cover it can, preferring a scan of the actual
sleeve, and stops at the first candidate large enough for the panel:

1. **Cover Art Archive**, found through a MusicBrainz release-group search - real
   sleeve scans (often 1400px+), no API key. Preferred outright, not just when
   it is the largest.
2. **Apple** `artwork_url` with its trailing size segment rewritten upward - free,
   since we already hold the URL.
3. **Deezer** `cover_xl` (1000x1000), no API key; last because its fuzzy search
   can land on a different edition.

If none reaches the target the largest candidate found is used, so artwork
trouble never costs you a frame. Results are cached per artist+album (including
a negative marker for albums the archive has no art for), so a side that
re-recognizes every few minutes costs one lookup rather than one per wake.

### Listening history

Separately from the display mode, the process keeps an **always-on recorder**
that logs every track recognized from the turntable. It runs whether or not any
panel is showing the turntable card, and whether the devices are asleep, in
night mode, or on another mode entirely. The result is the **Music** tab in the
web panel: a live "now spinning" card, listening stats, and a timeline of what
you played.

**Where the data comes from.** Two transports, picked automatically:

| | When it is used | Why |
| --- | --- | --- |
| **MQTT** (preferred) | `MQTT_HOST` is set | Subscribes to the bridge directly - that is where recognitions actually originate, so timestamps are exact and history keeps recording even while Home Assistant is down or restarting. |
| **Home Assistant** | no broker configured | Polls the same sensor the display mode reads, every `MUSIC_POLL_SECONDS`. Needs no extra setup, but quantizes each play to the poll interval. |

The MQTT topic defaults match the bridge's own layout - it publishes the full
match as JSON on `<base>/now_playing/attributes` and a playing flag on
`<base>/status_text`:

| Variable | Default | Description |
| --- | --- | --- |
| `MUSIC_HISTORY_ENABLED` | `true` | Master switch for the recorder and the Music tab. |
| `MQTT_HOST` | *(blank)* | Broker address. Blank falls back to Home Assistant polling. |
| `MQTT_PORT` / `MQTT_USERNAME` / `MQTT_PASSWORD` / `MQTT_TLS` | `1883` / blank / blank / `false` | Broker connection. |
| `MQTT_TOPIC` | `shazam2mqtt/turntable/now_playing/attributes` | Topic carrying the match as JSON. |
| `MQTT_STATUS_TOPIC` | `shazam2mqtt/turntable/status_text` | "Is a record spinning" flag. |
| `MUSIC_POLL_SECONDS` | `60` | Poll interval for the Home Assistant fallback only. |
| `MUSIC_PLAY_GAP_MINUTES` | `15` | Separates "still the same side" from "you put that record on again". |
| `MUSIC_MISFIRE_TRACKS` | `2` | Stray mid-record matches folded back into the surrounding album. `0` disables. |
| `MUSIC_SESSION_GAP_MINUTES` | `30` | Separates one sitting from the next, for the longest-session record. |
| `MUSIC_SHELF_PATH` | `<data>/global/shelf.json` | The records you own. Seeded on first run; edit it in the Music tab. |

**Albums, not tracks.** On vinyl the album is the unit of listening - you drop
the needle and a side plays - so consecutive plays of the same record are
grouped into one *spin*. That means a side flip does not show up as a suspicious
two-minute hole mid-record, while the same album put on again hours later is
correctly a second spin. Ranking albums by spins (rather than by recognized
tracks) also keeps a 12-track record from outranking a 6-track one you played
more often, and measuring a spin end-to-end is far closer to how long the record
was really on than summing track lengths, since Shazam misses quiet passages.

### The shelf

Shazam identifies *recordings*, not pressings, and on vinyl that difference is
the whole problem. One side of the Twin Peaks soundtrack answers "Julee Cruise -
Floating Into the Night" for seven tracks, because those really are the same
recordings. A double LP arrives as two different albums because the featured
vocalist changes per track and the reissue is titled differently from the
original. No amount of string cleaning fixes any of it.

Listing the records you own does, because it turns an open-ended guess into a
lookup with two dozen possible answers. The **Shelf** card in the Music tab is a
cover grid: type an album and an artist, pick from the search results, and the
record joins the shelf. There is a bulk text mode behind *Edit as text* for
typing a collection in one go, one record per line:

```
The Beatles - Please Please Me
Pink Floyd - Wish You Were Here
Pink Floyd - Wish You Were Here (50th Anniversary Edition)
Angelo Badalamenti - Twin Peaks | Twin Peaks (Soundtrack From the Television Series)
```

The artist is optional, and everything after a `|` is an alias for releases
Shazam names differently.

**What the catalogue fills in.** A name is only what a record is *called*; the
track list is what is *on* it, and that identifies a play outright. So every
record is looked up in MusicBrainz in the background - sleeve, year, label,
pressing and track list - a second or so apart, since that is the rate limit.
Nothing waits for it: a record works from the moment you add it, and the sleeve
and tracks appear underneath as they arrive. Open a record to see the pressing
that was chosen and its track list, correct the name, or press *Re-read details*
to look it up again. The result is stored at `<data>/global/shelf.json`; an
existing `shelf.txt` is migrated on first run.

Two guesses are made carefully, because both decide where future listening gets
filed. Of the pressings in a release group - promo singles, radio edits,
hundred-track anniversary boxes - the one taken is the track count most
pressings agree on, preferring vinyl and the earliest year: the album rather
than its reissue. And a search hit is only accepted unasked when it is
recognisably the record asked for. A subtitle or an edition is the same record
("Twin Peaks: Limited Event Series Soundtrack", "Kind of Blue (Legacy
Edition)"), but a word that *names* something is not, so *Doom* declines to be
*Doom Eternal* and *Greatest Hits* declines to be *Greatest Hits II*; those wait
to be picked by hand rather than quietly attaching the wrong track list.

**Matching a play.** A play names a shelf record by its album title, tolerating
edition suffixes, featured credits ("Jeff Wayne, Richard Burton & David Essex")
and near-misses - or, failing that, by its track title, which is what rescues
the cases the album name cannot. "Under Pressure" credited to "Queen & David
Bowie" is track two of *Greatest Hits II*; a whole side of *Twin Peaks* that
never once names the soundtrack is still its own tracks in order. A track sitting
on two records you own names neither, and is left alone.

Tracks that name nothing on the shelf are then attributed to the record playing
around them, spreading by *contiguity* rather than by proximity in time. That
distinction matters on compilations, where Shazam names the studio album each
track originally came from and may only recognize the record itself once: a side
of Queen's *Greatest Hits II* arrives as The Works, The Miracle, Innuendo, and a
David Bowie best-of, with only the closing track naming the record. Measured
from that lone match the first track looks half an hour adrift, but nothing
interrupts the run between them.

A record therefore grows outward until it meets another record, a solid run of
some unknown album, or a length no single record could have (110 minutes - a
double LP runs to about ninety). A stretch of listening with nothing
recognizable in it is left exactly as Shazam reported it. So an unlisted record
shows up as itself rather than being folded into its neighbour; add it to the
shelf and it resolves.

Spins identified this way carry a small dot in the timeline, and every adopted
track is tagged with Shazam's own answer. **Nothing is baked into the stored
rows** - resolution runs per query, so correcting the shelf re-groups the entire
history retroactively.

**Misfires without a shelf.** With no list to match against (or for a record not
on it), a narrower heuristic still applies: a short run of foreign matches
bookended by the *same* album on both sides is attributed to the record playing.
At most `MUSIC_MISFIRE_TRACKS` tracks, no real silence inside the run, and both
bookends the same album *and* artist - which leaves a genuine record change
(never sandwiched) alone.

**All-time records.** Above the range control - deliberately outside it, since an
odometer that reset with the date filter would be no odometer at all - sit two
lifetime figures:

* **Stylus travelled.** The groove is one continuous spiral whose pitch is
  minuscule next to its circumference, so each revolution traces very nearly a
  circle at the mean radius of the recorded band (11.5" to 4.75" diameter per
  the RIAA). At 33⅓ rpm that is ~21.6 m a minute, putting a 20-minute side at
  ~430 m and an hour of listening at ~1.3 km. The assumption is a shelf of 12"
  LPs; 7" singles trace a shorter groove, so a lot of those read a little high.
  The same distance is also given as a share of the Earth's equatorial
  circumference - a lap takes some 31,000 hours of playback, so an hour a day
  covers about 1.2% a year.
* **Longest sitting.** The longest unbroken run of records - however many
  albums it took - split by `MUSIC_SESSION_GAP_MINUTES`, shown with its date,
  its span and the sleeves in the order they were played.

Grouping is derived when queried, not stored, so the raw per-track rows remain
the source of truth, corrections never overwrite anything, and the Timeline can
switch between **Albums** and **Tracks**. Listening time is labelled approximate
throughout: the last recognition is not the true end of a side, which also makes
the odometer a conservative floor.

Data lives in its own SQLite file shared by every device stack
(`/data/global/music.db`, with album art cached once per record under
`/data/global/covers/`) - there is one record player, so it is deliberately not
per-device. Plays are kept indefinitely; the rows are tiny.

### Artwork info overlay

Toggle a content-aware info overlay on image/photo frames with `/overlay on`
(off by default, per device). When on, the pre-render worker draws the artwork
full-bleed and lays a compact band across the lower ~30% of the display: a
mini month calendar (today highlighted) with current weather beneath it on one
side, and the date plus an artwork caption (title / artist / year, for the
artist modes) on the other. Each block samples the luminance of the artwork behind it and picks
black or white text (with a thin outline in the opposite color) over an adaptive
bottom-anchored scrim whose opacity scales with the region's luminance — strong
for risky mid-tones, near-zero for already very dark or bright patches — so it
stays legible over any picture without dulling the artwork. Weather reuses
the OpenWeather config (shown only when `OPENWEATHER_API_KEY` is set). Since
e-ink only repaints on wake, the date/weather reflect the last refresh, not live
time. Text cards (quotes, QR, weather, plain text) are unaffected.

The artist modes derive a caption from the Wikimedia Commons filename, which is
often messy (artist name, catalogue numbers, `Google Art Project` tags, etc.).
Set `DEEPSEEK_API_KEY` to have DeepSeek tidy those into a clean human title
(the year still comes from Wikidata and is appended by us). It is best-effort
and cached per title: any failure falls back to the regex-cleaned filename, so
the caption never blocks a render.

### Picture collage

`/collage on` (off by default, per device) is a modifier applied to whichever
picture mode is active - the artist modes and the NASA modes: instead of a
single picture, the pre-render worker composes several from that same source
into one mixed-size mosaic frame, each tile labelled with its title and year.
Unlike single-picture mode it draws from the full catalogue (portrait *and*
landscape), placing landscape works in the wide tiles and portraits in the tall
ones; a few tiles are deliberately scaled up and bleed off the frame edges
(cropped) so it reads like a curated wall rather than a tidy grid. Pick how many
works with `/collage N` (4, 6 or 9; the value is snapped to the nearest supported
layout) or the count buttons in the `/collage` menu.

Because a collage is rendered as an HTML frame (then dithered like a photo), it
takes precedence over `/overlay`: while collage is on, the calendar/weather
overlay is not drawn (the tiles carry their own labels). Modes that have no
catalogue to draw several pictures from ignore `/collage` entirely.

### Photo-album collage (face-aware)

With `/collage` on, sending several photos in one Telegram message (an album)
composes them into a single mosaic instead of the usual cycling carousel. Each
tile's crop is chosen with on-device face detection (OpenCV YuNet) so faces are
never cut off: the crop is centered on the faces, and if they can't fit a
cover-crop the tile is letterboxed (`contain`) instead. Up to 9 photos are used.
Face detection is best-effort -- if OpenCV or the bundled model
(`app/assets/models/face_detection_yunet_2023mar.onnx`) is unavailable, tiles
fall back to a centered crop, so the collage still renders. Sending a single
photo, or an album with collage off, behaves as before.
