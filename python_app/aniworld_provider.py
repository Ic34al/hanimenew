from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path
from urllib.parse import urlparse

import aiohttp


class ProviderError(RuntimeError):
    pass


class AniWorldHentaiHavenProvider:
    """Compatibility-named adapter; media is resolved and downloaded ONLY via WatchHentai API.

    The old AniWorld/HentaiHaven mirror path is deliberately not used. The worker's
    existing hh:<series-slug>:<episode-number> keys are retained to avoid breaking
    saved Telegram callbacks and MongoDB mappings during migration.
    """

    BASE_URL = "https://watchhentai.net"
    API_BASE_URL = os.getenv(
        "WATCHHENTAI_API_BASE_URL", "https://watchhentai-api.vercel.app/api"
    ).strip().rstrip("/")
    _SLUG_RE = re.compile(r"^[A-Za-z0-9-]{1,120}$")
    _KEY_RE = re.compile(r"^hh:([A-Za-z0-9-]{1,120}):([1-9][0-9]{0,2})$")

    @classmethod
    def _slug_from_url(cls, value: str) -> str:
        parsed = urlparse(str(value or "").strip())
        if parsed.scheme not in {"http", "https"} or parsed.hostname not in {
            "watchhentai.net", "www.watchhentai.net"
        }:
            raise ValueError("Expected a WatchHentai title or episode URL.")
        match = re.fullmatch(r"/(?:series|videos|download)/([A-Za-z0-9-]+)/?", parsed.path, re.I)
        if not match:
            raise ValueError("Expected a WatchHentai series or episode URL.")
        return match.group(1)

    @classmethod
    def _series_url(cls, value: str) -> str:
        value = str(value or "").strip()
        if value.startswith(("http://", "https://")):
            slug = cls._slug_from_url(value)
        else:
            slug = value
            if not cls._SLUG_RE.fullmatch(slug):
                raise ValueError("Invalid WatchHentai slug.")
        return f"{cls.BASE_URL}/series/{slug}/"

    @classmethod
    def episode_key(cls, series_slug: str, episode_number: int) -> str:
        key = f"hh:{series_slug}:{int(episode_number)}"
        if not cls._KEY_RE.fullmatch(key):
            raise ValueError("Invalid WatchHentai episode identifier.")
        return key

    @classmethod
    def parse_key(cls, key: str) -> tuple[str, int]:
        match = cls._KEY_RE.fullmatch(str(key or "").strip())
        if not match:
            raise ValueError("Use hh:<series-slug>:<episode-number>.")
        return match.group(1), int(match.group(2))

    @staticmethod
    def _data(payload: dict) -> dict:
        if not isinstance(payload, dict) or payload.get("success") is False:
            reason = payload.get("error") if isinstance(payload, dict) else "invalid API response"
            raise ProviderError(f"WatchHentai API error: {reason or 'request failed'}")
        data = payload.get("data", payload)
        if not isinstance(data, dict):
            raise ProviderError("WatchHentai API returned an invalid data object.")
        return data

    async def _json(self, path: str, *, params: dict | None = None) -> dict:
        url = f"{self.API_BASE_URL}/{path.lstrip('/')}"
        timeout = aiohttp.ClientTimeout(total=45, connect=15, sock_read=30)
        headers = {
            "User-Agent": "Mozilla/5.0 (compatible; HanimeSoul/1.0)",
            "Accept": "application/json",
            "Referer": self.BASE_URL + "/",
        }
        try:
            async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
                async with session.get(url, params=params) as response:
                    if response.status >= 500:
                        raise ProviderError(
                            f"WatchHentai API returned HTTP {response.status}; "
                            "the API host is unavailable, so this episode was not retried."
                        )
                    response.raise_for_status()
                    payload = await response.json(content_type=None)
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderError(f"WatchHentai API request failed: {type(exc).__name__}: {exc}") from exc
        return self._data(payload)

    async def search(self, keyword: str, limit: int = 8) -> list[dict]:
        keyword = str(keyword or "").strip()
        if not keyword:
            return []
        data = await self._json("search", params={"q": keyword, "page": 1})
        rows = data.get("items") or []
        results = []
        for row in rows[:max(1, min(int(limit), 30))]:
            if not isinstance(row, dict):
                continue
            url = str(row.get("url") or "").strip()
            try:
                slug = self._slug_from_url(url)
            except ValueError:
                continue
            results.append({
                "title": str(row.get("title") or slug.replace("-", " ")).strip(),
                "slug": slug,
                "url": url,
                "poster": str(row.get("poster") or "").strip(),
            })
        return results

    async def series(self, value: str) -> dict:
        slug = self._slug_from_url(value) if str(value).startswith(("http://", "https://")) else str(value).strip()
        if not self._SLUG_RE.fullmatch(slug):
            raise ValueError("Invalid WatchHentai series slug.")
        data = await self._json(f"series/{slug}")
        rows = data.get("episodes") or []
        episodes = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                number = int(row.get("number"))
                episode_slug = self._slug_from_url(str(row.get("url") or ""))
            except (TypeError, ValueError):
                continue
            episodes.append({
                "number": number,
                "title": str(row.get("title") or f"Episode {number}"),
                "slug": episode_slug,
                "url": str(row.get("url") or ""),
                "thumbnail": str(row.get("thumbnail") or ""),
            })
        episodes.sort(key=lambda item: item["number"])
        if not episodes:
            raise ProviderError(f"WatchHentai returned no episodes for {slug}.")
        return {
            "title": str(data.get("title") or slug.replace("-", " ").title()),
            "slug": slug,
            "url": str(data.get("url") or self._series_url(slug)),
            "poster": str(data.get("poster") or ""),
            "synopsis": str(data.get("synopsis") or ""),
            "genres": [g.get("name", "") if isinstance(g, dict) else str(g) for g in (data.get("genres") or [])],
            "rating": str(data.get("rating") or ""),
            "episodes": episodes,
        }

    async def resolve(self, key: str, selected_path: Path, episode_url: str | None = None) -> dict:
        series_slug, episode_number = self.parse_key(key)
        series = await self.series(series_slug)
        row = next((item for item in series["episodes"] if item["number"] == episode_number), None)
        if row is None:
            raise ProviderError(f"WatchHentai episode {episode_number} was not found in {series_slug}.")
        watch = await self._json(f"watch/{row['slug']}")
        player = watch.get("player") or {}
        sources = player.get("sources") or []
        mp4_sources = [
            item for item in sources
            if isinstance(item, dict)
            and str(item.get("src") or "").startswith("https://")
            and ("mp4" in str(item.get("type") or "video/mp4").lower()
                 or str(item.get("src") or "").lower().split("?", 1)[0].endswith(".mp4"))
        ]
        if not mp4_sources:
            fallback = str(player.get("src") or "")
            if fallback.startswith("https://") and fallback.lower().split("?", 1)[0].endswith(".mp4"):
                mp4_sources = [{"src": fallback, "label": "default", "type": "video/mp4"}]
        if not mp4_sources:
            raise ProviderError(
                f"WatchHentai has no direct MP4 source for episode {episode_number}; "
                "no embed page or webpage URL will be passed to FFmpeg."
            )
        preferred = os.getenv("VIDEO_QUALITY", "720").replace("p", "")
        selected = next(
            (item for item in mp4_sources if str(item.get("label", "")).lower().replace("p", "") == preferred),
            None,
        ) or mp4_sources[0]
        episode = {
            "download_url": str(selected["src"]),
            "referer": str(watch.get("url") or row["url"]),
            "title": str(watch.get("title") or f"{series['title']} - Episode {episode_number}"),
            "thumbnail": str(watch.get("thumbnail") or row.get("thumbnail") or series.get("poster") or ""),
            "series": series,
            "episode_number": episode_number,
            "quality": str(selected.get("label") or "source"),
        }
        fallback = {
            "title": series["title"],
            "synopsis": str(watch.get("synopsis") or series.get("synopsis") or ""),
            "poster": str(watch.get("seriesPoster") or series.get("poster") or ""),
            "thumbnail": episode["thumbnail"],
            "genres": series.get("genres") or [],
            "rating": series.get("rating") or "",
            "episode_label": f"Episode {episode_number}",
            "episode_url": row["url"],
        }
        return {"title": series["title"], "fallback": fallback, "episode": episode}

    async def download(self, episode: dict) -> Path:
        url = str(episode.get("download_url") or "")
        if not url.startswith("https://"):
            raise ProviderError("WatchHentai did not provide a valid HTTPS MP4 URL.")
        output_dir = Path(os.getenv("HANIME_DOWNLOAD_DIR", "/tmp"))
        output_dir.mkdir(parents=True, exist_ok=True)
        target = output_dir / f"watchhentai-{episode['episode_number']}-{asyncio.get_running_loop().time_ns() if hasattr(asyncio.get_running_loop(), 'time_ns') else id(episode)}.mp4"
        timeout = aiohttp.ClientTimeout(total=5400, connect=30, sock_read=120)
        headers = {
            "User-Agent": "Mozilla/5.0 (compatible; HanimeSoul/1.0)",
            "Referer": str(episode.get("referer") or self.BASE_URL + "/"),
            "Accept": "video/mp4,application/octet-stream,*/*",
        }
        try:
            async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
                async with session.get(url, allow_redirects=True) as response:
                    if response.status >= 500:
                        raise ProviderError(
                            f"WatchHentai CDN returned HTTP {response.status}; "
                            "the origin is unavailable. No same-URL retry was attempted."
                        )
                    response.raise_for_status()
                    content_type = response.headers.get("Content-Type", "").lower()
                    if "text/html" in content_type or "application/json" in content_type:
                        raise ProviderError(
                            "WatchHentai CDN returned a webpage/API response instead of video bytes."
                        )
                    first = await response.content.read(32)
                    if not first or first.lstrip().lower().startswith((b"<!doctype", b"<html", b"{")):
                        raise ProviderError("WatchHentai CDN did not return MP4 media bytes.")
                    with target.open("wb") as stream:
                        stream.write(first)
                        async for chunk in response.content.iter_chunked(1024 * 1024):
                            stream.write(chunk)
            if not target.is_file() or target.stat().st_size < 1024:
                raise ProviderError("WatchHentai download produced an empty or incomplete file.")
            return target
        except Exception as exc:
            target.unlink(missing_ok=True)
            if isinstance(exc, ProviderError):
                raise
            raise ProviderError(f"WatchHentai direct MP4 download failed: {type(exc).__name__}: {exc}") from exc

    # Legacy-only helper kept for existing stored IDs/tests; production worker never calls it.
    @classmethod
    def _series_url(cls, value: str) -> str:
        value = str(value or "").strip()
        if value.startswith(("http://", "https://")):
            parsed = urlparse(value)
            if parsed.hostname not in {"hentaihaven.xxx", "www.hentaihaven.xxx"}:
                raise ValueError("Expected a HentaiHaven title URL.")
            match = re.fullmatch(r"/(?:[a-z]{2}/)?watch/([A-Za-z0-9-]+)/?", parsed.path, re.I)
            if not match:
                raise ValueError("Expected a HentaiHaven title URL.")
            slug = match.group(1)
        else:
            slug = value
            if not cls._SLUG_RE.fullmatch(slug):
                raise ValueError("Invalid legacy slug.")
        return f"https://hentaihaven.xxx/watch/{slug}/"

    @classmethod
    def _resolve_sync(cls, key: str, selected_path: Path, episode_url: str | None = None) -> dict:
        # Compatibility regression test only. The live worker uses async WatchHentai API.
        try:
            from aniworld.models import HentaiHavenSeries
            series_slug, episode_number = cls.parse_key(key)
            series = HentaiHavenSeries(
                cls._series_url(series_slug),
                selected_path=str(selected_path),
                selected_language="English Sub",
                selected_provider="HentaiHaven",
            )
            episode = next(
                (item for item in series.episodes if int(item.episode_number) == episode_number),
                None,
            )
            if episode is None:
                raise ProviderError(f"Legacy episode {episode_number} was not found.")
            title = str(episode.series_title or series_slug.replace("-", " ")).strip()
            fallback = {
                "title": title,
                "synopsis": str(episode.description or ""),
                "poster": str(episode.poster_url or ""),
                "genres": list(episode.genres or []),
                "episode_label": f"Episode {episode_number}",
                "episode_url": str(episode.url),
            }
            return {"title": title, "fallback": fallback, "episode": episode}
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderError(f"Legacy resolver test failed: {exc}") from exc
