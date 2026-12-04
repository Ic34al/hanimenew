from __future__ import annotations

import os
from dataclasses import dataclass
from dotenv import load_dotenv

load_dotenv()


def _int(names: tuple[str, ...], default: int = 0) -> int:
    for name in names:
        raw = os.getenv(name, "").strip()
        if raw:
            try:
                return int(raw)
            except ValueError as exc:
                raise RuntimeError(f"{name} must be an integer") from exc
    return default


@dataclass(frozen=True)
class Settings:
    # Keep the established HanimeNew deployment variable names. API_ID/API_HASH
    # are the existing Teleproto/Pyrogram user-session names; the longer aliases
    # remain accepted for a gradual migration.
    bot_token: str = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    mongo_url: str = os.getenv("MONGODB_URL", "").strip()
    admins_raw: str = os.getenv("TELEGRAM_ADMIN_IDS", os.getenv("ADMINS", os.getenv("ADMIN_IDS", "")))
    api_id: int = _int(("TELEGRAM_USER_API_ID", "API_ID"))
    api_hash: str = os.getenv("TELEGRAM_USER_API_HASH", os.getenv("API_HASH", "")).strip()
    user_session: str = os.getenv("TELEGRAM_USER_SESSION", "").strip()
    main_channel: str = os.getenv("MAIN_CHANNEL", "").strip()
    log_channel: str = os.getenv("LOG_CHANNEL_ID", os.getenv("LOG_CHANNEL", "")).strip()
    watchhentai_api: str = os.getenv("WATCHHENTAI_API_BASE", "https://watchhentai-api.vercel.app/api").rstrip("/")
    hentai_api_base: str = os.getenv("HENTAI_API_BASE_URL", "").strip().rstrip("/")
    mal_client_id: str = os.getenv("MAL_CLIENT_ID", os.getenv("MYANIMELIST_CLIENT_ID", os.getenv("MAL_API_CLIENT_ID", ""))).strip()
    max_video_bytes: int = _int(("TELEGRAM_MAX_VIDEO_BYTES",), 1900 * 1024 * 1024)
    cloud_upload_limit: int = _int(("TELEGRAM_CLOUD_UPLOAD_LIMIT_BYTES",), 48 * 1024 * 1024)

    @property
    def admins(self) -> set[int]:
        values: set[int] = set()
        for item in self.admins_raw.replace(",", " ").split():
            try:
                values.add(int(item))
            except ValueError:
                continue
        return values

    def validate_worker(self) -> None:
        missing = [name for name, value in (
            ("TELEGRAM_BOT_TOKEN", self.bot_token),
            ("MONGODB_URL", self.mongo_url),
            ("TELEGRAM_ADMIN_IDS", self.admins_raw.strip()),
        ) if not value]
        if missing:
            raise RuntimeError("Missing required configuration: " + ", ".join(missing))
        if not self.api_id or not self.api_hash:
            raise RuntimeError("Pyrogram requires the existing Telegram API_ID and API_HASH configuration.")
