# Browser video recorder + zoom + Impressum + QWFV address recorder + shareable player (Docker)

Five parts that work together:

1. **Recorder** (`capture_video.py`, `qscript.py`): for every row of a CSV file it records a
   `.webm` video of an automated browser session (Playwright + Chromium) and can capture
   Camtasia-style zoom triggers (`F5` or `window.__zoomAt(x, y)`). When at least one zoom was
   triggered, it writes a JSON sidecar next to the video: `<video>.webm.zoom.json`.
2. **Web service** (`web_service.py`, FastAPI + PostgreSQL) running in Docker Compose: it stores
   uploaded videos + sidecars, queues zoom post-processing, looks videos up by company name and
   serves both the original and the processed video.
3. **Zoom worker** (`zoom_worker.py`, same image, ffmpeg): claims queued jobs and renders the zoom
   with `apply_zoom.py`; the processed URL is stored in PostgreSQL.
4. **Address-entry recorder** (`capture_address_video.py`, `address_entry.py`,
   `checkout_flow.py`): the host-side Playwright recorder. It records the Magento checkout
   address entry with the QWFV Chrome extension (autocomplete/autofill), uploads the video
   through the service and writes the address fields/status back to PostgreSQL.
5. **Shareable player** (`web_service.py` routes `/watch` and `/watch_progress`,
   `templates/watch.html`, `make_video_links.py`): resolves an HMAC link token to a company
   and its uploaded video, renders a native HTML5 player, reports watched time and shows the
   demo-shop end screen.


## Quick start (service)

```bash
cp .env.example .env             # set DB_PASSWORD and VIDEO_LINK_SECRET (the file is git-ignored)
docker compose up --build        # web on http://localhost:8000, API docs on /docs
```

The image installs `ffmpeg`/`ffprobe`, so the worker can render zooms inside Docker. The first
build is slow because it downloads the Debian packages and Python dependencies; later builds use
the cache.

```bash
# original upload (still works exactly as before; no zoom)
curl -F "file=@video/ACME GmbH.webm" -F "company_name=ACME GmbH" \
     http://localhost:8000/upload

# upload + sidecar; the web service queues the zoom automatically
curl -F "file=@video/ACME GmbH.webm" \
     -F "zoom_sidecar=@video/ACME GmbH.webm.zoom.json" \
     -F "company_name=ACME GmbH" \
     http://localhost:8000/upload

curl "http://localhost:8000/get_video_url?company_name=ACME%20GmbH"
curl -i "http://localhost:8000/get_video_url?company_name=unknown"      # 404
curl http://localhost:8000/health
curl http://localhost:8000/videos
```

Data survives restarts: `docker compose down` followed by `docker compose up` keeps the database
and the uploaded videos (named volumes `db_data` and `uploads`). `docker compose down -v` deletes
the volumes, i.e. all data.

Useful commands:

```bash
docker compose logs -f web                     # application logs
docker compose logs -f worker                  # zoom worker logs
docker compose ps                              # health status of the services
docker compose exec db psql -U video_user -d videos \
  -c "select id, company_name, zoom_status, processed_video_url from videos;"
docker compose exec worker ffmpeg -version     # ffmpeg is installed in the image
```

If you change `WEB_PORT`, also set `PUBLIC_BASE_URL` to the address users actually open; the worker
uses it to build the `processed_video_url` stored in PostgreSQL.

## Services

| Service | Image | Notes |
|---|---|---|
| `web` | built from `Dockerfile` (`python:3.12-slim`) | uvicorn with `WEB_CONCURRENCY=2` workers, runs as a non-root user, port `8000:8000`, volume `uploads:/app/uploads` |
| `worker` | the same image (`playwright-zoom-service:local`) | `python -m zoom_worker`, no published port, volume `uploads:/app/uploads`, `init: true`, `stop_grace_period: 60s` |
| `db` | `postgres:16` | volume `db_data:/var/lib/postgresql/data`, loopback port `127.0.0.1:${DB_HOST_PORT:-5432}:5432` for the host-side address recorder |

`docker compose up --build` builds the image through the `web` service; `worker` and the one-off
`enricher` (`--profile tools`) reuse the same `playwright-zoom-service:local` tag, so ffmpeg and the
Python dependencies are installed in exactly one image.

