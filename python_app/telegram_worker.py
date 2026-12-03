from __future__ import annotations

import asyncio
import html
import logging
import os
import re
import tempfile
from pathlib import Path
from urllib.parse import urlparse

from pyrogram import Client, filters
from pyrogram.enums import ParseMode
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from pyrogram.errors import FloodWait
from .config import Settings
from .database import Database
from .providers import WatchHentaiProvider, HanimeProvider, MyAnimeListProvider, ProviderError
from .media import download_video, download_hanime_video, FFmpeg
from .cards import make_episode_card, make_video_thumb
from .uploader import TelegramPublisher
from .hentai_haven import HentaiHavenProvider

LOG = logging.getLogger("hanimenew")
KEY_RE = re.compile(r"^(watchhentai|hanime):([A-Za-z0-9._-]+)$|^(hh):([A-Za-z0-9_+/=-]+|[A-Za-z0-9_-]+/[A-Za-z0-9_-]+)$")



def split_series_episode_title(title: str) -> tuple[str, int] | None:
    """Extract a clear trailing episode number without guessing from a random slug."""
    value = str(title or "").strip()
    match = re.search(r"(?:episode|ep)?[\s._-]*#?\s*(\d{1,3})\s*$", value, re.I)
    if not match:
        return None
    series = value[:match.start()].strip(" -_:.#")
    if len(series) < 2:
        return None
    return series, int(match.group(1))


def normalized_title_score(left: str, right: str) -> float:
    import difflib
    normalize = lambda value: re.sub(r"[^a-z0-9]+", " ", str(value or "").casefold()).strip()
    a, b = normalize(left), normalize(right)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if a in b or b in a:
        return 0.94
    return difflib.SequenceMatcher(None, a, b).ratio()

