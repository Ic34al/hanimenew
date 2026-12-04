# Hanime Soul Python + Pyrogram migration

## Branch safety

Work is isolated on migration/python-pyrogram. The existing production TypeScript worker and its deployment entry points remain unchanged. Do not deploy this branch until provider and Telegram integration tests have passed with the real deployment configuration.

## Active provider: HentaiHaven only

The Python worker uses the AniWorld Downloader Python package to search HentaiHaven title pages, enumerate episodes, resolve available stream hosters, download media locally, and then upload through Pyrogram.

- /search <title> searches HentaiHaven.
- Selecting a title lists its episodes from the canonical HentaiHaven series model.
- Single-episode and bulk uploads share the same episode resolver and one-pass downloader.
- HentaiHaven stream hosters are attempted using the configured hoster fallback order; the worker does not switch to WatchHentai or another catalogue.
- The worker validates that a real local video file exists before FFmpeg processing and Telegram upload.
- A dead or blocked HentaiHaven mirror (for example HTTP 523) is an upstream availability failure. The worker must report it once for that episode and continue the bulk queue; application code cannot make a remote mirror available.
- Bulk upload creates/reuses the dedicated channel mapping and processes episodes sequentially.
- MongoDB retains channel mappings, upload status, and duplicate protection. Live upload jobs refresh their processing lease every 60 seconds; abandoned processing locks become reclaimable after 10 minutes.

The active dependency is `aniworld>=5.8.0,<6`. The worker sets `ANIWORLD_PROVIDER` and `ANIWORLD_PROVIDER_FALLBACK_ORDER` explicitly before the package is imported, overriding stale deployment values.

## Removed from the active Python worker

HentaiHaven is the only active provider in this branch. Existing HentaiHaven hh:<series-slug>:<episode-number> keys remain the internal identifier format. The separate HENTAI_API adapter is not active in this worker.

The existing TypeScript source tree and production worker were not changed. The RSS scheduler is retained but RSS auto-upload is not yet connected to this worker.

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
- HENTAIHAVEN_HOSTER — preferred stream hoster; defaults to `VOE`. The worker forcibly applies a deterministic fallback order across supported hosters so stale deployment variables cannot disable fallback.\n- VIDEO_QUALITY — preferred source/output height; defaults to 720.
- FFMPEG_THREADS — encoding threads; defaults to 2.
- PRIORITY_STICKER_ID / STICKER_ID — sticker configuration.
- TELEGRAM_CLOUD_UPLOAD_LIMIT_BYTES — threshold for using the user session; defaults to about 48 MiB.

Python 3.11 or newer and FFmpeg are required for media processing. HentaiHaven title pages and at least one listed stream hoster must be reachable from the worker dyno. A DNS failure or upstream 523 on every offered hoster cannot be repaired by Telegram or FFmpeg.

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