| Variable | Default | Meaning |
|---|---|---|
| `DB_HOST`, `DB_PORT` | `db`/`5432` in compose | PostgreSQL address |
| `DB_NAME`, `DB_USER` | `videos`, `video_user` | database and user |
| `DB_PASSWORD` | **required** | password (from `.env`); `DB_PASSWORD_FILE` reads it from a file (Docker secrets) |
| `DB_POOL_MAX` | `10` | max connections per worker process |
| `DB_CONNECT_RETRIES`, `DB_CONNECT_DELAY` | `30`, `1` s | waiting for the database |
| `UPLOAD_DIR` | `./uploads` (`/app/uploads` in the image) | where videos are stored |
| `MAX_UPLOAD_MB` | `500` | upload size limit |
| `MAX_SIDECAR_KB` | `2048` | zoom sidecar size limit |
| `WEB_PORT` | `8000` | host port published by compose |
| `DB_HOST_PORT` | `5432` | loopback host port for PostgreSQL (set `5433` if a local server already uses 5432) |
| `MAX_COMPANIES_CSV_KB` | `5120` | companies CSV size limit |
| `DEEPSEEK_*`, `ENRICH_MOCK`, `HTTP_*` | see below | Impressum enrichment |
| `PUBLIC_BASE_URL` | `http://localhost:8000` | public base URL used by the worker for `processed_video_url` |
| `VIDEO_LINK_SECRET` | **required for link generation** | HMAC key for opaque `/watch?id=...` tokens; keep it in `.env`/the environment and never commit it |
| `VIDEO_BASE_URL` | `http://localhost:8000` | base URL printed by `make_video_links.py` |
| `FFMPEG_BIN` | `ffmpeg` | ffmpeg binary used by the worker |
| `WORKER_POLL_SEC` | `1` | idle polling interval |
| `ZOOM_TIMEOUT_SEC` | `1800` | ffmpeg timeout per video |
| `ZOOM_MAX_ATTEMPTS` | `3` | attempts before a job is marked failed |
| `WORKER_STALE_SEC` | `1800` | running jobs older than this are re-queued on worker start |

## Zoom capture (recorder)

```bash
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
python -m playwright install chromium

python capture_video.py                                  # input.csv -> ./video
python capture_video.py --headed                         # show the recording browser
python capture_video.py --no-auto-zoom                   # only F5 / __zoomAt trigger a zoom
python capture_video.py --zoom-factor 2.5 --zoom-ramp 0.4
python capture_video.py --server http://localhost:8000 --wait-processed
```

- **F5** toggles the zoom at the current mouse position: the first press starts the zoom-in, the
  second one starts the zoom-out. The overlay calls `preventDefault()` so Chromium does not reload
  the page.
- **`window.__zoomAt(x, y)`** is the programmatic hook; the sample scenario uses it for two demo
  zooms (around the search box and around the first result). The automation never presses F5.
- A colored ring (cyan for `in`, red for `out`) and a `ZOOM 2.0×` badge give the operator visual
  feedback.
- Events are stored as `{"t": seconds, "x": px, "y": px, "type": "in" | "out"}` relative to the
  start of the recording (the moment the video page is created).
- The sidecar is written **only when at least one event exists**; a stale sidecar from an older
  recording is removed otherwise. A failed sidecar write never discards the video.

Example sidecar:

```json
{
  "viewport": {"width": 1280, "height": 720},
  "fps": 25,
  "zoom_factor": 2.0,
  "ramp_sec": 0.5,
  "events": [
    {"t": 3.0, "x": 640, "y": 360, "type": "in"},
    {"t": 8.0, "x": 640, "y": 360, "type": "out"}
  ]
}
```

`--server` uploads the video and, if present, the sidecar. `--wait-processed` polls the job and
previews the processed video when the worker is done (falling back to the original on failure).
A failed row, upload or preview is logged and the batch continues.

Input CSV: UTF-8, `;` delimiter, `"` qualifier, header
`URL;Company Name;Language;Country;Postcode;City;Street;HouseNo`.

## Zoom post-processing

```bash
python apply_zoom.py --video video/ACME_GmbH.webm
python apply_zoom.py --video video/ACME_GmbH.webm --dry-run
python apply_zoom.py --video video/ACME_GmbH.webm --out video/ACME_GmbH_zoomed.webm
python apply_zoom.py --video video/ACME_GmbH.webm --ffmpeg /usr/bin/ffmpeg
```

- Reads `--sidecar` (default `<video>.zoom.json`), pairs each `in` with the next `out`, and renders
  `zoompan`: ease-in ramp → hold → ease-out ramp.
- The crop is `iw/zoom × ih/zoom`, centred on the mouse point and clamped to the frame:
  `x = clamp(px - iw/(2*zoom), 0, iw - iw/zoom)` (same for `y`). Viewport pixels are mapped 1:1 to
  video pixels when the sizes match; otherwise they are scaled.
- Multiple non-overlapping in/out pairs are supported. An `in` without a following `out` holds the
  zoom to the end of the video. If the hold is shorter than two ramps, the ramps shrink so they
  never overlap.
