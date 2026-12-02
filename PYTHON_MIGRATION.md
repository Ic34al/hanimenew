# HanimeNew Python + Pyrogram migration

## Safety model
This migration lives on `migration/python-pyrogram`. The production TypeScript/Teleproto branch and its Heroku Procfile are deliberately unchanged. Do not switch the Heroku worker to Python until parity tests pass.

## Current Python stage
- Pyrogram-compatible client via the same `pyrogram` import namespace used by AutoNew's Pyrofork runtime.
- Reads existing HanimeNew Bot API and MongoDB environment names.
- Connects to the existing MongoDB database and reuses the existing collection names.
- Ports the WatchHentai search/series/watch metadata flow, HAnime search and signed stream-manifest flow, and MAL title-match metadata lookup.
- Includes admin-only `/whsearch`, `/whseries`, and `/status` commands.
- `/whchannel` is intentionally a safe disabled placeholder until user-session authorization and channel-ID mapping parity are tested.
- Does not download, encode, upload, modify mappings, or alter existing jobs in this stage.

## Existing configuration
Required: `TELEGRAM_BOT_TOKEN`, `MONGODB_URL`, `TELEGRAM_ADMIN_IDS`.
Optional: `WATCHHENTAI_API_BASE`, `MAL_CLIENT_ID`.
User MTProto session settings from the TypeScript implementation are not reused as Pyrogram session strings. Configure a separate Pyrogram user session only after an explicit migration test; session formats are not interchangeable.

## Run in an isolated environment
```bash
python -m venv .venv
. .venv/bin/activate
pip install -r requirements-pyrogram.txt
python -m python_app.telegram_worker
```

## Not yet migrated
The original TypeScript worker's full source resolver, HentaiHaven parser, Rule34 API, RSS API server, FFmpeg/remux/transcode logic, card renderer, Telegram large-file MTProto uploader, retry/job state machine, file-share bot sequence, scheduled upload orchestration and complete command set still need dedicated ports and parity tests. This branch is not production-ready and must not replace the current worker yet.
