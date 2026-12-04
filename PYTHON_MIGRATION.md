# Hanime Soul Python + Pyrogram migration

## Active episode source: WatchHentai only

The Python/Pyrogram worker uses the WatchHentai API as its only catalogue and media provider.

- `/search <title>` searches WatchHentai and returns matching series.
- Selecting a series lists its canonical episodes from `/api/series/:slug`.
- Single-episode and full-series uploads are supported. Bulk uploads run sequentially in ascending episode-number order.
- Episode job and mapping keys use `watchhentai:<episode-slug>`, matching the key format already used by the TypeScript worker.
- Media resolution tries WatchHentai `/api/watch/:slug` player sources first, then `/api/download/:slug`, then direct extraction from WatchHentai's own episode/download pages.
- Only real media URLs are accepted. WatchHentai HTML pages, JWPlayer iframe pages, and download landing pages are not treated as playable video files.
- If all WatchHentai media URLs fail, the episode is marked failed and the bulk queue continues. The worker does not fall back to Hanime, HentaiHaven, AniWorld, or another catalogue.
- Source selection prefers `VIDEO_QUALITY` and then tries the remaining available resolutions in nearest-lower/next-higher order.
- Downloaded media is validated, processed with FFmpeg, and posted through Pyrogram. Existing Telegram channel mapping, duplicate protection, upload status, resend, peer preflight, and upload heartbeats remain enabled.

## WatchHentai API

The API base defaults to the same value used by the existing TypeScript worker:

- `WATCHHENTAI_API_BASE` — defaults to `https://watchhentai-api.vercel.app/api`; set it to your own deployed API's `/api` URL when using a different deployment.

Required API routes:

- `GET /search?q=<title>`
- `GET /series/<series-slug>`
- `GET /watch/<episode-slug>`
- `GET /download/<episode-slug>`

The provider accepts the documented `{ success, data }` response envelope and normalizes its series and source structures.

## Telegram and database configuration

Required:

- `TELEGRAM_BOT_TOKEN`
- `MONGODB_URL`
- `TELEGRAM_ADMIN_IDS` (or supported legacy `ADMINS` / `ADMIN_IDS`)
- `API_ID` or `TELEGRAM_USER_API_ID`
- `API_HASH` or `TELEGRAM_USER_API_HASH`

For automatic dedicated-channel creation and larger MTProto uploads:

- `TELEGRAM_USER_SESSION` — a valid Pyrogram user session string for an account allowed to create channels and post to destination channels.
- `BOT_USERNAME` — optional; the worker can resolve the bot username itself.

Optional:

- `MAIN_CHANNEL` — destination for manual uploads without a saved episode mapping.
- `VIDEO_QUALITY` — preferred source/output height; defaults to 720.
- `FFMPEG_THREADS` — encoding threads; defaults to 2.
- `PRIORITY_STICKER_ID` / `STICKER_ID` — sticker configuration.
- `TELEGRAM_CLOUD_UPLOAD_LIMIT_BYTES` — threshold for switching to the user session; defaults to about 48 MiB.

A series upload creates or reuses a dedicated Telegram channel, saves its episode mappings, and processes the selected episodes in order. Normal uploads skip completed episode jobs; use `/resend watchhentai:<episode-slug>` for an intentional repost.

## Media and Telegram safeguards

- Python 3.11 or newer and FFmpeg/FFprobe are required.
- The worker verifies that a non-empty local video exists before FFmpeg processing and Telegram upload.
- Telegram peer resolution is checked with the same account that posts the card and file. It does not silently switch to another channel or sender after a peer failure.
- Files above the configured Bot API limit use the separately authorized Pyrogram user session. Store that session only in hosting secrets/config vars, never in source control or chat.

## Run the worker

```bash
python -m venv .venv
. .venv/bin/activate
pip install -r requirements-pyrogram.txt
python -m python_app

# Generate a Pyrogram user session locally when needed
python -m python_app.session
```

The GitHub Actions workflow checks Python compilation, imports, FFmpeg runtime setup, and offline unit tests. Passing those checks does not prove the deployed WatchHentai API/CDN or Telegram credentials are reachable/authorized from the hosting provider. A real test episode and test channel are still required before claiming a live upload succeeded.


## Media integrity and source fallback

The WatchHentai provider remains the primary catalogue and media source. If every WatchHentai source fails download or media validation, the Python worker may try the secondary HentaiHaven playback API using the matched series title and the episode number parsed from the WatchHentai episode slug. It refuses ambiguous series matches or missing episode numbers rather than uploading a different episode.

- `HENTAIHAVEN_API_BASE` defaults to `https://haven.reyamika.eu.cc/api`.
- HentaiHaven stream URLs are resolved immediately before download; stream/variant request headers are forwarded.
- `MIN_EPISODE_BYTES` defaults to 262144 (256 KiB).
- `MIN_EPISODE_DURATION_SECONDS` defaults to 10.
- Both downloaded source and FFmpeg output must pass ffprobe checks for a real video stream, plausible dimensions, sufficient duration and minimum size. Tiny HTML/error/placeholder files are rejected before Telegram upload.
- If both providers fail, the job is marked failed and the bulk queue reports the failed episode; it must not mark the episode completed.