- Output is a new `.webm` (`libvpx-vp9`, `-crf 32`) with the input resolution preserved. The file is
  written atomically via a temporary file, so a reader never sees a partial video.
- No sidecar or no events → the video is copied unchanged (`shutil.copy2`).
- `--dry-run` prints the full ffmpeg command (shell-quoted) and does not encode.
- `--ffmpeg` points at another binary (or use `FFMPEG_BIN`); `ffprobe` is taken from the same
  directory or from `PATH`.
- `--fps`, `--zoom-factor` and `--ramp-sec` override the sidecar values; `--crf`/`--cpu-used` tune
  VP9 encoding (`--cpu-used` 0–8: higher is faster and lower quality).

Legacy sidecars without `type` are accepted: events alternate `in`/`out` in order, starting with
`in`.

## Company import and Impressum enrichment

A CSV with company data is imported into PostgreSQL through a small web form; a standalone
program then opens each company's website, finds its Impressum/Imprint page and asks DeepSeek for
the legally required data as JSON, pruning the page text first so the request stays small.

```bash
cp .env.example .env                # DB_PASSWORD + DEEPSEEK_API_KEY
docker compose up --build

# import: browser form at http://localhost:8000/upload_companies,
#         or curl with the sample file companies.csv
curl -F "file=@companies.csv" http://localhost:8000/upload_companies
curl http://localhost:8000/companies
curl "http://localhost:8000/companies?status=1"

# enrich (one-off container, profile "tools")
docker compose run --rm enricher                                   # pending + non-OK rows
docker compose run --rm enricher --company "ACME GmbH" --limit 1
docker compose run --rm enricher --status 1 --dry-run              # no database writes
```

On the host (without Docker): `python enrich_companies.py --company "ACME GmbH"` after
`pip install -r requirements.txt` and a reachable PostgreSQL.

### CSV format

UTF-8, `;` delimiter, `"` qualifier — the recorder format plus the new `Web` column
(see [`companies.csv`](companies.csv)):

```
URL;Company Name;Language;Country;Postcode;City;Street;HouseNo;Web
https://duckduckgo.com;ACME GmbH;German;Germany;10115;Berlin;Main Street;12;https://www.acme-gmbh.de
```

`Company Name` is the unique key. `Web` may omit the scheme (`www.acme.de`) and may be blank (the
company is imported and later marked `NO_WEBSITE`). A CSV without the `Web` header is accepted and
means "no website" for every row.

### Endpoints

| Method | Path | Purpose |
|---|---|---|
| GET | `/upload_companies` | HTML form for the CSV upload (plus a link to `/companies`) |
| POST | `/upload_companies` | multipart `file`; upsert by `company_name`; returns `{"imported", "updated", "total_rows"}` |
| GET | `/companies` | all rows as JSON; `?status=N`, `?status=ok`, `?status=pending` filter |
| GET | `/companies/<company_name>` | one row (imported + extracted fields), `404` if unknown |

A re-import only updates the CSV columns (`language`, `country`, `postcode`, `city`, `street`,
`house_no`, `web`); `status` and all extracted fields are left untouched, so enrichment results
survive re-imports.

### `companies` table and status codes

Created idempotently from [`schema.sql`](schema.sql) on first use (both the web service and the
enricher do it). The status is an integer, `NULL` meaning "imported, not processed yet":

| Value | Name | Meaning |
|---|---|---|
| `NULL` | (pending) | imported, not yet enriched |
| 0 | `OK` | Impressum parsed **and** `postcode`/`city`/`street`/`house_no` all filled |
| 1 | `NO_IMPRESSUM_LINK_FOUND` | home page has no Impressum/Imprint link |
| 2 | `PARSING_FAILED` | no field detected (empty JSON answer or empty page) |
| 3 | `ADDRESS_INCOMPLETE` | fields detected, but the address is incomplete |
| 4 | `ERROR` | network/HTTP/DeepSeek failure — the batch continues |
| 5 | `NO_WEBSITE` | the `web` column is empty or not a web URL |

Missing VAT/phone/person never downgrades an otherwise OK result.

### How the enricher works

For each selected company (by id; `--status` defaults to pending + non-OK rows, `--limit`,
`--company`):

1. Normalize `web` (`www.x.de` → `https://www.x.de`); empty → `5`.
2. GET the home page, find `<a>` whose text is exactly `impressum`/`imprint`, else an `<a>` whose
   `href` contains it; resolve relative links with `urljoin`; nothing → `1`.
3. GET the Impressum page; BeautifulSoup removes `script/style/noscript/svg/nav/header/footer/form`
   and returns the visible text (never HTML); errors → `4`. The resolved URL is stored.
