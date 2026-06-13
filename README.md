# Streamclone Scraper

Optional browser scraping microservice for [Streamclone](https://github.com/YOUR_GITHUB_USER/streamclone) analytics (TwitchTracker viewer charts). Firecrawl-compatible `POST /v2/scrape` API with Camoufox/Chromium/CDP.

## Clone layout

```
parent/
  streamclone/
  streamclone-scraper/   ← this repo
```

From the main repo: `make up-scraper` (or `--profile scraper` in Compose). Build context is `../../streamclone-scraper`.

## Quick start

```sh
docker compose up --build
```

- Dashboard: `http://localhost:8000`
- Health: `GET /health`

First Camoufox build downloads browser binaries — allow several minutes.

## Standalone env

Copy `.env.example` to `.env` if present, or set:

| Variable | Default | Notes |
|---|---|---|
| `SCRAPER_BROWSER` | `camoufox` | `camoufox`, `chromium`, or `cdp` |
| `SCRAPER_EPHEMERAL_BROWSER` | `true` | `false` for pooled/persistent profile |
| `SCRAPER_MAX_CONCURRENT` | `1` | Parallel scrapes (needs RAM) |
| `SCRAPER_HEADLESS` | `true` | |
| `PROXY_SERVER` | — | Optional HTTP proxy |
| `SESSION_VAULT_KEY` | — | Fernet key for encrypted Playwright sessions |

Full variable list: see `main.py` and Compose `scraper` service in the main repo.

## API

**`POST /v2/scrape`** — `{ "url": "...", "formats": ["html"], "siteProfile": "twitchtracker" }`

**`GET /health`** — engine status

## Tests

```sh
pip install -r requirements.txt
python -m unittest test_site_profiles.py -v
```

## License

MIT — see [LICENSE](LICENSE).

## Legal notice

Fetches third-party websites for **personal self-hosting** alongside Streamclone. **The operator is solely responsible for compliance** with upstream Terms of Service.