class HanimeNewWorker:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.bot = Client(
            "hanimenew_bot", api_id=settings.api_id, api_hash=settings.api_hash,
            bot_token=settings.bot_token, workers=4, sleep_threshold=30,
        )
        self.user = None
        self.user_session_error = None
        if settings.user_session:
            try:
                self.user = Client(
                    "hanimenew_user", api_id=settings.api_id, api_hash=settings.api_hash,
                    session_string=settings.user_session, workers=2, sleep_threshold=30,
                )
            except Exception as exc:
                # A Teleproto/Telethon string is not a Pyrogram session string.
                # Never let an invalid optional user session take down the bot:
                # bot-token search and normal Bot API uploads can still run.
                self.user_session_error = type(exc).__name__
                LOG.exception(
                    "TELEGRAM_USER_SESSION is not a valid Pyrogram session string; "
                    "continuing without user-session channel creation/large-upload support"
                )
        self.db = Database(settings.mongo_url)
        self.wh = WatchHentaiProvider(settings.watchhentai_api)
        self.hanime = HanimeProvider()
        self.hh = HentaiHavenProvider()
        self.mal = MyAnimeListProvider(settings.mal_client_id)
        self.ffmpeg = FFmpeg(threads=int(os.getenv("FFMPEG_THREADS", "2")))
        self.publisher = TelegramPublisher(self.bot, self.user)
        self._active = asyncio.Semaphore(1)
        self._register()

    def _admin(self, message) -> bool:
        return bool(message.from_user and message.from_user.id in self.settings.admins)

    async def _reply_error(self, message, label: str, exc: Exception):
        LOG.exception("%s failed", label)
        detail = str(exc).replace(self.settings.mongo_url, "[database]").replace(self.settings.bot_token, "[token]")
        await message.reply_text(f"{label} failed safely: {html.escape(detail[:700])}")

    async def _metadata(self, title: str, fallback: dict | None = None) -> dict:
        meta = dict(fallback or {})
        try:
            found = await self.mal.find(title)
            if found:
                # MAL is enrichment only. Never replace an H-anime title with a
                # weakly matched unrelated catalogue entry.
                meta.update({k: v for k, v in found.items() if v not in (None, "", [])})
        except Exception:
            LOG.exception("MAL metadata lookup failed; retaining provider metadata")
        meta.setdefault("title", title)
        raw_genres = meta.get("genres") or []
        if isinstance(raw_genres, list):
            meta["genres"] = [
                str((item.get("name") or item.get("text") or "") if isinstance(item, dict) else item).strip()
                for item in raw_genres
                if str((item.get("name") or item.get("text") or "") if isinstance(item, dict) else item).strip()
            ]
        else:
            meta["genres"] = []
        return meta

    async def _resolve(self, key: str) -> dict:
        match = KEY_RE.fullmatch(key)
        if not match:
            raise ValueError("Use watchhentai:<episode-slug>, hanime:<video-slug> or hh:<series-slug>/<episode-slug>.")
        provider = match.group(1) or match.group(3)
        slug = match.group(2) or match.group(4)
        if provider == "watchhentai":
            data = await self.wh.watch(slug)
            sources = data.get("sources") or []
            normalized = [{
                "url": x.get("url") or x.get("src"),
                "label": x.get("label") or "WatchHentai",
                "headers": x.get("headers") or {"Referer": "https://watchhentai.net/"},
                "type": x.get("type") or "",
                "is_hls": bool(x.get("is_hls")),
            } for x in sources]
            fallback = {"title": data.get("seriesTitle") or data.get("title") or slug,
                        "synopsis": data.get("synopsis") or "", "poster": data.get("seriesPoster") or data.get("thumbnail") or "",
                        "genres": data.get("genres") or []}
        elif provider == "hanime":
            results = await self.hanime.search(slug, per_page=50)
            item = next((x for x in results["results"] if x.get("slug") == slug), None)
            if not item:
                raise ProviderError("Hanime slug was not found in the provider search index.")
            title = str(item.get("title") or slug).strip()
            fallback = {"title": title, "synopsis": item.get("description") or "",
                        "poster": item.get("poster") or item.get("cover") or "", "genres": item.get("tags") or []}
            try:
                streams = await self.hanime.streams(slug)
                normalized = [{
                    "url": x["url"],
                    "label": x.get("label") or "Hanime",
                    "headers": x.get("headers") or {"Referer": "https://hanime.tv/"},
                    "is_hls": bool(x.get("is_hls")),
                } for x in streams]
            except ProviderError as hanime_error:
                # Hanime's Cloudflare challenge blocks Heroku. Use the independent
                # WatchHentai catalogue only when title + episode number match safely.
                if "403" not in str(hanime_error) and "Cloudflare" not in str(hanime_error):
                    raise
                import difflib
                episode_match = re.search(r"(?:episode|ep)?\s*(\d{1,3})\s*$", title, re.I)
                if not episode_match:
                    raise ProviderError(
                        "Hanime is Cloudflare-blocked and this title has no clear episode number; "
                        "use /search on the WatchHentai result instead."
                    ) from hanime_error
                episode_number = int(episode_match.group(1))
                series_title = title[:episode_match.start()].strip(" -_:.")
                candidates = await self.wh.search(series_title)
                def title_score(candidate: str) -> float:
                    left = re.sub(r"[^a-z0-9]+", " ", candidate.casefold()).strip()
                    right = re.sub(r"[^a-z0-9]+", " ", series_title.casefold()).strip()
                    if left == right: return 1.0
                    if left and right and (left in right or right in left): return 0.93
                    return difflib.SequenceMatcher(None, left, right).ratio()
                candidates = sorted(candidates, key=lambda x: title_score(str(x.get("title") or "")), reverse=True)

                # Search indexes can miss a series even when its episode URL works.
                # Try the provider's episode slug convention as a candidate, but
                # only continue if /watch returns a verified HTTP(S) media source.
                episode_candidates = []
                if candidates and title_score(str(candidates[0].get("title") or "")) >= 0.88:
                    wh_series = await self.wh.series(candidates[0]["slug"])
                    wh_episode = next((ep for ep in wh_series.get("episodes", [])
                                       if int(ep.get("number") or 0) == episode_number), None)
                    if wh_episode:
                        episode_candidates.append((wh_episode["slug"], wh_series))
                if not episode_candidates:
                    series_slug = re.sub(r"[^a-z0-9]+", "-", series_title.casefold()).strip("-")
                    episode_candidates.append((f"{series_slug}-episode-{episode_number}-id-01", None))

                normalized, wh_data, wh_series, wh_episode_slug = [], {}, {}, ""
                last_watch_error = None
                for candidate_slug, matched_series in episode_candidates:
                    try:
                        candidate_data = await self.wh.watch(candidate_slug)
                        candidate_sources = candidate_data.get("sources") or []
                        candidate_normalized = [
                            {"url": x.get("url") or x.get("src"), "label": x.get("label") or "WatchHentai",
                             "headers": {"Referer": "https://watchhentai.net/"}}
                            for x in candidate_sources
                            if isinstance(x.get("url") or x.get("src"), str)
                            and urlparse(x.get("url") or x.get("src")).scheme in ("https", "http")
                        ]
                        if not candidate_normalized:
                            raise ProviderError("WatchHentai returned no usable media source for this episode.")
                        normalized, wh_data = candidate_normalized, candidate_data
                        wh_series = matched_series or {}
                        wh_episode_slug = candidate_slug
                        break
                    except Exception as watch_error:
                        last_watch_error = watch_error

                if not normalized:
                    raise ProviderError(
                        f"Hanime is Cloudflare-blocked. WatchHentai could not resolve the verified episode "
                        f"route for '{series_title}' episode {episode_number}. "
                        f"Last WatchHentai error: {str(last_watch_error or 'no matching episode')[:220]}"
                    ) from hanime_error

                fallback = {
                    "title": wh_series.get("title") or wh_data.get("seriesTitle") or wh_data.get("title") or title,
                    "synopsis": wh_series.get("synopsis") or wh_data.get("synopsis") or "",
                    "poster": wh_series.get("poster") or wh_data.get("seriesPoster") or wh_data.get("thumbnail") or "",
                    "genres": wh_series.get("genres") or wh_data.get("genres") or [],
                }
                fallback["episode_label"] = f"Episode {episode_number}"
                fallback["watchhentai_episode_slug"] = wh_episode_slug
                LOG.warning("Hanime Cloudflare block; verified WatchHentai fallback episode=%s", wh_episode_slug)
        else:
            import base64
            if "/" in slug:
                episode_path = slug
            else:
                try:
                    episode_path = base64.b64decode(slug + "=" * (-len(slug) % 4)).decode("utf-8")
                except Exception as exc:
                    raise ProviderError("Invalid HentaiHaven episode ID; use hh:series-slug/episode-slug or the encoded provider ID.") from exc
            parts = episode_path.split("/")
            if len(parts) != 2 or any(not re.fullmatch(r"[A-Za-z0-9_-]+", part) for part in parts):
                raise ProviderError("Invalid HentaiHaven episode path.")
            series = await self.hh.series(parts[0])
            encoded = base64.b64encode(episode_path.encode()).decode()
            data = await self.hh.sources(encoded)
            normalized = data.get("sources") or []
            fallback = {"title": series.get("title") or parts[0],
                        "synopsis": series.get("synopsis") or "", "poster": series.get("poster") or data.get("poster") or "",
                        "genres": []}
        normalized = [x for x in normalized if isinstance(x.get("url"), str) and urlparse(x["url"]).scheme in ("https", "http")]
        if not normalized:
            raise ProviderError("Provider returned no usable video streams.")
        return {"title": str(fallback["title"]), "fallback": fallback, "sources": normalized}

    async def _alternate_hanime_sources(self, title: str) -> tuple[list[dict], dict] | None:
        """Collect exact same-episode candidates from every alternate provider.

        Do not stop after WatchHentai merely because its API returned a URL:
        external CDNs can return an HTML landing page at download time. The
        uploader must get WatchHentai and HentaiHaven candidates and try them
        sequentially until an actual media file is downloaded.
        """
        parsed = split_series_episode_title(title)
        if not parsed:
            LOG.warning("No reliable episode number in Hanime title; alternate-provider fallback skipped: %s", title)
            return None
        series_title, episode_number = parsed
        providers = (
            ("WatchHentai", self.wh.search, self.wh.series, self.wh.watch),
            ("HentaiHaven", self.hh.search, self.hh.series, None),
        )
        all_sources: list[dict] = []
        fallback_meta: dict | None = None
        seen_urls: set[str] = set()

        for provider_name, search_fn, series_fn, watch_fn in providers:
            try:
                matches = await search_fn(series_title)
                ranked = sorted(
                    matches or [],
                    key=lambda row: normalized_title_score(series_title, str(row.get("title") or "")),
                    reverse=True,
                )
                episode_candidates: list[tuple[str, dict | None, dict | None]] = []

                if ranked and normalized_title_score(
                    series_title, str(ranked[0].get("title") or "")
                ) >= 0.90:
                    series = await series_fn(str(ranked[0].get("slug") or ""))
                    episode = next(
                        (row for row in series.get("episodes") or []
                         if int(row.get("number") or 0) == episode_number),
                        None,
                    )
                    if episode and (episode.get("slug") or episode.get("id")):
                        episode_candidates.append((str(episode.get("slug") or episode.get("id")),
                                                   series, episode))

                # Always retain the documented WatchHentai episode convention
                # as a second candidate, even if the search index found a row.
                if provider_name == "WatchHentai":
                    series_slug = re.sub(r"[^a-z0-9]+", "-", series_title.casefold()).strip("-")
                    guessed_slug = f"{series_slug}-episode-{episode_number}-id-01"
                    if series_slug and not any(row[0] == guessed_slug for row in episode_candidates):
                        episode_candidates.append((guessed_slug, None, None))

                for episode_slug, series, episode in episode_candidates:
                    if provider_name == "WatchHentai":
                        data = await watch_fn(episode_slug)
                    else:
                        episode_id = str((episode or {}).get("id") or episode_slug)
                        data = await self.hh.sources(episode_id)

                    candidate_sources = []
                    for item in data.get("sources") or []:
                        if not isinstance(item, dict):
                            continue
                        url = item.get("url") or item.get("src")
                        if not isinstance(url, str) or urlparse(url).scheme not in ("https", "http"):
                            continue
                        if url in seen_urls:
                            continue
                        candidate_sources.append({
                            "url": url,
                            "label": f"{provider_name} · {item.get('label') or 'source'}",
                            "headers": item.get("headers") or {
                                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
                                "Referer": "https://watchhentai.net/" if provider_name == "WatchHentai" else "https://hentaihaven.xxx/",
                                **({"Origin": "https://watchhentai.net"} if provider_name == "WatchHentai" else {}),
                            },
                            "type": item.get("type") or "",
                            "is_hls": bool(item.get("is_hls")) or str(item.get("url") or item.get("src") or "").lower().split("?", 1)[0].endswith((".m3u8", ".m3u")),
                        })

                    if not candidate_sources:
                        LOG.info("%s episode candidate returned no media sources: provider=%s slug=%s",
                                 provider_name, series_title, episode_slug)
                        continue

                    resolved_title = str(
                        (series or {}).get("title")
                        or data.get("seriesTitle")
                        or data.get("title")
                        or series_title
                    )
                    if normalized_title_score(series_title, resolved_title) < 0.80:
                        LOG.warning(
                            "%s candidate title mismatch; refusing wrong episode: expected=%s got=%s slug=%s",
                            provider_name, series_title, resolved_title, episode_slug,
                        )
                        continue

                    for source in candidate_sources:
                        seen_urls.add(source["url"])
                        all_sources.append(source)

                    if fallback_meta is None:
                        fallback_meta = {
                            "title": resolved_title,
                            "synopsis": (series or {}).get("synopsis") or data.get("synopsis") or "",
                            "poster": (series or {}).get("poster") or data.get("poster") or data.get("seriesPoster") or data.get("thumbnail") or "",
                            "genres": (series or {}).get("genres") or data.get("genres") or [],
                            "episode_label": f"Episode {episode_number}",
                        }
                    LOG.warning(
                        "Collected exact alternate episode candidates: provider=%s series=%s episode=%s slug=%s sources=%s",
                        provider_name, series_title, episode_number, episode_slug, len(candidate_sources),
                    )
            except Exception as exc:
                LOG.warning(
                    "%s exact-episode fallback failed for %s episode %s: %s",
                    provider_name, series_title, episode_number, exc,
                )

        if not all_sources:
            return None
        return all_sources, fallback_meta or {
            "title": series_title,
            "episode_label": f"Episode {episode_number}",
            "genres": [],
        }

    async def upload_episode(self, key: str, requested_by: int, force: bool = False, auto_create: bool = False, series_hint: str | None = None):
        async with self._active:
            mapping = await self.db.get_mapping(key)
            destination = str((mapping or {}).get("channelId") or ("" if auto_create else self.settings.main_channel) or "")
            await self.db.claim_job(key, requested_by, force=force)
            workdir = Path(tempfile.mkdtemp(prefix="hanimenew-"))
            try:
                await self.db.log(key, "source_lookup_started")
                resolved = await self._resolve(key)
                meta = await self._metadata(resolved["title"], resolved["fallback"])
                invite_link = (mapping or {}).get("inviteLink") or ""
                if destination and not invite_link and self.user:
                    try:
                        invite_link = await self.user.export_chat_invite_link(destination)
                        await self.db.save_mapping(key, destination, invite_link=invite_link)
                    except Exception:
                        LOG.warning("Could not refresh invite link for existing destination %s", destination)
                source_error = None
                final_video = None
                for source in resolved["sources"]:
                    try:
                        raw = await download_video(
                            source["url"], str(workdir / "download"),
                            headers=source.get("headers"), force_hls=bool(source.get("is_hls")),
                        )
                        final_video = await self.ffmpeg.remux_or_encode(raw, workdir, quality=os.getenv("HANIME_QUALITY", "720"))
                        source_error = None
                        break
                    except Exception as exc:
                        source_error = exc
                        LOG.warning("Source %s failed; trying next provider stream: %s", source.get("label"), exc)
                if final_video is None and key.startswith("hanime:"):
                    alternate = await self._alternate_hanime_sources(resolved["title"])
                    if alternate:
                        alternate_sources, alternate_fallback = alternate
                        for source in alternate_sources:
                            try:
                                raw = await download_video(
                                    source["url"], str(workdir / "alternate-download"),
                                    headers=source.get("headers"),
                                    force_hls=bool(source.get("is_hls")),
                                )
                                final_video = await self.ffmpeg.remux_or_encode(
                                    raw, workdir, quality=os.getenv("HANIME_QUALITY", "720")
                                )
                                resolved["fallback"].update(alternate_fallback)
                                meta = await self._metadata(
                                    str(alternate_fallback.get("title") or resolved["title"]),
                                    {**resolved["fallback"], **alternate_fallback},
                                )
                                source_error = None
                                break
                            except Exception as exc:
                                source_error = exc
                                LOG.warning("Alternate source %s failed: %s", source.get("label"), exc)
                extractor_error_text = str(source_error or "").casefold()
                extractor_retry_blocked = any(
                    token in extractor_error_text for token in ("403", "webpage instead of a video", "text/html")
                )
                if final_video is None and key.startswith("hanime:") and not extractor_retry_blocked:
                    # Last-resort extractor attempt only when the original failure
                    # was not an explicit page/edge denial. Repeating a blocked
                    # webpage request from the same server cannot repair a 403.
                    try:
                        raw = await download_hanime_video(
                            key.split(":", 1)[1],
                            str(workdir / "hanime-extractor"),
                            quality=os.getenv("HANIME_QUALITY", "720"),
                        )
                        final_video = await self.ffmpeg.remux_or_encode(
                            raw, workdir, quality=os.getenv("HANIME_QUALITY", "720")
                        )
                        source_error = None
                        LOG.info("Hanime yt-dlp fallback completed for %s", key)
                    except Exception as exc:
                        source_error = exc
                        LOG.exception("Hanime yt-dlp fallback failed for %s", key)
                if final_video is None:
                    raise RuntimeError(
                        "No downloadable stream was available. Hanime may be rejecting this server "
                        "with HTTP 403; exact WatchHentai/HentaiHaven alternatives were also unavailable. "
                        f"Last provider error: {source_error}"
                    )
                if not destination:
                    if not self.user:
                        raise RuntimeError("No channel is mapped. Set TELEGRAM_USER_SESSION so the user session can create the destination channel.")
                    created = await self.publisher.create_dedicated_channel(
                        str(meta.get("title") or resolved["title"]),
                        str(meta.get("synopsis") or "")[:255],
                        os.getenv("BOT_USERNAME", ""),
                    )
                    destination = created["channel_id"]
                    invite_link = created["invite_link"]
                    await self.db.save_mapping(key, destination, invite_link=invite_link)
                    # Map every episode in the selected series to this channel,
                    # so selecting another episode later reuses the same channel.
                    if series_hint and key.startswith("watchhentai:"):
                        try:
                            series_data = await self.wh.series(series_hint)
                            for ep in series_data.get("episodes") or []:
                                if ep.get("slug"):
                                    await self.db.save_mapping("watchhentai:" + ep["slug"], destination, invite_link=invite_link)
                        except Exception:
                            LOG.exception("Could not pre-map all WatchHentai series episodes")
                    elif series_hint and key.startswith("hh:"):
                        try:
                            series_data = await self.hh.series(series_hint)
                            for ep in series_data.get("episodes") or []:
                                if ep.get("slug"):
                                    await self.db.save_mapping("hh:" + ep["slug"], destination, invite_link=invite_link)
                        except Exception:
                            LOG.exception("Could not pre-map all HentaiHaven series episodes")
                    await self.db.log(key, "dedicated_channel_created", {"channelId": destination})
                poster = meta.get("poster") or meta.get("thumbnail") or resolved["fallback"].get("poster")
                episode = str(resolved.get("fallback", {}).get("episode_label") or key.split(":", 1)[1])
                card = await make_episode_card(
                    str(meta.get("title") or resolved["title"]), episode, poster,
                    workdir / "episode-card.jpg", synopsis=str(meta.get("synopsis") or ""),
                    genres=meta.get("genres") if isinstance(meta.get("genres"), list) else [],
                    rating=str(meta.get("rating")) if meta.get("rating") else None,
                )
                thumb = await make_video_thumb(final_video, workdir / "telegram-thumbnail.jpg", self.ffmpeg.binary or "ffmpeg")
                caption = (
                    f"<b>{html.escape(str(meta.get('title') or resolved['title']))}</b>\n"
                    f"<blockquote><b>Episode:</b> {html.escape(episode)}\n"
                    f"<b>Quality:</b> {html.escape(os.getenv('HANIME_QUALITY', '720'))}p</blockquote>"
                    f"\n<b>Genres:</b> {html.escape(', '.join(meta.get('genres') or [])[:300])}"
                )
                sticker = os.getenv("PRIORITY_STICKER_ID") or os.getenv("STICKER_ID") or "Moldy_Raptor_Hub_by_fStikBot"

                async def post_priority_sticker(target: str) -> None:
                    try:
                        if sticker and sticker.startswith("Moldy_Raptor_Hub_by_fStikBot"):
                            sticker_set = await self.bot.get_sticker_set("Moldy_Raptor_Hub_by_fStikBot")
                            if not sticker_set.stickers:
                                raise RuntimeError("Configured sticker pack is empty.")
                            await self.bot.send_sticker(target, sticker_set.stickers[0].file_id)
                        else:
                            await self.bot.send_sticker(target, sticker)
                    except Exception:
                        LOG.exception("Priority sticker send failed; upload will continue")

                async def post_episode(target: str) -> None:
                    # Required sequence: synopsis card -> priority sticker ->
                    # join-channel card -> episode file -> priority sticker.
                    await self.publisher.send_card(target, card, caption)
                    await post_priority_sticker(target)
                    if invite_link:
                        await self.bot.send_message(
                            target,
                            f"<b>Join {html.escape(str(meta.get('title') or resolved['title']))} channel</b>",
                            parse_mode=ParseMode.HTML,
                            reply_markup=InlineKeyboardMarkup([[
                                InlineKeyboardButton("Join Channel", url=invite_link)
                            ]]),
                            disable_web_page_preview=True,
                        )
                    await self.publisher.send_video(
                        target, final_video, caption, thumb=thumb, as_document=True
                    )
                    await post_priority_sticker(target)

                try:
                    await post_episode(destination)
                except Exception:
                    # A dedicated/mapped channel can become unavailable if its
                    # permissions change. Preserve the post by falling back to
                    # MAIN_CHANNEL, but never silently change destinations when
                    # the configured main channel is the original target.
                    if not self.settings.main_channel or destination == self.settings.main_channel:
                        raise
                    LOG.exception("Mapped channel post failed; retrying complete post in MAIN_CHANNEL")
                    await self.db.log(key, "mapped_channel_fallback", {
                        "from": destination, "to": self.settings.main_channel
                    })
                    destination = self.settings.main_channel
                    await post_episode(destination)

                await self.db.finish_job(key, "completed", channelId=destination, fileName=final_video.name)
                await self.db.log(key, "upload_completed", {"channelId": destination, "bytes": final_video.stat().st_size})
                return destination
            except Exception as exc:
                await self.db.finish_job(key, "failed", error=str(exc)[:1000])
                await self.db.log(key, "upload_failed", {"error": str(exc)[:500]})
                raise
            finally:
                import shutil
                shutil.rmtree(workdir, ignore_errors=True)

    def _register(self):
        @self.bot.on_message(filters.command(["start", "help"]))
        async def start(_, message):
            await message.reply_text(
                "HanimeNew Python/Pyrogram worker.\n"
                "/search <H-anime title> — search Hanime, WatchHentai and HentaiHaven\n"
                "/whsearch <series title> — WatchHentai search\n"
                "/whseries <slug> — list WatchHentai episodes\n"
                "/hhseries <slug> — list HentaiHaven episodes\n"
                "/upload <provider:slug> — upload episode\n"
                "/resend <provider:slug> — intentional repost\n"
                "/map <provider:slug> <channel-id> — map destination\n"
                "/status — worker status"
            )

        @self.bot.on_message(filters.command("status"))
        async def status(_, message):
            if not self._admin(message): return await message.reply_text("Not authorized.")
            user_state = (
                "User session: connected/configured after startup."
                if self.user and self.user.is_connected else
                ("User session: INVALID Pyrogram session string (" + self.user_session_error + "). Bot search remains available; channel creation and large uploads are disabled until a valid Pyrogram session is configured."
                 if self.user_session_error else
                 "User session: not configured. Channel creation and large uploads are disabled.")
            )
            await message.reply_text(
                "HanimeNew Python worker is running. Providers: Hanime, WatchHentai, HentaiHaven, MAL enrichment. Upload queue: ready.\\n" + user_state
            )

        @self.bot.on_message(filters.command("search"))
        async def search(_, message):
            query = " ".join(message.command[1:]).strip()
            if not query:
                return await message.reply_text("Usage: /search <title>\\nExample: /search Kegareboshi")
            if not self._admin(message):
                return await message.reply_text(
                    "Not authorized. Add your numeric Telegram user ID to TELEGRAM_ADMIN_IDS (or legacy ADMINS) in Heroku Config Vars."
                )
            # Respond immediately, then fetch all provider lists concurrently.
            status = await message.reply_text(
                f"🔎 Searching H-anime sources for <b>{html.escape(query)}</b>…",
                parse_mode=ParseMode.HTML,
            )
            async def safe_search(label, awaitable):
                try:
                    return await asyncio.wait_for(awaitable, timeout=14), None
                except Exception as exc:
                    LOG.warning("%s search failed for %r: %s", label, query, exc)
                    return None, exc
            try:
                results = await asyncio.gather(
                    safe_search("WatchHentai", self.wh.search(query)),
                    safe_search("Hanime", self.hanime.search(query, per_page=10)),
                    safe_search("HentaiHaven", self.hh.search(query)),
                )
                watch, watch_error = results[0]
                hanime, hanime_error = results[1]
                haven, haven_error = results[2]
                buttons = []
                if watch:
                    for item in watch[:8]:
                        slug = str(item.get("slug") or "")
                        if slug:
                            label = "▶ WatchHentai · " + str(item.get("title") or "Untitled")
                            buttons.append([InlineKeyboardButton(label[:60], callback_data="series|wh|" + slug)])
                if hanime and isinstance(hanime, dict):
                    for item in (hanime.get("results") or [])[:8]:
                        slug = str(item.get("slug") or "")
                        if slug:
                            label = "🎬 Hanime · " + str(item.get("title") or "Untitled")
                            buttons.append([InlineKeyboardButton(label[:60], callback_data="upload|hanime|" + slug)])
                if haven:
                    for item in haven[:8]:
                        slug = str(item.get("slug") or "")
                        if slug:
                            label = "🔞 HentaiHaven · " + str(item.get("title") or "Untitled")
                            buttons.append([InlineKeyboardButton(label[:60], callback_data="series|hh|" + slug)])
                if not buttons:
                    errors = [
                        f"{name}: {str(err)[:180]}"
                        for name, err in (
                            ("WatchHentai", watch_error),
                            ("Hanime", hanime_error),
                            ("HentaiHaven", haven_error),
                        ) if err
                    ]
                    detail = "\\n".join(errors) if errors else "All three providers returned no matching titles."
                    return await status.edit_text(
                        f"No matching titles found for <b>{html.escape(query)}</b>.\\n\\n{html.escape(detail)}",
                        parse_mode=ParseMode.HTML,
                    )
                await status.edit_text(
                    f"📚 <b>Search results:</b> {html.escape(query)}\\n"
                    "Choose a result below. WatchHentai and HentaiHaven open episode lists with an Upload ALL button; Hanime selections start the selected video upload.",
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup(buttons),
                    disable_web_page_preview=True,
                )
            except Exception as exc:
                LOG.exception("Interactive /search failed")
                await status.edit_text(f"Search failed: {html.escape(str(exc)[:500])}")
        @self.bot.on_callback_query(filters.regex(r"^(series|upload|bulk)\|"))
        async def search_selection(_, query):
            if not query.from_user or query.from_user.id not in self.settings.admins:
                return await query.answer("Not authorized.", show_alert=True)
            try:
                parts = (query.data or "").split("|", 3)
                action, provider, slug = parts[:3]
                series_hint = parts[3] if len(parts) > 3 else None
                if action == "bulk":
                    series = await (self.wh.series(slug) if provider == "wh" else self.hh.series(slug))
                    episodes = series.get("episodes") or []
                    if not episodes:
                        return await query.answer("This series has no episodes.", show_alert=True)
                    await query.answer("Starting full-series upload queue…")
                    progress = await query.message.reply_text(
                        f"📥 Starting all {len(episodes)} episodes of <b>{html.escape(series.get('title') or slug)}</b>. "
                        "Episodes will upload sequentially to the same channel.",
                        parse_mode=ParseMode.HTML,
                    )
                    prefix = "watchhentai" if provider == "wh" else "hh"
                    completed = []
                    failed = []
                    for index, episode in enumerate(episodes, 1):
                        ep_slug = episode.get("slug") or episode.get("id")
                        if not ep_slug:
                            failed.append(f"EP {episode.get('number') or index}: missing episode ID")
                            continue
                        key = f"{prefix}:{ep_slug}"
                        try:
                            await progress.edit_text(
                                f"📥 <b>{html.escape(series.get('title') or slug)}</b>\n"
                                f"Uploading episode {index}/{len(episodes)}: {html.escape(str(episode.get('title') or ep_slug))}\n"
                                f"Completed: {len(completed)} · Failed: {len(failed)}",
                                parse_mode=ParseMode.HTML,
                            )
                            await self.upload_episode(key, query.from_user.id, auto_create=True, series_hint=slug)
                            completed.append(key)
                        except Exception as episode_error:
                            LOG.exception("Bulk episode upload failed: %s", key)
                            failed.append(f"{key}: {str(episode_error)[:160]}")
                    summary = (
                        f"✅ <b>Bulk upload finished</b>\n"
                        f"Series: {html.escape(series.get('title') or slug)}\n"
                        f"Uploaded: {len(completed)}/{len(episodes)}\n"
                        f"Failed: {len(failed)}"
                    )
                    if failed:
                        summary += "\n\n<b>Failures:</b>\n" + html.escape("\n".join(failed[:10]))
                    return await progress.edit_text(summary, parse_mode=ParseMode.HTML)
                if action == "series":
                    if provider == "wh":
                        series = await self.wh.series(slug)
                        prefix = "watchhentai"
                    else:
                        series = await self.hh.series(slug)
                        prefix = "hh"
                    rows = series.get("episodes") or []
                    keyboard = []
                    episodes = rows[:95]
                    bulk_callback = f"bulk|{prefix}|{slug}"
                    if episodes and len(bulk_callback.encode("utf-8")) <= 64:
                        keyboard.append([InlineKeyboardButton(
                            f"⬇️ Upload ALL {len(rows)} episodes",
                            callback_data=bulk_callback,
                        )])
                    for ep in episodes:
                        ep_slug = ep.get("slug") or ep.get("id")
                        if ep_slug:
                            label = f"EP {ep.get('number') or '?'} · {ep.get('title') or 'Episode'}"
                            callback = f"upload|{prefix}|{ep_slug}|{slug}"
                            if len(callback.encode("utf-8")) <= 64:
                                keyboard.append([InlineKeyboardButton(label[:60], callback_data=callback)])
                    if not keyboard:
                        return await query.answer("No selectable episodes found.", show_alert=True)
                    await query.message.edit_text(
                        f"<b>{html.escape(series.get('title') or slug)}</b>\n"
                        f"<b>{len(rows)} episodes found.</b> Choose one episode or upload the full series:",
                        parse_mode=ParseMode.HTML,
                        reply_markup=InlineKeyboardMarkup(keyboard),
                    )
                    return await query.answer("Episode list ready")
                key = f"{provider}:{slug}"
                await query.answer("Starting episode upload…")
                status_msg = await query.message.reply_text("Preparing selected episode. Creating a channel if no mapping exists…")
                destination = await self.upload_episode(key, query.from_user.id, auto_create=True, series_hint=series_hint)
                await status_msg.edit_text(f"Upload completed. Destination: <code>{html.escape(destination)}</code>", parse_mode=ParseMode.HTML)
            except Exception as exc:
                LOG.exception("Interactive /search selection failed")
                await query.answer("Selection failed; see bot reply.", show_alert=True)
                await query.message.reply_text(f"Selection failed: {html.escape(str(exc)[:500])}")

        @self.bot.on_message(filters.command("whsearch"))
        async def whsearch(_, message):
            if not self._admin(message): return await message.reply_text("Not authorized.")
            query = " ".join(message.command[1:]).strip()
            if not query: return await message.reply_text("Usage: /whsearch <series title>")
            try:
                rows = await self.wh.search(query)
                if not rows: return await message.reply_text("No WatchHentai matches.")
                await message.reply_text("\n\n".join(f"{i}. {x['title']}\nSlug: {x['slug']}\n/whseries {x['slug']}" for i, x in enumerate(rows[:10], 1)))
            except Exception as exc:
                await self._reply_error(message, "WatchHentai search", exc)

        @self.bot.on_message(filters.command("hhseries"))
        async def hhseries(_, message):
            if not self._admin(message): return await message.reply_text("Not authorized.")
            slug = " ".join(message.command[1:]).strip()
            try:
                series = await self.hh.series(slug)
                lines = [f"{x['number']}. {html.escape(x['title'])}\n/upload hh:{x['slug']}" for x in series["episodes"][:35]]
                await message.reply_text(f"<b>{html.escape(series['title'])}</b>\nEpisodes: {len(series['episodes'])}\n\n" + "\n".join(lines),
                                         parse_mode=ParseMode.HTML, disable_web_page_preview=True)
            except Exception as exc:
                await self._reply_error(message, "HentaiHaven series", exc)

        @self.bot.on_message(filters.command("whchannel"))
        async def whchannel(_, message):
            if not self._admin(message): return await message.reply_text("Not authorized.")
            slug = " ".join(message.command[1:]).strip()
            if not re.fullmatch(r"[A-Za-z0-9-]+", slug): return await message.reply_text("Usage: /whchannel <series-slug>")
            if not self.user: return await message.reply_text("Set TELEGRAM_USER_SESSION to enable dedicated-channel creation.")
            try:
                series = await self.wh.series(slug)
                created = await self.publisher.create_dedicated_channel(series["title"], series.get("synopsis", ""), os.getenv("BOT_USERNAME", ""))
                for episode in series["episodes"]:
                    await self.db.save_mapping("watchhentai:" + episode["slug"], created["channel_id"])
                await message.reply_text("Dedicated channel created. Mapped episodes: " + str(len(series["episodes"])) +
                                         "\nChannel: " + created["channel_id"] + "\nInvite: " + created["invite_link"])
            except Exception as exc:
                await self._reply_error(message, "WatchHentai channel creation", exc)

        @self.bot.on_message(filters.command("hhchannel"))
        async def hhchannel(_, message):
            if not self._admin(message): return await message.reply_text("Not authorized.")
            slug = " ".join(message.command[1:]).strip()
            if not slug: return await message.reply_text("Usage: /hhchannel <series-slug>")
            if not self.user: return await message.reply_text("Set TELEGRAM_USER_SESSION to enable dedicated-channel creation.")
            try:
                series = await self.hh.series(slug)
                created = await self.publisher.create_dedicated_channel(series["title"], series.get("synopsis", ""), os.getenv("BOT_USERNAME", ""))
                for episode in series["episodes"]:
                    await self.db.save_mapping("hh:" + episode["slug"], created["channel_id"])
                await message.reply_text("Dedicated channel created. Mapped episodes: " + str(len(series["episodes"])) +
                                         "\nChannel: " + created["channel_id"] + "\nInvite: " + created["invite_link"])
            except Exception as exc:
                await self._reply_error(message, "HentaiHaven channel creation", exc)

        @self.bot.on_message(filters.command("whseries"))
        async def whseries(_, message):
            if not self._admin(message): return await message.reply_text("Not authorized.")
            slug = " ".join(message.command[1:]).strip()
            try:
                series = await self.wh.series(slug)
                rows = series["episodes"][:35]
                await message.reply_text(
                    f"<b>{html.escape(series['title'])}</b>\nEpisodes: {len(series['episodes'])}\n\n" +
                    "\n".join(f"{x['number']}. {html.escape(x['title'])}\n/upload watchhentai:{x['slug']}" for x in rows),
                    parse_mode=ParseMode.HTML, disable_web_page_preview=True,
                )
            except Exception as exc:
                await self._reply_error(message, "WatchHentai series", exc)

        @self.bot.on_message(filters.command(["upload", "test"]))
        async def upload(_, message):
            if not self._admin(message): return await message.reply_text("Not authorized.")
            key = " ".join(message.command[1:]).strip()
            if not KEY_RE.fullmatch(key): return await message.reply_text("Usage: /upload watchhentai:<episode-slug>, hanime:<video-slug> or hh:<series-slug>/<episode-slug>")
            status_msg = await message.reply_text("Resolving H-anime source, checking MAL metadata, downloading and preparing the episode…")
            try:
                destination = await self.upload_episode(key, message.from_user.id)
                await status_msg.edit_text(f"Upload completed. Destination: <code>{html.escape(destination)}</code>", parse_mode=ParseMode.HTML)
            except Exception as exc:
                await self._reply_error(status_msg, "Episode upload", exc)

        @self.bot.on_message(filters.command("resend"))
        async def resend(_, message):
            if not self._admin(message): return await message.reply_text("Not authorized.")
            key = " ".join(message.command[1:]).strip()
            if not KEY_RE.fullmatch(key): return await message.reply_text("Usage: /resend watchhentai:<episode-slug> or /resend hanime:<video-slug>")
            try:
                destination = await self.upload_episode(key, message.from_user.id, force=True)
                await message.reply_text(f"Intentional resend completed to {destination}.")
            except Exception as exc:
                await self._reply_error(message, "Resend", exc)

        @self.bot.on_message(filters.command("map"))
        async def map_channel(_, message):
            if not self._admin(message): return await message.reply_text("Not authorized.")
            args = message.command[1:]
            if len(args) != 2 or not KEY_RE.fullmatch(args[0]): return await message.reply_text("Usage: /map <watchhentai:slug|hanime:slug> <channel-id>")
            try:
                await self.db.save_mapping(args[0], args[1])
                await message.reply_text("Episode destination mapping saved.")
            except Exception as exc:
                await self._reply_error(message, "Channel mapping", exc)

    async def run(self):
        await self.db.connect()
        # Pyrogram may defer decoding/validating the session string until start().
        # A bad optional user session must never prevent the bot-token client from running.
        if self.user:
            try:
                await self.user.start()
                LOG.info("Pyrogram user session connected for large uploads/channel operations")
            except Exception as exc:
                self.user_session_error = type(exc).__name__
                LOG.exception(
                    "Could not start optional Pyrogram user session; "
                    "continuing with bot-token client only"
                )
                self.user = None
                self.publisher.user = None
        await self.bot.start()
        LOG.info("HanimeNew Python worker started; anime RSS/torrent pipeline is not loaded.")
        await asyncio.Event().wait()

    async def stop(self):
        try:
            if self.bot.is_connected: await self.bot.stop()
        finally:
            try:
                if self.user and self.user.is_connected: await self.user.stop()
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