4. Prune the text to a token budget (below) and log `chars before → after` and the estimated tokens.
5. Ask DeepSeek (`response_format={"type":"json_object"}`, `temperature 0`, JSON retries with
   backoff) and map the answer into the columns; `raw_json` keeps the whole object.
6. Decide the status per §4.6 and write everything back, even on failure (status 4 keeps
   `impressum_url` for traceability).

### Token optimization

`MAX_TEXT_CHARS = 8000` (≈ 2000 tokens at `tokens ≈ chars / 4`); shorter texts are sent unchanged.
Longer ones go through [`impressum.py`](impressum.py):

1. **Boilerplate lines** are dropped: cookie banners, Datenschutz/AGB/menu entries, `© 2024`,
   language switchers, "Zurück nach oben", repeated feature blocks and single filler paragraphs
   longer than 600 characters that contain no legal datum.
2. **Head anchor** — the legal section starts at "Angaben gemäß § 5 TMG/DDG", "Diensteanbieter",
   then "Anbieter"/"Impressum" (strong anchors win, so a menu item "Impressum" at the very top does
   not move the cut into the navigation). Everything before it is the menu/hero and is cut.
3. **Tail anchors** — the last legally required datum marks the end of the legal block: phone
   `+49`/`0049`, VAT `DE` + 9 digits, e-mail, `HRB`/`HRA`/Registergericht/Amtsgericht,
   "Vertreten durch"/Geschäftsführer/"Inhaltlich verantwortlich". `400` characters after it are kept
   as context, the footer is cut.
4. **Sandwich + growing margin** — if the cut is still over the budget, the tail margin grows
   (×1.5, up to `min(4000, budget)`), which covers "Details", "Preise", contact forms after the
   legal data.
5. **Verification** — the result must still contain the head anchor and at least one strong signal;
   otherwise the largest verified block around the strongest signal is used, then a bounded window.
   A final cap guarantees that no request ever exceeds the budget even for pathological pages.

The per-company log line is e.g. `chars 12488 -> 187 (tokens ~3122 -> ~46, saved 99%);
cutoff=sandwich; anchors=email, handelsregister, phone, responsible, vat`.

### DeepSeek configuration

| Variable | Default | Meaning |
|---|---|---|
| `DEEPSEEK_API_KEY` | **required** | provided by the instructor; kept in `.env` (git-ignored) or the environment |
| `DEEPSEEK_MODEL` | `deepseek-chat` | model alias |
| `DEEPSEEK_BASE_URL` | `https://api.deepseek.com` | OpenAI-compatible base URL |
| `DEEPSEEK_MAX_TOKENS`, `DEEPSEEK_TIMEOUT`, `DEEPSEEK_RETRIES` | `1024`, `60`, `3` | answer budget and retry policy |
| `HTTP_TIMEOUT`, `HTTP_DELAY_SEC`, `HTTP_USER_AGENT` | `20`, `0.5`, browser UA | polite crawling of company sites |
| `ENRICH_MOCK` | `0` | `1` uses a deterministic fake answer — offline demo/CI only, no key needed |

The key is never hard-coded, never logged and never baked into the image (compose passes it at
runtime only).

## QWFV postal-address recording

`capture_address_video.py` walks the `companies` table, selects rows without a video, ensures the
four postal-address columns are present (Impressum/DeepSeek fallback when they are not),
opens the company's Magento shop, adds a product, reaches the checkout shipping-address form and
records the QWFV address entry with Playwright's per-page screencast API:

* country = **Deutschland**;
* postcode typed with a real mouse click;
* city auto-filled by QWFV, or typed letter by letter (500–700 ms after each letter) and selected
  from the suggestion list with a mouse click;
* street typed letter by letter and selected from the suggestion list;
* house number appended after the street, separated by a blank.

The video is uploaded through the existing `POST /upload` endpoint and the company row is updated
(`postcode`, `city`, `street`, `house_no`, `status`, `updated_at`). The order is never submitted.

### Install the QWFV extension

The extension zip is not committed. Download and unpack it so that `manifest.json` is directly in
the extension folder:

```bash
curl -L -o qwfv.zip \
  https://download.qaddress.com/test/qwfv-integration-chrome-extension-1.0.0.zip
mkdir -p extensions/qwfv-integration-chrome-extension-1.0.0
unzip -o qwfv.zip -d extensions/qwfv-integration-chrome-extension-1.0.0
```

The browser is always **headed** Playwright Chromium launched with
`launch_persistent_context`; `--load-extension` is passed for that profile. Google Chrome/Edge
removed the unpacked-extension flags, so do not use `--channel chrome`/`msedge` here. On a server
without a display use `xvfb-run -a`.

