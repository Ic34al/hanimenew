# HanimeNew Python + Pyrogram migration

## Branch safety
This work is isolated on `migration/python-pyrogram`. The existing production TypeScript worker and its `Procfile` remain unchanged. Do not deploy this branch until provider and Telegram integration tests have passed with the real deployment configuration.

## Implemented in this branch
- Pyrogram/Pyrofork Telegram bot entry point and admin command handlers.
- H-anime search across Hanime, WatchHentai and HentaiHaven.
- WatchHentai series/episode listing and HentaiHaven series/episode listing.
- Episode resolution for the three providers, MAL metadata enrichment, poster/card generation, FFmpeg media processing and Telegram posting.
- MongoDB duplicate protection and intentional repost support.
- Per-episode channel mappings and dedicated channel creation through a separately authorized Pyrogram user session.
- Mapped-channel failure fallback to `MAIN_CHANNEL`.
- GitHub Actions syntax/import checks and unit smoke tests.

## Not yet proven / remaining parity work
A passing GitHub Actions run proves only Python compilation, module imports and local unit tests. It does not verify provider availability, current provider HTML/API formats, MAL credentials, MongoDB network access, Pyrogram authorization, channel permissions, or actual media downloads/uploads.

The Python branch is not yet a verified drop-in replacement for the TypeScript worker. In particular, compare and complete parity for:
- WatchHentai's HTML player scraping fallback when its API does not return direct sources.
- Rule34 provider/search endpoints and the RSS API/commands.
- Exact original card layout and all metadata fields.
- Original large-file upload progress, local Bot API behavior and compression fallback.
- Dedicated-channel reuse and the original settings/mapping metadata.
- Runtime tests using real provider responses and a private test Telegram channel.

## Configuration
The worker requires `TELEGRAM_BOT_TOKEN`, `MONGODB_URL`, `TELEGRAM_ADMIN_IDS`, `API_ID` (or `TELEGRAM_USER_API_ID`) and `API_HASH` (or `TELEGRAM_USER_API_HASH`). Large uploads and dedicated channel creation additionally require a separately authorized Pyrogram `TELEGRAM_USER_SESSION`. A Teleproto session string is not interchangeable with a Pyrogram session string.

Optional settings include `MAIN_CHANNEL`, `LOG_CHANNEL_ID`, `WATCHHENTAI_API_BASE`, `MAL_CLIENT_ID`, `HANIME_QUALITY`, `PRIORITY_STICKER_ID`, and `STICKER_ID`.


### HENTAI_API test adapter

The Python worker includes an opt-in adapter for [mdtahseen7/HENTAI_API](https://github.com/mdtahseen7/HENTAI_API). Deploy that repository as its own Bun/Node service and set `HENTAI_API_BASE_URL` to the HTTPS base URL. Set `HENTAI_API_KEY` only if your instance requires a key. Search with `/hapisearch <hanime|hh|hentaitv|oppai> <title>`, then test a returned item with `/upload hentaiapi:<provider>:<id>`. HentaiCity has no search route in the upstream API; it requires a known ID. This adapter is opt-in and leaves the existing WatchHentai search/upload path unchanged. It extracts direct MP4/HLS candidates only; the existing downloader must still retrieve real media bytes, and HLS requires FFmpeg to fetch/merge segments. A returned URL alone is not proof of a successful download.

## Run in an isolated environment
```bash
python -m venv .venv
. .venv/bin/activate
pip install -r requirements-pyrogram.txt
python -m python_app
```

Keep the live TypeScript worker deployed until all integration tests pass.
