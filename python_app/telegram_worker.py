from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import os
import re
import shutil
import tempfile
from pathlib import Path

from pyrogram import Client, filters
from pyrogram.enums import ParseMode
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton

from .watchhentai_provider import WatchHentaiProvider
from .hentaihaven_provider import HentaiHavenProvider
from .cards import make_episode_card, make_video_thumb
from .config import Settings
from .database import Database
from .media import FFmpeg
from .uploader import TelegramPublisher

LOG = logging.getLogger("hanimenew")
WORKER_BUILD = "watchhentai-api-pyrogram-20261204-v1"
KEY_RE = re.compile(r"^watchhentai:([A-Za-z0-9-]{1,180})$")


class HanimeNewWorker:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.bot = Client(
            "hanimenew_bot",
            api_id=settings.api_id,
            api_hash=settings.api_hash,
            bot_token=settings.bot_token,
            workers=4,
            sleep_threshold=30,
        )
        self.user = None
        self.user_session_error = None
        if settings.user_session:
            try:
                self.user = Client(
                    "hanimenew_user",
                    api_id=settings.api_id,
                    api_hash=settings.api_hash,
                    session_string=settings.user_session,
                    workers=2,
                    sleep_threshold=30,
                )
            except Exception as exc:
                self.user_session_error = type(exc).__name__
                LOG.exception(
                    "Invalid optional Pyrogram user session; continuing with bot-token client only"
                )

        self.db = Database(settings.mongo_url)
        self.provider = WatchHentaiProvider(settings.watchhentai_api_base)
        self.hentaihaven = HentaiHavenProvider(settings.hentaihaven_api_base)
        self.ffmpeg = FFmpeg(threads=int(os.getenv("FFMPEG_THREADS", "2")))
        self.publisher = TelegramPublisher(self.bot, self.user)
        self._active = asyncio.Semaphore(1)
        self._series_tokens: dict[str, str] = {}
        self._episode_tokens: dict[str, str] = {}
        self._register()

    def _admin(self, message) -> bool:
        return bool(message.from_user and message.from_user.id in self.settings.admins)

    def _series_token(self, slug: str) -> str:
        token = hashlib.sha256(slug.encode("utf-8")).hexdigest()[:12]
        self._series_tokens[token] = slug
        return token

    def _series_slug_from_token(self, token: str) -> str:
        slug = self._series_tokens.get(token)
        if not slug:
            raise ValueError("This search result expired. Run /search again.")
        return slug

    def _episode_token(self, episode_slug: str) -> str:
        token = hashlib.sha256(episode_slug.encode("utf-8")).hexdigest()[:12]
        self._episode_tokens[token] = episode_slug
        return token

    def _episode_slug_from_token(self, token: str) -> str:
        slug = self._episode_tokens.get(token)
        if not slug:
            raise ValueError("This episode selection expired. Open the series again.")
        return slug

    async def _reply_error(self, message, label: str, exc: Exception):
        LOG.exception("%s failed", label)
        detail = str(exc).replace(self.settings.mongo_url, "[database]").replace(
            self.settings.bot_token, "[token]"
        )
        await message.reply_text(f"{label} failed safely: {html.escape(detail[:700])}")

    @staticmethod
    def _metadata(title: str, fallback: dict | None = None) -> dict:
        meta = dict(fallback or {})
        meta.setdefault("title", title)
        raw_genres = meta.get("genres") or []
        if isinstance(raw_genres, list):
            meta["genres"] = [
                str(
                    (item.get("name") or item.get("text") or "")
                    if isinstance(item, dict)
                    else item
                ).strip()
                for item in raw_genres
                if str(
                    (item.get("name") or item.get("text") or "")
                    if isinstance(item, dict)
                    else item
                ).strip()
            ]
        else:
            meta["genres"] = []
        return meta

    async def _prepare_channel_sender(
        self, destination: str, prefer_user: bool, access_hash: int | str | None = None
    ):
        """Resolve the channel using the active sender account's own peer cache."""
        sender = self.user if prefer_user else self.bot
        if sender is None:
            raise RuntimeError(
                "The Telegram user session is unavailable. Check TELEGRAM_USER_SESSION "
                "and confirm /status reports User session: connected."
            )

        try:
            wanted = int(destination)
        except (TypeError, ValueError) as exc:
            raise RuntimeError(f"Invalid Telegram channel id in mapping: {destination}") from exc

        # Telegram access hashes are account-specific. Never seed one account's
        # peer cache with a hash persisted by another account that created the
        # channel. Refresh dialogs using THIS active sender, then read the hash
        # Pyrogram stored for that same account.
        found_in_dialogs = False
        try:
            async for dialog in sender.get_dialogs():
                chat = dialog.chat
                if chat and int(chat.id) == wanted:
                    found_in_dialogs = True
                    break
        except Exception as exc:
            LOG.exception(
                "Could not refresh Telegram dialogs for destination %s", wanted
            )
            raise RuntimeError(
                f"Could not refresh this Telegram session's channel list for {wanted}. "
                "Check that TELEGRAM_USER_SESSION is connected and can open the channel."
            ) from exc

        if not found_in_dialogs:
            raise RuntimeError(
                f"Telegram channel {wanted} exists in MongoDB but is not present in the "
                "active sender account's dialogs. The account in TELEGRAM_USER_SESSION must "
                "be a member of this channel. Open the channel with that account, then retry. "
                "The MongoDB accessHash is intentionally ignored because it may belong to "
                "the account that originally created the channel."
            )

        # Preflight with the exact same Pyrogram resolver that send_photo/send_document
        # calls internally. Do not rely on merely seeing a Chat object in dialogs.
        try:
            resolved_peer = await sender.resolve_peer(wanted)
        except Exception as exc:
            try:
                me = await sender.get_me()
                account = f"{me.id} (@{me.username or 'none'})"
            except Exception:
                account = "unknown"
            LOG.exception(
                "resolve_peer preflight failed: chat_id=%s active_account=%s",
                wanted, account,
            )
            raise RuntimeError(
                f"Telegram peer preflight failed for channel {wanted} using account "
                f"{account}: {type(exc).__name__}: {str(exc)[:220]}. "
                "The user session can open the channel UI, but Pyrogram cannot resolve "
                "its MTProto peer. Recreate/remap the destination from this same account."
            ) from exc

        peer_type = type(resolved_peer).__name__
        if peer_type != "InputPeerChannel":
            raise RuntimeError(
                f"Telegram resolved channel {wanted} to unexpected peer type {peer_type}; "
                "expected InputPeerChannel."
            )
        resolved_hash = int(resolved_peer.access_hash)
        try:
            me = await sender.get_me()
            account = f"{me.id} (@{me.username or 'none'})"
        except Exception:
            account = "unknown"
        LOG.info(
            "Telegram peer preflight passed: chat_id=%s access_hash_present=%s "
            "active_account=%s sender=%s",
            wanted, bool(resolved_hash), account,
            "user" if sender is self.user else "bot",
        )
        return sender, wanted, resolved_hash

    async def _download_episode_once(
        self, key: str, initial_resolved: dict,
    ) -> tuple[Path, dict]:
        """Download one WatchHentai episode using its canonical episode model.

        Re-fetching the same mirror URL cannot repair a blocked/dead upstream
        page and only delays the queue. Single and bulk uploads share this path.
        """
        watch_error = None
        try:
            raw_video = await asyncio.wait_for(
                self.provider.download(initial_resolved), timeout=5400
            )
            await self.ffmpeg.validate_episode_file(raw_video)
            return raw_video, initial_resolved
        except Exception as exc:
            watch_error = exc
            LOG.warning(
                "WatchHentai media failed validation/download for %s; trying HentaiHaven fallback: %s",
                key, exc,
            )

        try:
            episode_slug = str(initial_resolved.get("episode_slug") or self.provider.parse_key(key))
            raw_video = await asyncio.wait_for(
                self.hentaihaven.download_episode(
                    str(initial_resolved.get("title") or ""),
                    episode_slug,
                    Path(initial_resolved["output_dir"]),
                ),
                timeout=5400,
            )
            await self.ffmpeg.validate_episode_file(raw_video)
            fallback_resolved = dict(initial_resolved)
            fallback = dict(fallback_resolved.get("fallback") or {})
            fallback["media_source"] = "HentaiHaven fallback"
            fallback_resolved["fallback"] = fallback
            return raw_video, fallback_resolved
        except Exception as fallback_error:
            raise RuntimeError(
                f"Episode media unavailable for {key}. "
                f"WatchHentai: {type(watch_error).__name__}: {str(watch_error)[:350]}; "
                f"HentaiHaven fallback: {type(fallback_error).__name__}: {str(fallback_error)[:350]}"
            ) from fallback_error

    async def _job_heartbeat(self, key: str) -> None:
        """Keep long downloads/encodes/uploads from looking like abandoned jobs."""
        while True:
            await asyncio.sleep(60)
            try:
                await self.db.touch_job(key)
            except Exception:
                LOG.exception("Could not refresh processing lease for %s", key)

    async def upload_episode(
        self,
        key: str,
        requested_by: int,
        force: bool = False,
        auto_create: bool = False,
        series_hint: str | None = None,
        progress=None,
        episode_url: str | None = None,
    ):
        if not KEY_RE.fullmatch(key):
            raise ValueError("Use watchhentai:<series-slug>:<episode-number>.")
        mapping = await self.db.get_mapping(key)
        destination = str(
            (mapping or {}).get("channelId")
            or ("" if auto_create else self.settings.main_channel)
            or ""
        )
        if not destination and auto_create and not self.user:
            raise RuntimeError(
                "Dedicated channel creation requires TELEGRAM_USER_SESSION with an authorized Pyrogram account."
            )
        if not destination and not auto_create and not self.settings.main_channel:
            raise RuntimeError("No destination channel is configured and no channel mapping exists.")

        async with self._active:
            await self.db.claim_job(key, requested_by, force=force)
            workdir = Path(tempfile.mkdtemp(prefix="hanimenew-"))
            heartbeat_task = asyncio.create_task(self._job_heartbeat(key))
            job_finalized = False
            try:
                await self.db.log(
                    key,
                    "source_lookup_started",
                    {"provider": "WatchHentai downloader"},
                )
                async def report(stage: str):
                    if progress is not None:
                        try:
                            await progress(stage)
                        except Exception:
                            LOG.warning("Could not update Telegram upload progress message")

                await report("🔎 Resolving the WatchHentai episode and its direct video sources…")
                # The upstream scraper performs synchronous network requests in a worker
                # thread. Bound the wait so a blocked host cannot leave the callback
                # displaying an endless 'resolving' message.
                resolved = await asyncio.wait_for(
                    self.provider.resolve(key, workdir, episode_url=episode_url), timeout=150
                )
                meta = self._metadata(resolved["title"], resolved["fallback"])

                # Create and map the destination immediately after metadata/source
                # resolution, not after a potentially long video download/encode.
                invite_link = (mapping or {}).get("inviteLink") or ""
                access_hash = (mapping or {}).get("accessHash")
                created_by_user = False
                if not destination:
                    await report("🛠 Creating your dedicated Telegram channel and adding the bot…")
                    created = await asyncio.wait_for(
                        self.publisher.create_dedicated_channel(
                            str(meta.get("title") or resolved["title"]),
                            str(meta.get("synopsis") or "")[:255],
                            os.getenv("BOT_USERNAME", ""),
                        ),
                        timeout=90,
                    )
                    destination = created["channel_id"]
                    invite_link = created["invite_link"]
                    access_hash = created["access_hash"]
                    created_by_user = True
                    await self.db.save_mapping(
                        key, destination, invite_link=invite_link, access_hash=access_hash
                    )
                    await self.db.log(
                        key, "dedicated_channel_created", {"channelId": destination}
                    )
                    if series_hint:
                        try:
                            series_data = await asyncio.wait_for(
                                self.provider.series(series_hint), timeout=90
                            )
                            for item in series_data.get("episodes") or []:
                                await self.db.save_mapping(
                                    self.provider.episode_key(item["slug"]),
                                    destination,
                                    invite_link=invite_link,
                                    access_hash=access_hash,
                                )
                        except Exception:
                            LOG.exception("Could not pre-map every episode to the new channel")
                elif not invite_link and self.user:
                    try:
                        invite_link = await self.user.export_chat_invite_link(destination)
                        await self.db.save_mapping(
                            key, destination, invite_link=invite_link, access_hash=access_hash
                        )
                    except Exception:
                        LOG.warning("Could not refresh invite link for mapped destination %s", destination)

                await report("📥 Channel is ready. Downloading the episode video and audio…")
                raw_video, resolved = await self._download_episode_once(key, resolved)
                # A refreshed episode object may carry fresher metadata too.
                meta = self._metadata(resolved["title"], resolved["fallback"])
                await report("🎞 Download finished. Preparing the Telegram video with FFmpeg…")
                final_video = await asyncio.wait_for(
                    self.ffmpeg.remux_or_encode(
                        raw_video,
                        workdir,
                        quality=os.getenv("VIDEO_QUALITY", "720"),
                    ),
                    timeout=7200,
                )
                await self.ffmpeg.validate_episode_file(final_video)

                await report("🖼 Preparing episode card and Telegram thumbnail…")
                poster = meta.get("poster") or meta.get("thumbnail") or ""
                episode_label = str(
                    resolved.get("fallback", {}).get("episode_label")
                    or "Episode"
                )
                card = await make_episode_card(
                    str(meta.get("title") or resolved["title"]),
                    episode_label,
                    poster,
                    workdir / "episode-card.jpg",
                    synopsis=str(meta.get("synopsis") or ""),
                    genres=meta.get("genres") if isinstance(meta.get("genres"), list) else [],
                    rating=str(meta.get("rating")) if meta.get("rating") else None,
                )
                thumb = await make_video_thumb(
                    final_video,
                    workdir / "telegram-thumbnail.jpg",
                    self.ffmpeg.binary or "ffmpeg",
                )
                quality = os.getenv("VIDEO_QUALITY", "720")
                caption = (
                    f"<b>{html.escape(str(meta.get('title') or resolved['title']))}</b>\n"
                    f"<blockquote><b>Episode:</b> {html.escape(episode_label)}\n"
                    f"<b>Quality:</b> {html.escape(quality)}p</blockquote>"
                    f"\n<b>Genres:</b> {html.escape(', '.join(meta.get('genres') or [])[:300])}"
                )
                sticker = (
                    os.getenv("PRIORITY_STICKER_ID")
                    or os.getenv("STICKER_ID")
                    or "Moldy_Raptor_Hub_by_fStikBot"
                )

                # Existing MongoDB mappings may point to channels created by the
                # user session during an earlier failed attempt. Always prefer that
                # same account for mapped/private channels, and warm its peer cache
                # from dialogs so retries survive Heroku dyno restarts.
                prefer_user = bool(
                    created_by_user
                    or mapping
                    or (
                        self.user
                        and final_video.stat().st_size > self.settings.cloud_upload_limit
                    )
                )
                channel_sender, destination, access_hash = await self._prepare_channel_sender(
                    destination, prefer_user, access_hash
                )
                # Persist a recovered peer hash too, so the next retry or dyno
                # restart never depends on a transient MemoryStorage cache.
                await self.db.save_mapping(
                    key, destination, invite_link=invite_link, access_hash=access_hash
                )

                async def post_priority_sticker(target: str, sender) -> None:
                    try:
                        if sticker.startswith("Moldy_Raptor_Hub_by_fStikBot"):
                            sticker_set = await sender.get_sticker_set(
                                "Moldy_Raptor_Hub_by_fStikBot"
                            )
                            if not sticker_set.stickers:
                                raise RuntimeError("Configured sticker pack is empty.")
                            await sender.send_sticker(
                                target, sticker_set.stickers[0].file_id
                            )
                        else:
                            await sender.send_sticker(target, sticker)
                    except Exception:
                        LOG.exception("Priority sticker send failed; upload will continue")

                async def post_episode(target: str, sender) -> None:
                    try:
                        await self.publisher.send_card(target, card, caption, sender=sender)
                    except Exception as exc:
                        LOG.exception("Telegram episode-card send failed: target=%s sender=%s", target, "user" if sender is self.user else "bot")
                        raise RuntimeError(
                            f"Telegram episode-card send failed to {target} using "
                            f"{'user' if sender is self.user else 'bot'} sender: "
                            f"{type(exc).__name__}: {str(exc)[:260]}"
                        ) from exc
                    await post_priority_sticker(target, sender)
                    if invite_link:
                        await sender.send_message(
                            target,
                            f"<b>Join {html.escape(str(meta.get('title') or resolved['title']))} channel</b>",
                            parse_mode=ParseMode.HTML,
                            reply_markup=InlineKeyboardMarkup(
                                [[InlineKeyboardButton("Join Channel", url=invite_link)]]
                            ),
                            disable_web_page_preview=True,
                        )
                    try:
                        await self.publisher.send_video(
                            target, final_video, caption, thumb=thumb, as_document=True,
                            sender=sender,
                        )
                    except Exception as exc:
                        LOG.exception("Telegram episode-file send failed: target=%s sender=%s bytes=%s", target, "user" if sender is self.user else "bot", final_video.stat().st_size)
                        raise RuntimeError(
                            f"Telegram episode-file send failed to {target} using "
                            f"{'user' if sender is self.user else 'bot'} sender "
                            f"({final_video.stat().st_size} bytes): "
                            f"{type(exc).__name__}: {str(exc)[:260]}"
                        ) from exc
                    await post_priority_sticker(target, sender)

                await report("🚀 Uploading episode card and video to the new Telegram channel…")
                # Never silently switch a mapped upload to MAIN_CHANNEL or to a
                # different Telegram account. The peer diagnostic validates the
                # mapped destination using the user session; falling back to the bot
                # client can produce a second, misleading PEER_ID_INVALID for an
                # unrelated chat. Keep the upload target and sender identical and
                # report the original failure so it can be diagnosed accurately.
                try:
                    await post_episode(destination, channel_sender)
                except Exception as exc:
                    await self.db.log(
                        key,
                        "mapped_channel_upload_failed",
                        {
                            "channelId": destination,
                            "sender": "user" if channel_sender is self.user else "bot",
                            "error": f"{type(exc).__name__}: {str(exc)[:500]}",
                        },
                    )
                    raise RuntimeError(
                        f"Upload to mapped channel {destination} failed using "
                        f"{'user' if channel_sender is self.user else 'bot'} sender. "
                        f"No fallback channel was attempted. Original error: {exc}"
                    ) from exc

                await self.db.finish_job(
                    key, "completed", channelId=destination, fileName=final_video.name
                )
                job_finalized = True
                await report("✅ Episode uploaded successfully.")
                await self.db.log(
                    key,
                    "upload_completed",
                    {"channelId": destination, "bytes": final_video.stat().st_size},
                )
                return destination
            except Exception as exc:
                try:
                    await self.db.finish_job(key, "failed", error=str(exc)[:1000])
                    job_finalized = True
                    await self.db.log(key, "upload_failed", {"error": str(exc)[:500]})
                except Exception:
                    LOG.exception("Could not persist failed upload state for %s", key)
                raise
            finally:
                heartbeat_task.cancel()
                await asyncio.gather(heartbeat_task, return_exceptions=True)
                # Cancelled tasks (for example a worker restart during a
                # download) bypass the ordinary Exception handler. Always close
                # the lease so the next single/bulk attempt is not blocked.
                if not job_finalized:
                    try:
                        await self.db.finish_job(
                            key, "failed",
                            error="Upload task exited before completion (cancelled or interrupted).",
                        )
                    except Exception:
                        LOG.exception("Could not release upload lease for %s", key)
                shutil.rmtree(workdir, ignore_errors=True)

    def _register(self):
        @self.bot.on_message(filters.command(["start", "help"]))
        async def start(_, message):
            await message.reply_text(
                "Hanime Soul Python/Pyrogram worker.\n"
                "/search <title> — search WatchHentai\n"
                "/upload watchhentai:<series-slug>:<episode-number> — upload one episode\n"
                "/resend watchhentai:<series-slug>:<episode-number> — intentionally repost\n"
                "/map watchhentai:<series-slug>:<episode-number> <channel-id> — map destination\n"
                "/status — worker status\n"
                "/peercheck watchhentai:<series-slug>:<episode-number> — diagnose Telegram channel access"
            )

        @self.bot.on_message(filters.command("status"))
        async def status(_, message):
            if not self._admin(message):
                return await message.reply_text("Not authorized.")
            if self.user and self.user.is_connected:
                user_state = "User session: connected."
            elif self.user_session_error:
                user_state = (
                    f"User session: invalid Pyrogram session ({self.user_session_error}); "
                    "channel creation and large uploads are unavailable."
                )
            else:
                user_state = (
                    "User session: not configured; dedicated channel creation and "
                    "large MTProto uploads are unavailable."
                )
            account_state = "User account: unavailable."
            if self.user and self.user.is_connected:
                try:
                    me = await self.user.get_me()
                    account_state = (
                        f"User account: id={me.id}, username=@{me.username or 'none'}."
                    )
                except Exception as account_error:
                    account_state = f"User account lookup failed: {type(account_error).__name__}."
            await message.reply_text(
                f"Worker build: {WORKER_BUILD}\n"
                "Default provider: WatchHentai only (watch API → download API → same-site media extraction).\n"
                "Upload queue: ready.\n"
                "Destination mode: strict saved channel mapping; card, sticker and video use the same verified destination.\n"
                "Automatic fallback to another channel: disabled.\n"
                "Run /peercheck watchhentai:<series-slug>:<episode-number> to test mapped-channel visibility, peer resolution and send permission.\n"
                + user_state + "\n" + account_state
            )

        @self.bot.on_message(filters.command("peercheck"))
        async def peercheck(_, message):
            if not self._admin(message):
                return await message.reply_text("Not authorized.")
            if not self.user or not self.user.is_connected:
                return await message.reply_text(
                    f"Worker build: {WORKER_BUILD}\n"
                    "PEER CHECK FAILED: TELEGRAM_USER_SESSION is not connected."
                )
            args = message.command[1:]
            if len(args) != 1:
                return await message.reply_text(
                    "Usage: /peercheck watchhentai:<episode-slug>"
                )
            key = args[0].strip()
            if not KEY_RE.fullmatch(key):
                return await message.reply_text("Invalid episode key. Example: /peercheck watchhentai:overflow-episode-1-id-01")
            try:
                mapping = await self.db.get_mapping(key)
                if not mapping or not mapping.get("channelId"):
                    return await message.reply_text(
                        f"Worker build: {WORKER_BUILD}\nNo saved channel mapping for {key}."
                    )
                raw_chat_id = str(mapping["channelId"])
                chat_id = int(raw_chat_id)
                me = await self.user.get_me()
                found = False
                resolved_peer = None
                async for dialog in self.user.get_dialogs():
                    chat = dialog.chat
                    if chat and int(chat.id) == chat_id:
                        found = True
                        break
                try:
                    resolved_peer = await self.user.resolve_peer(chat_id)
                    resolve_state = f"SUCCESS ({type(resolved_peer).__name__})"
                except Exception as peer_error:
                    resolve_state = f"FAILED ({type(peer_error).__name__}: {str(peer_error)[:220]})"
                try:
                    stored_peer = await self.user.storage.get_peer_by_id(chat_id)
                    stored_state = f"present ({type(stored_peer).__name__})"
                except Exception as storage_error:
                    stored_state = f"missing ({type(storage_error).__name__})"
                write_test_state = "NOT RUN"
                if resolve_state.startswith("SUCCESS"):
                    try:
                        probe = await self.user.send_message(
                            chat_id,
                            "Hanime Soul temporary channel permission test."
                        )
                        await probe.delete()
                        write_test_state = "SUCCESS (sent and deleted a test message)"
                    except Exception as write_error:
                        write_test_state = (
                            f"FAILED ({type(write_error).__name__}: "
                            f"{str(write_error)[:260]})"
                        )
                        LOG.exception(
                            "Telegram peer write test failed for channel %s", chat_id
                        )
                text_report = (
                    f"Worker build: {WORKER_BUILD}\\n"
                    f"Active user account: {me.id} (@{me.username or 'none'})\\n"
                    f"Mapped channel ID: {chat_id}\\n"
                    f"Visible in this account's dialogs: {'YES' if found else 'NO'}\\n"
                    f"Pyrogram peer storage: {stored_state}\\n"
                    f"resolve_peer(): {resolve_state}\\n"
                    f"Actual send/delete test: {write_test_state}\\n"
                    "Access hash value is deliberately not displayed."
                )
                await message.reply_text(text_report)
            except Exception as exc:
                LOG.exception("Peer diagnostic failed for %s", key)
                await message.reply_text(
                    f"Worker build: {WORKER_BUILD}\n"
                    f"PEER CHECK ERROR: {type(exc).__name__}: {str(exc)[:350]}"
                )

        @self.bot.on_message(filters.command("search"))
        async def search(_, message):
            query_text = " ".join(message.command[1:]).strip()
            if not query_text:
                return await message.reply_text(
                    "Usage: /search <title>\nExample: /search Overflow"
                )
            if not self._admin(message):
                return await message.reply_text("Not authorized.")
            status_message = await message.reply_text(
                f"🔎 Searching WatchHentai for <b>{html.escape(query_text)}</b>…",
                parse_mode=ParseMode.HTML,
            )
            try:
                results = await asyncio.wait_for(
                    self.provider.search(query_text, limit=8), timeout=45
                )
                buttons = []
                for item in results:
                    token = self._series_token(item["slug"])
                    callback = f"series|wh|{token}"
                    buttons.append(
                        [InlineKeyboardButton(
                            ("▶ " + str(item["title"]))[:60],
                            callback_data=callback,
                        )]
                    )
                if not buttons:
                    return await status_message.edit_text(
                        f"No WatchHentai matches found for <b>{html.escape(query_text)}</b>.",
                        parse_mode=ParseMode.HTML,
                    )
                await status_message.edit_text(
                    f"📚 <b>WatchHentai results:</b> {html.escape(query_text)}\n"
                    "Choose a title to view its episodes. The selected episode will be "
                    "downloaded from WatchHentai and uploaded to Telegram.",
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup(buttons),
                    disable_web_page_preview=True,
                )
            except Exception as exc:
                LOG.exception("WatchHentai /search failed")
                await status_message.edit_text(
                    f"WatchHentai search failed: {html.escape(str(exc)[:500])}"
                )

        @self.bot.on_callback_query(filters.regex(r"^(series|upload|bulk)\|"))
        async def search_selection(_, query):
            if not query.from_user or query.from_user.id not in self.settings.admins:
                return await query.answer("Not authorized.", show_alert=True)
            try:
                parts = (query.data or "").split("|", 3)
                action, provider, token = parts[:3]
                if provider != "wh":
                    return await query.answer("Only WatchHentai is enabled.", show_alert=True)
                try:
                    slug = self._series_slug_from_token(token)
                except ValueError as exc:
                    return await query.answer(str(exc), show_alert=True)

                if action == "series":
                    series = await self.provider.series(slug)
                    rows = series.get("episodes") or []
                    if not rows:
                        return await query.answer("No episodes found.", show_alert=True)
                    keyboard = []
                    bulk_callback = f"bulk|wh|{token}"
                    keyboard.append(
                        [InlineKeyboardButton(
                            f"⬇️ Upload ALL {len(rows)} episodes",
                            callback_data=bulk_callback,
                        )]
                    )
                    for item in rows[:90]:
                        episode_token = self._episode_token(item["slug"])
                        callback = f"upload|wh|{token}|{episode_token}"
                        keyboard.append(
                            [InlineKeyboardButton(
                                f"EP {item['number']} · {item['title']}"[:60],
                                callback_data=callback,
                            )]
                        )
                    await query.message.edit_text(
                        f"<b>{html.escape(series['title'])}</b>\n"
                        f"<b>{len(rows)} episodes found.</b> Choose an episode or upload the full series:",
                        parse_mode=ParseMode.HTML,
                        reply_markup=InlineKeyboardMarkup(keyboard),
                    )
                    return await query.answer("Episode list ready")

                if action == "bulk":
                    series = await self.provider.series(slug)
                    episodes = series.get("episodes") or []
                    if not episodes:
                        return await query.answer("This title has no episodes.", show_alert=True)
                    await query.answer("Starting sequential WatchHentai upload queue…")
                    progress = await query.message.reply_text(
                        f"📥 Starting all {len(episodes)} episodes of "
                        f"<b>{html.escape(series['title'])}</b>. Uploading sequentially "
                        "to one dedicated channel.",
                        parse_mode=ParseMode.HTML,
                    )
                    completed = []
                    failed = []
                    for index, item in enumerate(episodes, 1):
                        key = self.provider.episode_key(item["slug"])
                        episode_error = None

                        async def bulk_stage(stage: str):
                            await progress.edit_text(
                                f"📥 <b>{html.escape(series['title'])}</b>\n"
                                f"Episode {index}/{len(episodes)}: "
                                f"{html.escape(item['title'])}\n"
                                f"{html.escape(stage[:220])}\n"
                                f"Completed: {len(completed)} · Failed: {len(failed)}",
                                parse_mode=ParseMode.HTML,
                            )

                        # One attempt per episode. Both entry points now use the
                        # same canonical series resolver and the same one-pass downloader.
                        try:
                            await self.upload_episode(
                                key,
                                query.from_user.id,
                                auto_create=True,
                                series_hint=slug,
                                progress=bulk_stage,
                            )
                            completed.append(key)
                            episode_error = None
                        except Exception as exc:
                            episode_error = exc
                            LOG.exception("Bulk upload failed once for %s", key)

                        if episode_error is not None:
                            failed.append(f"{key}: {str(episode_error)[:260]}")
                            await progress.edit_text(
                                f"❌ <b>{html.escape(series['title'])}</b>\n"
                                f"Episode {index}/{len(episodes)} failed:\n"
                                f"{html.escape(str(episode_error)[:500])}\n"
                                f"Continuing with the next episode…\n"
                                f"Completed: {len(completed)} · Failed: {len(failed)}",
                                parse_mode=ParseMode.HTML,
                            )
                        # Keep a short gap between WatchHentai episodes.
                        if index < len(episodes):
                            await asyncio.sleep(3)
                    summary = (
                        f"✅ <b>Bulk upload finished</b>\n"
                        f"Title: {html.escape(series['title'])}\n"
                        f"Uploaded: {len(completed)}/{len(episodes)}\n"
                        f"Failed: {len(failed)}"
                    )
                    if failed:
                        summary += "\n\n<b>Failures:</b>\n" + html.escape("\n".join(failed[:10]))
                    return await progress.edit_text(summary, parse_mode=ParseMode.HTML)

                if action == "upload":
                    if len(parts) != 4 or not re.fullmatch(r"[a-f0-9]{12}", parts[3]):
                        return await query.answer("Invalid episode selection.", show_alert=True)
                    episode_slug = self._episode_slug_from_token(parts[3])
                    key = self.provider.episode_key(episode_slug)
                    await query.answer("Starting episode download and upload…")
                    status_message = await query.message.reply_text(
                        "Resolving WatchHentai episode source, "
                        "downloading, and preparing the Telegram upload…"
                    )
                    async def update_progress(text: str):
                        await status_message.edit_text(text)

                    destination = await self.upload_episode(
                        key,
                        query.from_user.id,
                        auto_create=True,
                        series_hint=slug,
                        progress=update_progress,
                    )
                    await status_message.edit_text(
                        f"✅ Upload completed. Destination: <code>{html.escape(str(destination))}</code>",
                        parse_mode=ParseMode.HTML,
                    )
            except Exception as exc:
                LOG.exception("WatchHentai selection failed")
                if "status_message" in locals():
                    detail = html.escape(str(exc)[:650])
                    try:
                        await status_message.edit_text(
                            f"❌ <b>Upload stopped:</b> {detail}",
                            parse_mode=ParseMode.HTML,
                        )
                    except Exception:
                        await query.message.reply_text(f"Upload stopped: {detail}")
                else:
                    try:
                        await query.answer("Selection failed; see bot reply.", show_alert=True)
                    except Exception:
                        pass
                    await query.message.reply_text(
                        f"Selection failed: {html.escape(str(exc)[:500])}"
                    )

        @self.bot.on_message(filters.command(["upload", "test"]))
        async def upload(_, message):
            if not self._admin(message):
                return await message.reply_text("Not authorized.")
            key = " ".join(message.command[1:]).strip()
            if not KEY_RE.fullmatch(key):
                return await message.reply_text(
                    "Usage: /upload watchhentai:<episode-slug>\n"
                    "Example: /upload watchhentai:overflow-episode-1-id-01"
                )
            status_message = await message.reply_text(
                "Resolving WatchHentai video, downloading and preparing upload…"
            )
            try:
                destination = await self.upload_episode(key, message.from_user.id)
                await status_message.edit_text(
                    f"Upload completed. Destination: <code>{html.escape(str(destination))}</code>",
                    parse_mode=ParseMode.HTML,
                )
            except Exception as exc:
                await self._reply_error(status_message, "Episode upload", exc)

        @self.bot.on_message(filters.command("resend"))
        async def resend(_, message):
            if not self._admin(message):
                return await message.reply_text("Not authorized.")
            key = " ".join(message.command[1:]).strip()
            if not KEY_RE.fullmatch(key):
                return await message.reply_text(
                    "Usage: /resend watchhentai:<episode-slug>"
                )
            try:
                destination = await self.upload_episode(
                    key, message.from_user.id, force=True
                )
                await message.reply_text(f"Intentional resend completed to {destination}.")
            except Exception as exc:
                await self._reply_error(message, "Resend", exc)

        @self.bot.on_message(filters.command("map"))
        async def map_channel(_, message):
            if not self._admin(message):
                return await message.reply_text("Not authorized.")
            args = message.command[1:]
            if len(args) != 2 or not KEY_RE.fullmatch(args[0]):
                return await message.reply_text(
                    "Usage: /map watchhentai:<episode-slug> <channel-id>"
                )
            try:
                await self.db.save_mapping(args[0], args[1])
                await message.reply_text("Episode destination mapping saved.")
            except Exception as exc:
                await self._reply_error(message, "Channel mapping", exc)

    async def run(self):
        await self.db.connect()
        if self.user:
            try:
                await self.user.start()
                LOG.info("Pyrogram user session connected for channel creation and large uploads")
            except Exception as exc:
                self.user_session_error = type(exc).__name__
                LOG.exception("Could not start optional Pyrogram user session; continuing with bot client only")
                self.user = None
                self.publisher.user = None
        await self.bot.start()
        LOG.info("Hanime Soul worker started; default media source is WatchHentai downloader.")
        await asyncio.Event().wait()

    async def stop(self):
        try:
            if self.bot.is_connected:
                await self.bot.stop()
        finally:
            try:
                if self.user and self.user.is_connected:
                    await self.user.stop()
            finally:
                await self.db.close()


async def main():
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
    settings = Settings()
    settings.validate_worker()
    worker = HanimeNewWorker(settings)
    try:
        await worker.run()
    finally:
        await worker.stop()


if __name__ == "__main__":
    asyncio.run(main())