> **QWFV 1.0.0 has no background service worker.** Its `manifest.json` contains only a content
> script (Manifest V3). `context.service_workers` is therefore empty; the tool verifies the
> extension through Chromium's profile (`Default/Preferences` → `extensions.settings[].path`) and
> through the functional `qautocomplete="on"` marker QWFV puts on the checkout inputs. If a future
> extension version adds a service worker, its id is logged as well.

### Start the database/service

`compose.yml` publishes PostgreSQL only on loopback so the host-side recorder can use the same
database. If a local PostgreSQL already listens on 5432, use `5433`:

```bash
cp .env.example .env                  # DB_PASSWORD + DEEPSEEK_API_KEY
DB_HOST_PORT=5433 docker compose up -d db web
DB_PORT=5433 python capture_address_video.py --limit 1
```

`QWFV_*` variables can be exported or put into `.env` (see [`.env.example`](.env.example)). DB
settings are the service/enricher ones (`DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, `DB_PASSWORD`); the
DeepSeek key is used only when the Impressum fallback runs.

### Run

```bash
# one company, exactly as it appears in the companies table
python capture_address_video.py --company "ACME GmbH" --limit 1

# batch, writing a per-company results JSON
python capture_address_video.py --limit 5 --output address_results.json

# resolve addresses only (no browser, no DB writes, no upload)
python capture_address_video.py --dry-run --limit 3

# validate the extension folder and the profile id
python capture_address_video.py --check-extension

# re-record a company that already has a video
python capture_address_video.py --company "ACME GmbH" --force

# server without a physical display
xvfb-run -a python capture_address_video.py --limit 1
```

Important flags: `--company`, `--limit`, `--extension-dir`, `--profile-dir`, `--fresh-profile`,
`--server`, `--video-dir`, `--width/--height`, `--stop-on-first`, `--env-file`, `--output`,
`--letter-delay-ms` (validated to 500–700), `--autofill-timeout`, `--checkout-timeout`,
`--country/--country-label`, `--suggestion-selector`, `--allow-manual-fallback`, `--no-upload`,
`--force`, `--dry-run`.

The main `QWFV_*` environment variables are mirrored from the flags:

| Variable | Default | Meaning |
|---|---|---|
| `QWFV_EXTENSION_DIR` | `./extensions/qwfv-integration-chrome-extension-1.0.0` | unpacked extension (`manifest.json` directly inside) |
| `QWFV_PROFILE_DIR` | `./.chrome-profile` | persistent Chrome profile; keeps the extension installed |
| `QWFV_SERVER` | `http://localhost:8000` | web-service base URL |
| `QWFV_VIDEO_DIR` | `./address_videos` | generated `.webm` files |
| `QWFV_OUTPUT` | `address_results.json` | results JSON |
| `QWFV_WIDTH`, `QWFV_HEIGHT` | `1280`, `720` | viewport and recorded frame size |
| `QWFV_COUNTRY`, `QWFV_COUNTRY_LABEL` | `DE`, `Deutschland` | country selected before address entry |
| `QWFV_LETTER_DELAY_MS` | `600` | pause after each letter (validated 500–700) |
| `QWFV_AUTOFILL_TIMEOUT` | `8` | seconds to poll the city after the postcode |
| `QWFV_CHECKOUT_TIMEOUT` | `60` | seconds to wait for the address form |
| `QWFV_RECORD_HOLD_MS` | `800` | hold the final filled form on camera |

### What the tool does

1. Selects `companies` rows where no `videos` row exists or `videos.video_url` is empty. A
   company with a video is skipped; `--force` overrides that for a demo/re-run.
2. Checks `postcode/city/street/house_no`. If any is empty, it calls the
   `enrich_companies.enrich_company` Impressum extraction and fills **only the missing** columns
   (`COALESCE(NULLIF(BTRIM(...), ''), ...)`); non-empty values are never overwritten. An address
   that still cannot be completed is marked `status = 3` (ADDRESS_INCOMPLETE) and skipped.
3. Dismisses cookie/consent overlays, detects Cloudflare/non-Magento shops and adds a product
   through the standard Magento selectors. The cart is verified independently in
   `localStorage['mage-cache-storage']`; the agent's self-report is not used.
4. Opens the cart, presses “Zur Kasse”/“Proceed to Checkout” and waits for the visible
   shipping-address form. If the URL stays on `/checkout/cart/`, it falls back to `/checkout/`.
5. Calls `page.screencast.show_actions(cursor="pointer", duration=800)` and only then
   `page.screencast.start(path=...)`. `record_video_dir` is not enabled at the same time.
6. Runs the deterministic address scenario in `address_entry.py`, stops the screencast, uploads
   the `.webm` with `video_client.UploadVideo` and writes the results JSON atomically after every
   company. The order is never placed.

The QWFV suggestion DOM is `.q-autocomplete-suggestion` with a `val` attribute inside
`.q-autocomplete-suggestions`. For a city the visible text can be `10115 Berlin` while `val` is
`Berlin`; the detector therefore matches `val` first, then trimmed text, then a normalized
street-abbreviation prefix (`Straße`/`Str.`). The selectors are configurable with
`--suggestion-selector` and the generic fallbacks (`[role=option]`, `[role=listbox] li`, …) are
used for other autocomplete widgets.

### Results JSON

The default output is `address_results.json`; `samples/address_results.sample.json` is a committed
example. Each company entry looks like:

```json
{
  "company_name": "ACME GmbH",
  "status": "recorded",
  "db_status": 0,
  "video_path": "/.../address_videos/01_ACME_GmbH.webm",
  "video_url": "http://localhost:8000/media/01_ACME_GmbH.webm",
  "address_source": "db",
  "country": "DE",
  "city_autofilled": true,
  "city_suggestion_used": false,
  "street_suggested": true,
  "extension_loaded": true,
  "extension_id": "pgmedpmffijjjmnkkhnmgcenlgfikhhf",
  "checkout_url": "https://shop.example/checkout/#shipping",
  "error": null
}
```

Statuses: `recorded`, `upload_failed`, `recording_failed`, `address_incomplete`, `no_website`,
`unsupported_country`, `checkout_failed`, `cloudflare_blocked`, `platform_mismatch`,
`login_required`, `add_to_cart_failed`, `extension_inactive`, `navigation_failed`, `dry_run`.
`details` keeps the filled values, the suggestion list actually seen, the cart/ground-truth data
and the extension marker for diagnosis.

### Tests and sample

```bash
pip install -r requirements-dev.txt
python -m playwright install chromium
pytest -m "not integration and not docker"       # pure unit tests, no Playwright needed
pytest -m integration tests/test_address_entry_integration.py
```

The unit tests cover suggestion matching (including the QWFV `val`/text discrepancy), address
merging (never overwrite), status decisions, CLI/env defaults and the DB query shape. The
integration test uses a fake QWFV DOM and a real Chromium, so it needs no extension/network.
The committed sample was produced against a **real Magento shop** (`samenfest.de`) with the
real QWFV extension, the PostgreSQL schema and the upload endpoint; see
`samples/address_results.sample.json` and `samples/videos/01_Samenfest.webm`. The video shows
Deutschland, postcode `79111`, the auto-filled `Freiburg`, the QWFV suggestion list for the street
and the final `Erica-Sinauer-Str. 10`; the cursor and click annotations are visible. The mock fixture
is used by the integration test and is also useful for a local demo:

```bash
python -m http.server 8090 --directory tests/fixtures/mock_shop
```

### Known limits

* QWFV only enhances checkout forms it recognises (standard Magento `.form-shipping-address`,
  Hyva/Mageplaza selectors). If the form is not marked, the default is to skip with
  `extension_inactive` rather than record a misleading manual video; `--allow-manual-fallback`
  records anyway and marks `extension_loaded=false`.
* Non-German rows are skipped with `unsupported_country` because the recorder requires
  country = Deutschland.
* Re-running skips companies that already have a non-empty `videos.video_url`; `--force` is for
  deliberate re-recording/samples.

## API

| Method | Path | Purpose |
|---|---|---|
| POST | `/upload` | multipart `file` + `company_name` + optional `zoom_sidecar`; stores the file(s), upserts the record and queues the zoom when a sidecar is present |
| GET | `/get_video_url?company_name=...` | returns `company_name`, `video_url`, `processed_video_url`, `zoom_status`, `zoom_error`; `404` if unknown |
| GET | `/media/<filename>` | serves an uploaded or processed video (plays in a browser) |
| GET | `/videos` | lists all records, including zoom fields |
| GET | `/videos/{id}` | one record with its zoom status |
| POST | `/videos/{id}/process` | queue (or re-queue) processing of an uploaded video; `409` if it has no sidecar |
| GET | `/jobs/{id}` | job status (`pending/running/done/failed/skipped/cancelled`), error and processed URL |
| POST | `/jobs/{id}/process` | manual retry of a finished/failed job; `409` if it is still active |
| GET | `/watch?id=<token>` | opaque share link; renders the native player or returns 404 for an unknown token |
| POST | `/watch_progress` | JSON `{token, seconds}`; stores the longest watch time, ignoring views ≤ 5 s |
| GET | `/health` | liveness + database check |

### Database

PostgreSQL table `videos(id, company_name UNIQUE, file_path, video_url, zoom_sidecar_path,
processed_file_path, processed_video_url, zoom_status, zoom_error, processed_at, created_at,
updated_at)`. Only filesystem paths and URLs are stored, never video bytes. Uploading the same
`company_name` again updates the existing row (`INSERT ... ON CONFLICT (company_name) DO UPDATE`,
no duplicates), cancels an older pending/running job and clears the old processed URL.

`zoom_jobs(id, video_id, status, attempts, error, created_at, started_at, finished_at)` tracks the
worker queue. A partial unique index prevents two active jobs for the same video. The worker claims
work with `FOR UPDATE SKIP LOCKED`, so several workers can share the queue safely.

The `companies` table also has `link_token` (unique HMAC token, `NULL` until
`make_video_links.py` runs) and `video_opened` (integer seconds, default `0`).

### Status lifecycle

```
none ──(sidecar upload)──► pending ──► running ──► done
                                   └────────────► failed
                                   └────────────► skipped   (sidecar file disappeared)
                                   └────────────► cancelled (re-upload superseded it)
```

The processed file is stored next to the original as `<name>_zoomed.webm`; its URL is written to
`videos.processed_video_url` and served by `GET /media/<filename>`.

## Shareable video player

Generate the opaque links after videos exist. The token is
`HMAC-SHA256(VIDEO_LINK_SECRET, str(company_id))`; the raw database id is never placed in
the URL. The company id can only be recovered by trying candidates against the server, so
neighbouring ids cannot be guessed from the link.

```bash
# local host, with the same DB_* values as the service
VIDEO_LINK_SECRET="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
VIDEO_BASE_URL=http://localhost:8000 python make_video_links.py

# inside the Docker stack
docker compose exec web python make_video_links.py --base-url http://localhost:8000
docker compose exec web python make_video_links.py --company "ACME GmbH"
docker compose exec web python make_video_links.py --force   # after rotating the secret
```

The script prints one `/watch?id=...` URL per company that has a row in `videos`. Existing
tokens are kept unless `--force` is used; changing `VIDEO_LINK_SECRET` therefore requires
`--force` to replace every token.

`GET /watch?id=<token>` renders `templates/watch.html` with a native `<video controls>`
element. The page:

- sends actual playing time to `POST /watch_progress` on `ended` and on `pagehide` /
  `beforeunload` (using `navigator.sendBeacon` with a `keepalive` fetch fallback);
- does not count paused, buffering or seeking time;
- shows the static `Try our Demo Shop` link after the `ended` event.

The server accepts only finite, non-negative seconds, clamps values above 24 hours, ignores
views of 5 seconds or less, and updates `companies.video_opened` with `GREATEST(...)` so the
longest observed view wins. Unknown tokens return 404.

## Tests

```bash
pip install -r requirements-dev.txt

pytest -m "not integration and not docker"   # unit tests only
pytest -m integration                         # ffmpeg + Playwright capture
RUN_DOCKER_TESTS=1 pytest -m docker           # full Docker stack (builds an isolated project)
```

- Unit tests cover the zoom-filter generation, coordinate mapping/clamping, ramp frame math,
  multiple pairs, open-ended zooms, sidecar parsing, legacy sidecars without `type`, and the
  "no events → copy unchanged" path.
- Enrichment tests cover CSV parsing/upsert helpers, the `companies` endpoints, URL/link discovery,
  visible-text extraction, the pruning pipeline (head/tail anchors, growing margin, fallbacks,
  before/after counts), the DeepSeek client (mocked: retries, blank answers, auth errors) and the
  enrichment pipeline (all status codes, persistence, batch continuation).
- The ffmpeg integration test generates a `testsrc` clip, applies the zoom and checks the output
  resolution/duration; it is skipped if ffmpeg is not installed.
- The Playwright test checks `window.__zoomAt`, F5, the on-screen ring and sidecar writing; it is
  skipped if the Chromium browser is not installed.
- Address-entry tests cover the QWFV `val`/visible-text discrepancy, street-abbreviation matching,
  address merging that never overwrites non-empty columns, the company/video selection query,
  CLI/env validation and a real-Chromium address scenario with a fake QWFV DOM.
- Shareable-player unit tests cover HMAC token generation, route registration, schema
  columns, the native-video template and the end-screen link. The routes are also exercised
  manually against the Docker/local web service (playback, 5-second threshold, GREATEST, 404).
- The Docker tests build isolated projects: one on port `18080` (video + zoom worker) and one on
  `18081` (CSV import, re-import guarantees, enrichment in `ENRICH_MOCK=1` mode against a fixture
  website, statuses 0/5/1, token-log). Both are opt-in and tear down their volumes afterwards.

## Continuous integration

[`.github/workflows/ci.yml`](.github/workflows/ci.yml) runs on every push to `master`, on pull
requests and on demand:

| Job | What it does |
|---|---|
| `Unit tests` (Python 3.9 and 3.12) | `pip install -r requirements-web.txt pytest`, then `pytest -m "not integration and not docker"` |
| `Zoom post-processing (ffmpeg)` | installs ffmpeg, runs `tests/test_apply_zoom_integration.py` |

Python 3.9 is the minimum supported version, 3.12 is the version of the Docker image. The
Playwright-based tests skip themselves when Playwright is not installed (the CI unit job keeps
CI fast and deterministic); the Docker end-to-end tests stay opt-in (`RUN_DOCKER_TESTS=1`)
because they need a Docker daemon.

`requirements-dev.txt` marks Playwright with an environment marker
(`; python_version < "3.15"`) so a newer local interpreter can still install the rest.

## Design notes

- **FastAPI/uvicorn instead of Apache/mod_wsgi.** The video web service is an ASGI
  app; uvicorn keeps lifespan events, streaming uploads and `FileResponse` working. Apache with a
  reverse proxy can still be put in front of `web` later.
- **The address recorder records only the address entry.** Cart/checkout navigation is
  deterministic Playwright, not an agent loop: the screencast must start exactly when the
  address form becomes visible, and agent latency would make that moment unpredictable.
- **Zoom is a post effect**, not a live zoom: Playwright records a fixed viewport and the worker
  renders the effect with ffmpeg. `record_video_size == viewport`, so mouse pixels map 1:1.
- **The worker is a separate container** so ffmpeg never blocks HTTP requests and the queue survives
  a restart. It uses the same image and the same `uploads` volume as `web`.
- **Uploaded videos are served by the application** (`/media/...`); for a larger deployment they
  would be served by a proxy or object storage.
- The database password is not in git: `.env` is ignored, `.env.example` holds a placeholder, and
  compose refuses to start without `DB_PASSWORD`. For production use Docker secrets
  (`DB_PASSWORD_FILE` is supported by the application).
- The processed output is written through a temporary file + atomic rename; a failed ffmpeg run
  keeps the original video untouched.
- DuckDuckGo may answer automated recorder sessions with HTTP 418 or a captcha depending on the
  network; the recorder then returns `None` for that row and continues.

## Troubleshooting

| Symptom | What to check |
|---|---|
| `ffmpeg not found` in the worker | rebuild the image (`docker compose build web`) and check `docker compose exec worker ffmpeg -version`; or set `FFMPEG_BIN` |
| `zoom_status = failed` | `GET /jobs/{id}` (`zoom_error`) or `docker compose logs worker`; the original video is intact |
| `zoom_status = skipped` | the job found no sidecar file; upload `zoom_sidecar` or run `apply_zoom.py` locally (a video uploaded without a sidecar gets `none`, not `skipped`) |
| processed URL points to the wrong host | set `PUBLIC_BASE_URL` to the public address (and keep `WEB_PORT` in sync) |
| `apply_zoom.py --dry-run` says "no zoom events" | `<video>.zoom.json` is missing or its `events` list is empty; a copy is intentional |
| VP9 encoding is slow | raise `--cpu-used` (0–8) or `--crf` to trade quality for speed, or run more workers |
| `QWFV extension not found` | unpack the zip into `extensions/qwfv-integration-chrome-extension-1.0.0` so `manifest.json` is directly inside; or pass `--extension-dir` |
| `cannot launch headed Chromium` | the extension and screencast need a display; run `xvfb-run -a python capture_address_video.py ...` |
| `extension_inactive` | QWFV did not mark the checkout inputs (`qautocomplete="on"`); the theme/form is unsupported. Use `--allow-manual-fallback` only for debugging |
| no QWFV service worker | expected for QWFV 1.0.0; the tool verifies the id through `Default/Preferences` and the DOM marker |
| `Cannot connect to PostgreSQL` | start `docker compose up -d db web` and check `DB_HOST_PORT`/`DB_PORT`; compose publishes only on `127.0.0.1` |
| `DEEPSEEK_API_KEY is not set` | put the key into `.env` next to `compose.yml`, or export it; `docker compose config` should show it under `enricher` |
| `VIDEO_LINK_SECRET is not set` | add a long random value to `.env` (see `.env.example`) or export it before running `make_video_links.py` |
| `/watch?id=...` returns 404 | the token is unknown or was replaced; regenerate links with `make_video_links.py --force` |
| `/watch` returns 400 | the `id` query parameter is missing |
| a company ends as `4 (ERROR)` | `docker compose run --rm enricher --company "<name>"` and read the HTTP/API message; the `impressum_url` already found is kept |
| the enrichment seems to send the whole page | check the per-company `chars ... -> ...` line; if it says "under threshold", the page is simply short |
| status `1` although the site has an Impressum | the link is probably rendered by JavaScript or named differently; the fallback is exact text or href matching |
