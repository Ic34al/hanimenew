from __future__ import annotations

import asyncio
import html
import ipaddress
import logging
import os
import re
import shutil
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urljoin, urlparse

import aiohttp

from .media import FFmpeg, download_video

LOG = logging.getLogger("hanimenew.watchhentai")


class ProviderError(RuntimeError):
    """A WatchHentai lookup or media-download failure."""


class WatchHentaiProvider:
    """WatchHentai-only catalogue and media provider.

    It uses the project's WatchHentai API first, then the API download route,
    then extracts direct media URLs from WatchHentai's own episode pages.
    It never switches catalogue/provider.
    """

    SITE_BASE = "https://watchhentai.net"
    DEFAULT_API_BASE = "https://watchhentai-api.vercel.app/api"
    SLUG_RE = re.compile(r"^[A-Za-z0-9-]{1,180}$")
    KEY_RE = re.compile(r"^watchhentai:([A-Za-z0-9-]{1,180})$")
    MEDIA_EXTENSIONS = {".mp4", ".m3u8", ".m3u", ".mpd", ".webm", ".mkv", ".mov", ".ts"}

    def __init__(self, api_base: str | None = None):
        self.api_base = (api_base or self.DEFAULT_API_BASE).strip().rstrip("/")
        self.ffmpeg = FFmpeg()
        parsed = urlparse(self.api_base)
        if (
            parsed.scheme not in {"https", "http"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
        ):
            raise ValueError("WATCHHENTAI_API_BASE must be an absolute HTTP(S) API URL.")

    @classmethod
    def safe_slug(cls, value: str) -> str:
        raw = str(value or "").strip()
        if raw.startswith(("http://", "https://")):
            raw = urlparse(raw).path
        slug = raw.strip("/").split("/")[-1]
        if not cls.SLUG_RE.fullmatch(slug):
            raise ValueError("Invalid WatchHentai slug.")
        return slug

    @classmethod
    def episode_key(cls, episode_slug: str) -> str:
        return "watchhentai:" + cls.safe_slug(episode_slug)

    @classmethod
    def parse_key(cls, key: str) -> str:
        match = cls.KEY_RE.fullmatch(str(key or "").strip())
        if not match:
            raise ValueError("Use watchhentai:<episode-slug>.")
        return match.group(1)

    async def _get_json(self, path: str, params: dict | None = None):
        url = self.api_base + path
        timeout = aiohttp.ClientTimeout(total=30, connect=10, sock_read=25)
        headers = {
            "accept": "application/json",
            "user-agent": "hanimenew-pyrogram-worker/1.0",
        }
        last_error: Exception | None = None

        for attempt in range(1, 4):
            try:
                async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
                    async with session.get(url, params=params, allow_redirects=True) as response:
                        if response.status >= 400:
                            error = ProviderError(
                                f"WatchHentai API returned HTTP {response.status} for {path}"
                            )
                            if response.status < 500 and response.status != 429:
                                raise error
                            last_error = error
                        else:
                            try:
                                body = await response.json(content_type=None)
                            except Exception as exc:
                                raise ProviderError(
                                    f"WatchHentai API returned invalid JSON for {path}."
                                ) from exc
                            if isinstance(body, dict) and body.get("success") is False:
                                raise ProviderError(
                                    str(body.get("error") or "WatchHentai API request failed")
                                )
                            data = body.get("data", body) if isinstance(body, dict) else body
                            if not isinstance(data, (dict, list)):
                                raise ProviderError(
                                    f"WatchHentai API returned an invalid payload for {path}."
                                )
                            return data
            except ProviderError as exc:
                if not re.search(r"HTTP (?:429|5\d\d)", str(exc)):
                    raise
                last_error = exc
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                last_error = exc

            if attempt < 3:
                await asyncio.sleep(attempt * 1.2)

        raise ProviderError(
            "WatchHentai API is temporarily unavailable after 3 attempts: "
            + f"{type(last_error).__name__}: {last_error}"
        )

    @staticmethod
    def _last_slug(value: object) -> str:
        raw = str(value or "").strip()
        if raw.startswith(("http://", "https://")):
            raw = urlparse(raw).path
        return raw.rstrip("/").split("/")[-1] if raw else ""

    @classmethod
    def _normalize_search_rows(cls, payload) -> list[dict]:
        rows = payload if isinstance(payload, list) else []
        if isinstance(payload, dict):
            for name in ("items", "results", "series"):
                if isinstance(payload.get(name), list):
                    rows = payload[name]
                    break

        result, seen = [], set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            title = str(row.get("title") or row.get("name") or "").strip()
            slug = cls._last_slug(row.get("slug") or row.get("url") or row.get("link"))
            if not title or not cls.SLUG_RE.fullmatch(slug) or slug in seen:
                continue
            seen.add(slug)
            episodes = row.get("episodes")
            result.append({
                "title": title,
                "slug": slug,
                "poster": str(row.get("poster") or row.get("cover") or row.get("thumbnail") or ""),
                "episodeCount": str(
                    row.get("episodeCount")
                    or row.get("episode_count")
                    or row.get("totalEpisodes")
                    or row.get("total_episodes")
                    or (len(episodes) if isinstance(episodes, list) else "")
                ),
            })
        return result

    async def search(self, query: str, limit: int = 8) -> list[dict]:
        query = str(query or "").strip()
        if not query:
            return []
        search_error = None
        max_items = max(1, min(int(limit), 20))

        try:
            rows = self._normalize_search_rows(await self._get_json("/search", {"q": query}))
            if rows:
                return rows[:max_items]
        except Exception as exc:
            search_error = exc

        # Search HTML/API may return an empty set despite a valid title.
        # Fall back only to WatchHentai's own series index and match locally.
        try:
            rows = self._normalize_search_rows(await self._get_json("/series"))
            needle = query.casefold()
            matches = [
                item for item in rows
                if needle in item["title"].casefold()
                or item["title"].casefold() in needle
            ]
            if matches:
                return matches[:max_items]
        except Exception as exc:
            if search_error:
                raise ProviderError(
                    f"WatchHentai search failed: {search_error}; series fallback failed: {exc}"
                ) from exc
            raise

        if search_error:
            raise ProviderError(f"WatchHentai search failed: {search_error}") from search_error
        return []

    async def series(self, slug: str) -> dict:
        slug = self.safe_slug(slug)
        payload = await self._get_json("/series/" + quote(slug, safe=""))
        if not isinstance(payload, dict):
            raise ProviderError("WatchHentai series endpoint returned an invalid series object.")

        episodes = []
        raw_episodes = payload.get("episodes") if isinstance(payload.get("episodes"), list) else []
        for index, item in enumerate(raw_episodes, 1):
            if not isinstance(item, dict):
                continue
            episode_slug = self._last_slug(
                item.get("slug") or item.get("url") or item.get("watchUrl")
            )
            if not self.SLUG_RE.fullmatch(episode_slug):
                continue
            try:
                number = int(item.get("number") or item.get("episodeNumber") or index)
            except (TypeError, ValueError):
                number = index
            if number < 1:
                number = index
            episodes.append({
                "number": number,
                "title": str(item.get("title") or f"Episode {number}"),
                "slug": episode_slug,
                "thumbnail": str(item.get("thumbnail") or ""),
                "date": str(item.get("date") or ""),
            })
        episodes.sort(key=lambda item: item["number"])

        raw_genres = payload.get("genres") or []
        genres = []
        if isinstance(raw_genres, list):
            for item in raw_genres:
                value = item.get("name") if isinstance(item, dict) else item
                if str(value or "").strip():
                    genres.append(str(value).strip())

        return {
            "title": str(payload.get("title") or slug),
            "slug": slug,
            "poster": str(payload.get("poster") or payload.get("seriesPoster") or ""),
            "synopsis": str(payload.get("synopsis") or payload.get("description") or ""),
            "genres": genres,
            "rating": str(payload.get("rating") or ""),
            "year": str(payload.get("year") or ""),
            "status": str(payload.get("status") or ""),
            "studio": str(payload.get("studio") or ""),
            "episodes": episodes,
        }

    @staticmethod
    def _public_http_url(value: object) -> str:
        raw = html.unescape(str(value or "").strip())
        for _ in range(3):
            decoded = unquote(raw)
            if decoded == raw:
                break
            raw = decoded

        parsed = urlparse(raw)
        if (
            parsed.scheme not in {"https", "http"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
        ):
            return ""

        host = parsed.hostname.lower().rstrip(".")
        if host in {"localhost", "localhost.localdomain"} or host.endswith((".localhost", ".local")):
            return ""
        try:
            address = ipaddress.ip_address(host)
            if not address.is_global:
                return ""
        except ValueError:
            pass
        return raw

    @classmethod
    def _collect_video_sources(cls, payload) -> list[dict]:
        found, seen = [], set()
        candidate_keys = {
            "src", "file", "url", "downloadurl", "originalsrc", "alternatesrc"
        }

        def add(candidate, label="Video source", mime="", source_headers=None):
            url = cls._public_http_url(candidate)
            if not url or url in seen:
                return
            parsed = urlparse(url)
            suffix = Path(parsed.path).suffix.lower()
            host = (parsed.hostname or "").lower().removeprefix("www.")
            mime_value = str(mime or "").lower()
            media_mime = (
                mime_value.startswith("video/")
                or "mpegurl" in mime_value
                or "dash+xml" in mime_value
            )
            type_hint = mime_value in {"mp4", "m3u8", "m3u", "hls", "mpd"}
            has_media_path = suffix in cls.MEDIA_EXTENSIONS

            # This domain's pages can be mislabeled video/mp4; require a
            # real media extension for WatchHentai-hosted URLs.
            if host == "watchhentai.net" and not has_media_path:
                return
            if not has_media_path and not media_mime and not type_hint:
                return

            seen.add(url)
            if suffix in {".m3u8", ".m3u"} or "mpegurl" in mime_value or mime_value in {"hls", "m3u8"}:
                media_type = "application/vnd.apple.mpegurl"
            elif "dash+xml" in mime_value or suffix == ".mpd":
                media_type = "application/dash+xml"
            else:
                media_type = "video/mp4"
            found.append({
                "src": url,
                "type": media_type,
                "label": str(label or "Video source"),
                "headers": source_headers if isinstance(source_headers, dict) else {},
            })

        def scan(value, inherited_mime="", depth=0):
            if depth > 10 or value is None:
                return
            if isinstance(value, list):
                for item in value:
                    scan(item, inherited_mime, depth + 1)
                return
            if isinstance(value, dict):
                local_type = str(
                    value.get("type") or value.get("mimeType")
                    or value.get("mime") or inherited_mime or ""
                )
                label = str(value.get("label") or value.get("quality") or "Video source")
                source_headers = value.get("headers") if isinstance(value.get("headers"), dict) else {}
                for key, candidate in value.items():
                    if key.lower() in candidate_keys and isinstance(candidate, str):
                        add(candidate, label if label != "Video source" else key, local_type, source_headers)
                        try:
                            embedded = parse_qs(urlparse(unquote(candidate)).query).get("source", [""])[0]
                            if embedded:
                                add(embedded, "Embedded CDN source", "video/mp4")
                        except Exception:
                            pass
                    elif isinstance(candidate, (dict, list)):
                        scan(candidate, local_type, depth + 1)

        scan(payload)
        return found

    async def _scrape_episode_page(self, slug: str) -> list[dict]:
        headers = {
            "user-agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 Chrome/131 Safari/537.36"
            ),
            "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "referer": self.SITE_BASE + "/",
        }
        timeout = aiohttp.ClientTimeout(total=25, connect=10, sock_read=20)
        pages = [
            f"{self.SITE_BASE}/videos/{quote(slug, safe='')}/",
            f"{self.SITE_BASE}/download/{quote(slug, safe='')}/",
        ]
        sources, seen = [], set()
        attr_re = re.compile(r"""([^\s=]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.I)
        source_re = re.compile(r"""[?&]source=([^"'<>\s]+)""", re.I)
        file_re = re.compile(r"""(?:file|contentUrl|src)\s*[:=]\s*["']([^"']+)["']""", re.I)

        def add(raw, label="Page media source", mime=""):
            url = self._public_http_url(raw)
            if not url or url in seen:
                return
            parsed = urlparse(url)
            suffix = Path(parsed.path).suffix.lower()
            host = (parsed.hostname or "").lower().removeprefix("www.")
            mime_value = str(mime or "").lower()
            if host == "watchhentai.net" and suffix not in self.MEDIA_EXTENSIONS:
                return
            if suffix not in self.MEDIA_EXTENSIONS and not (
                mime_value.startswith("video/") or "mpegurl" in mime_value
            ):
                return
            seen.add(url)
            media_type = (
                "application/vnd.apple.mpegurl"
                if suffix in {".m3u8", ".m3u"} else "video/mp4"
            )
            sources.append({"src": url, "type": media_type, "label": label})

        for page_url in pages:
            try:
                async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
                    async with session.get(page_url, allow_redirects=True) as response:
                        if response.status >= 400:
                            LOG.warning(
                                "WatchHentai episode page returned HTTP %s: %s",
                                response.status, page_url,
                            )
                            continue
                        page = await response.text(errors="replace")
            except Exception as exc:
                LOG.warning("WatchHentai page scrape failed (%s): %s", page_url, exc)
                continue

            player_pages = []
            tags = re.findall(r"<(?:iframe|video|source|embed)\b[^>]*>", page, re.I)
            for tag in tags:
                attrs = {
                    match.group(1).lower(): html.unescape(match.group(2) or match.group(3) or "")
                    for match in attr_re.finditer(tag)
                }
                for name in (
                    "src", "data-src", "data-litespeed-src", "data-lazy-src",
                    "data-url", "data-iframe-src", "data-player", "href",
                ):
                    value = attrs.get(name)
                    if not value:
                        continue
                    absolute = urljoin(page_url, value)
                    parsed = urlparse(absolute)
                    embedded = parse_qs(parsed.query).get("source", [""])[0]
                    if embedded:
                        add(embedded, "Embedded player source", "video/mp4")
                    add(absolute)
                    if parsed.scheme in {"http", "https"} and (
                        "/jwplayer/" in parsed.path
                        or "/plyr/" in parsed.path
                        or tag.lower().startswith("<iframe")
                    ):
                        if absolute not in player_pages:
                            player_pages.append(absolute)

            for match in source_re.finditer(page):
                add(match.group(1), "Page embedded source", "video/mp4")
            for match in file_re.finditer(page):
                add(match.group(1), "Inline player source", "video/mp4")

            for player_url in player_pages[:4]:
                try:
                    async with aiohttp.ClientSession(
                        timeout=timeout,
                        headers={**headers, "referer": page_url},
                    ) as session:
                        async with session.get(player_url, allow_redirects=True) as response:
                            if response.status >= 400:
                                continue
                            player_html = await response.text(errors="replace")
                    for match in source_re.finditer(player_url + " " + player_html):
                        add(match.group(1), "JWPlayer CDN source", "video/mp4")
                    for match in file_re.finditer(player_html):
                        add(match.group(1), "JWPlayer file source", "video/mp4")
                except Exception as exc:
                    LOG.warning("WatchHentai player-page fetch failed: %s", exc)

        return sources

    async def watch(self, episode_slug: str) -> dict:
        slug = self.safe_slug(episode_slug)
        watch_data, watch_error = {}, None
        try:
            watch_data = await self._get_json("/watch/" + quote(slug, safe=""))
        except Exception as exc:
            watch_error = exc

        sources = self._collect_video_sources(watch_data)
        download_data, download_error = {}, None
        if not sources:
            try:
                download_data = await self._get_json("/download/" + quote(slug, safe=""))
                sources = self._collect_video_sources(download_data)
            except Exception as exc:
                download_error = exc

        if not sources:
            sources = await self._scrape_episode_page(slug)

        if not sources:
            details = []
            if watch_error:
                details.append("watch API: " + str(watch_error))
            if download_error:
                details.append("download API: " + str(download_error))
            raise ProviderError(
                "WatchHentai returned no direct playable video source. "
                + ("; ".join(details) if details else
                   "Its episode pages exposed no direct media URL.")
            )

        meta = watch_data if isinstance(watch_data, dict) and watch_data else download_data
        player = meta.get("player") if isinstance(meta, dict) else {}
        player = player if isinstance(player, dict) else {}
        raw_genres = meta.get("genres") if isinstance(meta, dict) else []
        genres = []
        if isinstance(raw_genres, list):
            genres = [
                str(item.get("name") or "") if isinstance(item, dict) else str(item)
                for item in raw_genres
            ]

        return {
            "title": str(meta.get("title") or slug),
            "seriesTitle": str(meta.get("seriesTitle") or meta.get("title") or slug),
            "episodeTitle": str(meta.get("episodeTitle") or "Episode"),
            "url": str(meta.get("url") or meta.get("watchUrl") or ""),
            "seriesUrl": str(meta.get("seriesUrl") or ""),
            "synopsis": str(meta.get("synopsis") or meta.get("description") or ""),
            "seriesPoster": str(meta.get("seriesPoster") or ""),
            "thumbnail": str(meta.get("thumbnail") or ""),
            "playerThumbnail": str(player.get("thumbnail") or ""),
            "genres": genres,
            "rating": str(meta.get("rating") or ""),
            "sources": sources,
        }

    @staticmethod
    def _quality_score(label: str) -> int:
        match = re.search(r"(\d{3,4})\s*p", str(label or ""), re.I)
        return int(match.group(1)) if match else 0

    @classmethod
    def _order_sources(cls, sources: list[dict], preferred_quality: str) -> list[dict]:
        try:
            target = int(preferred_quality)
        except (TypeError, ValueError):
            target = 720

        scored = [
            (cls._quality_score(item.get("label", "")), index, item)
            for index, item in enumerate(sources)
        ]
        scored.sort(key=lambda row: (
            0 if row[0] == target
            else 1 if 0 < row[0] < target
            else 2 if row[0] > target
            else 3,
            abs(row[0] - target) if row[0] else 9999,
            row[1],
        ))
        return [row[2] for row in scored]

    async def resolve(self, key: str, output_dir: Path, episode_url: str | None = None) -> dict:
        episode_slug = self.parse_key(key)
        episode = await self.watch(episode_slug)
        sources = self._order_sources(episode["sources"], os.getenv("VIDEO_QUALITY", "720"))
        if not sources:
            raise ProviderError("WatchHentai returned no playable media sources.")

        fallback = {
            "poster": episode.get("seriesPoster") or episode.get("thumbnail") or "",
            "thumbnail": episode.get("thumbnail") or episode.get("playerThumbnail") or "",
            "synopsis": episode.get("synopsis") or "",
            "genres": episode.get("genres") or [],
            "rating": episode.get("rating") or "",
            "episode_label": episode.get("episodeTitle") or "Episode",
            "episode_slug": episode_slug,
        }
        return {
            "title": episode.get("seriesTitle") or episode.get("title") or episode_slug,
            "episode": episode,
            "episode_slug": episode_slug,
            "episode_title": episode.get("episodeTitle") or "Episode",
            "sources": sources,
            "fallback": fallback,
            "output_dir": str(output_dir),
        }

    async def download(self, resolved: dict) -> Path:
        output_dir = Path(resolved["output_dir"])
        output_dir.mkdir(parents=True, exist_ok=True)
        failures = []
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 Chrome/131 Safari/537.36"
            ),
            "Accept": "*/*",
        }

        for index, source in enumerate(resolved.get("sources") or [], 1):
            url = self._public_http_url(source.get("src"))
            if not url:
                continue
            attempt_dir = output_dir / f"watchhentai-source-{index}"
            shutil.rmtree(attempt_dir, ignore_errors=True)
            attempt_dir.mkdir(parents=True, exist_ok=True)
            try:
                path = await asyncio.wait_for(
                    download_video(
                        url,
                        str(attempt_dir),
                        headers={**headers, **(source.get("headers") or {})},
                        referer=self.SITE_BASE + "/",
                    ),
                    timeout=2400,
                )
                await self.ffmpeg.validate_episode_file(path)
                return path
            except Exception as exc:
                host = urlparse(url).hostname or "unknown host"
                detail = f"{host} ({source.get('label') or 'source'}): {type(exc).__name__}: {exc}"
                failures.append(detail)
                LOG.warning("WatchHentai media source failed: %s", detail)

        raise ProviderError(
            "All WatchHentai direct media URLs failed; no other provider was attempted. "
            + "; ".join(failures[-5:])
        )
