# Hanime Soul Python + Pyrogram migration

## Branch safety

Work is isolated on migration/python-pyrogram. The existing production TypeScript worker and its deployment entry points remain unchanged. Do not deploy this branch until provider and Telegram integration tests have passed with the real deployment configuration.

## Active provider: AniWorld Downloader → HentaiHaven only

The Python worker uses the aniworld Python package, pinned to 5.7.0, and its HentaiHaven backend as the only active media provider.

- /search <title> searches HentaiHaven through aniworld.search.query_hentaihaven.
- Selecting a title lists its episodes using HentaiHavenSeries.
- Selecting an episode resolves and downloads it using the upstream HentaiHaven episode model.
- The upstream downloader handles its HLS stream, separate audio rendition, retry logic, and optional English WebVTT subtitle muxing.
- The worker then validates/remuxes or encodes the file with FFmpeg and uploads it through Pyrogram.
- Selecting an episode creates a dedicated Telegram channel when no channel mapping exists; all episodes in that series are mapped to the same channel.
- Bulk upload processes episodes sequentially and reuses that channel.
- MongoDB retains channel mappings, upload status, retry state, and duplicate protection.

No separate AniWorld HTTP service, API key, or base URL is required. AniWorld Downloader is a Python library in this integration, not a remote REST API.

## Removed from the active Python worker

The WatchHentai adapter, the separate mdtahseen7/HENTAI_API adapter, the previous standalone HentaiHaven scraper, Hanime-specific extractor, and MyAnimeList enrichment are no longer imported or exposed by the Python worker. The Python migration branch accepts only hh:<series-slug>:<episode-number> episode keys.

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
- VIDEO_QUALITY — output height; defaults to 720.
- FFMPEG_THREADS — encoding threads; defaults to 2.
- PRIORITY_STICKER_ID / STICKER_ID — sticker configuration.
- TELEGRAM_CLOUD_UPLOAD_LIMIT_BYTES — threshold for using the user session; defaults to about 48 MiB.

The AniWorld Downloader package requires Python 3.11 or newer and FFmpeg for video downloads. Ensure FFmpeg is available in the deployment image/build environment.

## Verification limits

The GitHub Actions workflow checks Python compilation, imports, and offline unit tests. Those checks do not prove that HentaiHaven is reachable from the hosting provider, that a particular episode has a working stream, that FFmpeg can download it from that host, or that Telegram credentials and channel permissions are valid. A real test episode and private Telegram test channel are still required before claiming live upload success.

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
