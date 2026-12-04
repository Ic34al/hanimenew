# Hanime Soul Python + Pyrogram migration

## Branch safety

Work is isolated on migration/python-pyrogram. The existing production TypeScript worker and its deployment entry points remain unchanged. Do not deploy this branch until provider and Telegram integration tests have passed with the real deployment configuration.

## Active provider: WatchHentai API only

The Python worker uses the WatchHentai scraping API (`WATCHHENTAI_API_BASE_URL`, default `https://watchhentai-api.vercel.app/api`) as its only active media provider. The previous AniWorld/HentaiHaven mirror resolver is no longer used.

- /search <title> searches WatchHentai via `/api/search?q=...`.
- Selecting a title lists episodes via `/api/series/:slug`.
- Selecting an episode resolves `/api/watch/:episode-slug`, selects a direct MP4 source, and downloads media bytes to the episode work directory.
- The worker rejects embed pages, HTML, and non-MP4 responses; it does not send webpage URLs to FFmpeg. A failing upstream CDN response is reported once rather than retrying the same broken URL.
- The worker then validates/remuxes or encodes the file with FFmpeg and uploads it through Pyrogram.
- Selecting an episode creates a dedicated Telegram channel when no channel mapping exists; all episodes in that series are mapped to the same channel.
- Bulk upload processes episodes sequentially and reuses that channel.
- MongoDB retains channel mappings, upload status, retry state, and duplicate protection.

No separate AniWorld HTTP service, API key, or base URL is required. AniWorld Downloader is a Python library in this integration, not a remote REST API.

## Removed from the active Python worker

The worker retains the existing `hh:<series-slug>:<episode-number>` internal key format so saved callback IDs and MongoDB mappings remain compatible, but those keys now resolve through WatchHentai. The separate mdtahseen7/HENTAI_API adapter is not active.

The existing TypeScript source tree and production worker were not changed. This change covers interactive search and upload; the RSS scheduler is retained but RSS auto-upload is not yet connected to this worker.

## Configuration

Required:
- TELEGRAM_BOT_TOKEN
- MONGODB_URL
- TELEGRAM_ADMIN_IDS (or the supported legacy ADMINS / ADMIN_IDS)
- API_ID or TELEGRAM_USER_API_ID
- API_HASH or TELEGRAM_USER_API_HASH

For automatic dedicated-channel creation and larger MTProto uploads:
- TELEGRAM_USER_SESSION — a valid Pyrogram user session string for an account allowed to create channels.
- BOT_USERNAME — optional; the worker can resolve the bot username itself.

Optional:
- MAIN_CHANNEL — destination for manual uploads without an episode mapping.
- WATCHHENTAI_API_BASE_URL — optional deployed WatchHentai API base URL; defaults to `https://watchhentai-api.vercel.app/api`.\n- VIDEO_QUALITY — preferred source/output height; defaults to 720.
- FFMPEG_THREADS — encoding threads; defaults to 2.
- PRIORITY_STICKER_ID / STICKER_ID — sticker configuration.
- TELEGRAM_CLOUD_UPLOAD_LIMIT_BYTES — threshold for using the user session; defaults to about 48 MiB.

Python 3.11 or newer and FFmpeg are required for media processing. The WatchHentai API and its direct MP4 CDN must be reachable from the worker dyno.

## Verification limits

The GitHub Actions workflow checks Python compilation, imports, and offline unit tests. Those checks do not prove that WatchHentai API or a particular MP4 CDN is reachable from the hosting provider, or that Telegram credentials and channel permissions are valid. A real test episode and private Telegram test channel are still required before claiming live upload success.

## Run in an isolated environment

    python -m venv .venv
    . .venv/bin/activate
    pip install -r requirements-pyrogram.txt
    python -m python_app

Keep the live TypeScript worker deployed until all integration tests pass.


### FFmpeg on Heroku

The Python worker installs a platform-matched FFmpeg and FFprobe runtime through `static-ffmpeg` on first use. No Heroku apt buildpack or manually installed system FFmpeg is required. The dyno needs outbound HTTPS access on first startup so the package can fetch its executable bundle.


### Private-channel peer recovery

Pyrogram session strings use in-memory peer storage, which is empty when a Heroku worker process starts. The uploader therefore persists each dedicated channel's Telegram access hash in the MongoDB channel mapping (`accessHash`) when the channel is created. Before posting, it restores that peer record into the active Pyrogram session's storage. Older mappings without an access hash attempt recovery from the user's dialogs; if the creating account cannot see the channel, the worker stops with an actionable error rather than calling `send_photo` with an unknown peer.
