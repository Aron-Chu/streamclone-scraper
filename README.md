# Streamclone Scraper

Self-hosted Firecrawl-compatible scraping microservice for Streamclone analytics. Uses Playwright (Camoufox, Chromium, or CDP) to fetch HTML — especially TwitchTracker stream pages with `meta#ecs` viewer charts and Highcharts data.

MIT licensed. Pair with the main [Streamclone](https://github.com/YOUR_GITHUB_USER/streamclone) repo for full analytics sync.

## Purpose

- **`POST /v2/scrape`** — Firecrawl-compatible scrape API (HTML, raw HTML, markdown).
- **TwitchTracker** — waits for chart markers, extracts Highcharts viewer series when `meta#ecs` is blocked, validates stream list/detail pages.
- **General scraping** — any URL with optional proxy, main-content extraction, and configurable timeouts.

Inside Streamclone Compose, analytics calls `FIRECRAWL_API_URL=http://scraper:8000/v2/scrape` via `SyncService.scrapeTwitchTracker`.

## Clone layout (required for Streamclone Compose)

Compose in the main repo expects this sibling path:

```
parent/
  streamclone/
  streamclone-scraper/   ← this repo
```

From `streamclone/deploy/docker-compose.yml`, build context is `../../streamclone-scraper`.

## Quick start (standalone)

**Prerequisites:** Docker with `docker compose`.

```sh
cd streamclone-scraper
docker compose up --build
```

Open **`http://localhost:8000`** for the test dashboard. Health: **`GET /health`**.

First Camoufox build downloads browser binaries — allow several minutes.

## API

### `POST /v2/scrape`

Request body:

```json
{
  "url": "https://twitchtracker.com/streamer/streams/123456789",
  "formats": ["html"],
  "onlyMainContent": false,
  "useProxy": null,
  "timeout": 30000
}
```

| Field | Description |
|---|---|
| `url` | Target URL (required) |
| `formats` | `html`, `rawHtml`, `markdown` (default: `html`) |
| `onlyMainContent` | Extract `<main>`, `<article>`, or content div when true |
| `useProxy` | `true` / `false` / `null` (auto: proxy for reddit.com and twitchtracker.com unless Camoufox/CDP) |
| `timeout` | Navigation timeout in ms (default 30000; TwitchTracker uses at least 90000) |

Response:

```json
{
  "success": true,
  "data": {
    "html": "...",
    "usedProxy": false,
    "responseTimeMs": 4200
  }
}
```

On failure: `{ "success": false, "error": "..." }`.

### Other endpoints

| Method | Path | Description |
|---|---|---|
| `GET` | `/health` | Browser engine, mode, profile path |
| `GET` | `/` | Browser test UI |
| `POST` | `/v2/prepare` | Warm-check (ephemeral mode launches on scrape) |
| `GET` | `/channels/summary/{login}` | Mock TwitchTracker summary (dev) |

## Browser engines

Set `SCRAPER_BROWSER`:

| Value | Description |
|---|---|
| `camoufox` | Default. Patched Firefox via Camoufox; best for Cloudflare-heavy sites |
| `chromium` | Stock Playwright Chromium |
| `cdp` | Attach to host Chrome (see `CDP_*` vars) |

**Profile modes:**

- **Ephemeral** (`SCRAPER_EPHEMERAL_BROWSER=true`, default) — launch per scrape, close after (lower RAM).
- **Persistent** — reuse browser/context; profile stored in `CAMOUFOX_PERSISTENT_PROFILE` or `BROWSER_PROFILE_DIR` (Compose volume `/data`).

Warm Cloudflare cookies once (main repo script):

```powershell
# From streamclone repo root on Windows
.\scripts\warm-camoufox-profile.ps1
```

Benchmark engines: `python benchmark_browsers.py` in this repo.

## Environment variables

| Variable | Default | Description |
|---|---|---|
| `SCRAPER_BROWSER` | `camoufox` | `camoufox`, `chromium`, or `cdp` |
| `SCRAPER_HEADLESS` | `true` | Headless browser |
| `SCRAPER_EPHEMERAL_BROWSER` | `true` | Close browser after each scrape |
| `SCRAPER_ALLOW_MOCK_FALLBACK` | `false` | Return mock TwitchTracker HTML when blocked |
| `CAMOUFOX_GEOIP` | `false` | Camoufox GeoIP |
| `CAMOUFOX_PERSISTENT_PROFILE` | `/data/camoufox-profile` | Camoufox profile directory |
| `BROWSER_PROFILE_DIR` | `/data/chrome-profile` | Chromium profile directory |
| `CDP_URL` | — | Existing Chrome DevTools URL |
| `SCRAPER_CDP_EPHEMERAL` | `false` | Ephemeral CDP sessions |
| `CDP_DEBUG_PORT` | `9222` | Local CDP port when launching Chrome |
| `CDP_CHROME_PATH` | — | Path to Chrome/Chromium binary |
| `PROXY_SERVER` | — | HTTP proxy (e.g. `http://host:port`) |
| `PROXY_USERNAME` | — | Proxy auth username |
| `PROXY_PASSWORD` | — | Proxy auth password |
| `PROXY_BYPASS` | — | Comma-separated bypass hosts (e.g. `twitchtracker.com`) |

## Troubleshooting

### Cloudflare / incomplete TwitchTracker pages

- Use **Camoufox** with a warmed profile (`warm-camoufox-profile.ps1` in main repo).
- Set `PROXY_BYPASS=twitchtracker.com` in Compose so analytics does not force datacenter proxies on Tracker URLs.
- For dev-only bypass: `SCRAPER_ALLOW_MOCK_FALLBACK=true` (mock HTML, not production data).

### Windows localhost / Docker

If `http://localhost:8000` behaves oddly through WSL relay, run diagnostics from the main repo:

```powershell
.\scripts\diagnose-scraper.ps1 -UseDocker
```

See [Streamclone windows-dev steering](https://github.com/YOUR_GITHUB_USER/streamclone/blob/main/.kiro/steering/windows-dev.md).

### Scraper logs

```sh
docker logs streamclone-scraper -f
```

## Relationship to Streamclone

| Streamclone piece | Scraper role |
|---|---|
| `analytics` service | Calls `/v2/scrape` for TwitchTracker stream history and detail pages |
| `deploy/docker-compose.yml` | Builds and runs `scraper:8000`, volume `scraper-profile` |
| `FIRECRAWL_API_URL` | Points analytics at `http://scraper:8000/v2/scrape` |

## License

MIT — see [LICENSE](LICENSE).

## Legal notice

This service fetches third-party websites (including TwitchTracker) for **educational and personal self-hosting** alongside Streamclone. It is **not affiliated with or endorsed by Twitch, TwitchTracker, or other upstream providers**. Automated scraping may violate those sites' Terms of Service; **the operator is solely responsible for compliance**.
