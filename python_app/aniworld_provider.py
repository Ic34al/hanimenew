from __future__ import annotations

import asyncio
import re
from pathlib import Path
from urllib.parse import urlparse

from .ffmpeg_runtime import ensure_ffmpeg


class ProviderError(RuntimeError):
    pass


class AniWorldHentaiHavenProvider:
    """Single-source adapter for the HentaiHaven backend in AniWorld Downloader."""

    BASE_URL = "https://hentaihaven.xxx"
    _SLUG_RE = re.compile(r"^[A-Za-z0-9-]{1,80}$")
    _KEY_RE = re.compile(r"^hh:([A-Za-z0-9-]{1,80}):([1-9][0-9]{0,2})$")

    @classmethod
    def _slug_from_url(cls, value: str) -> str:
        parsed = urlparse(str(value or "").strip())
        if parsed.scheme not in {"http", "https"} or parsed.hostname not in {
            "hentaihaven.xxx", "www.hentaihaven.xxx"
        }:
            raise ValueError("Expected a HentaiHaven title URL.")
        match = re.fullmatch(
            r"/(?:[a-z]{2}/)?watch/([A-Za-z0-9-]+)/?",
            parsed.path,
            re.IGNORECASE,
        )
        if not match:
            raise ValueError("Expected a HentaiHaven title URL, not an episode or embed URL.")
        return match.group(1)

    @classmethod
    def _series_url(cls, value: str) -> str:
        value = str(value or "").strip()
        if value.startswith(("http://", "https://")):
            slug = cls._slug_from_url(value)
        else:
            slug = value
            if not cls._SLUG_RE.fullmatch(slug):
                raise ValueError("Invalid HentaiHaven title slug.")
        return f"{cls.BASE_URL}/watch/{slug}/"

    @classmethod
    def episode_key(cls, series_slug: str, episode_number: int) -> str:
        key = f"hh:{series_slug}:{int(episode_number)}"
        if not cls._KEY_RE.fullmatch(key):
            raise ValueError("Invalid HentaiHaven episode identifier.")
        return key

    @classmethod
    def parse_key(cls, key: str) -> tuple[str, int]:
        match = cls._KEY_RE.fullmatch(str(key or "").strip())
        if not match:
            raise ValueError("Use hh:<series-slug>:<episode-number>.")
        return match.group(1), int(match.group(2))

    async def search(self, keyword: str, limit: int = 8) -> list[dict]:
        keyword = str(keyword or "").strip()
        if not keyword:
            return []
        return await asyncio.to_thread(self._search_sync, keyword, limit)

    @staticmethod
    def _search_sync(keyword: str, limit: int) -> list[dict]:
        try:
            from aniworld.search import query_hentaihaven

            rows = query_hentaihaven(keyword, limit=max(1, min(int(limit), 30)))
        except Exception as exc:
            raise ProviderError(f"AniWorld HentaiHaven search failed: {exc}") from exc

        results = []
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            url = str(row.get("url") or row.get("link") or "").strip()
            try:
                slug = AniWorldHentaiHavenProvider._slug_from_url(url)
            except ValueError:
                continue
            title = str(row.get("title") or slug.replace("-", " ")).strip()
            results.append({
                "title": title,
                "slug": slug,
                "url": url,
                "poster": str(row.get("poster") or row.get("poster_url") or "").strip(),
            })
        return results

    async def series(self, value: str) -> dict:
        return await asyncio.to_thread(self._series_sync, value)

    @classmethod
    def _series_sync(cls, value: str) -> dict:
        try:
            from aniworld.models import HentaiHavenSeries

            url = cls._series_url(value)
            slug = cls._slug_from_url(url)
            series = HentaiHavenSeries(url)
            episodes = list(series.episodes)
            if not episodes:
                raise ProviderError("AniWorld Downloader found no HentaiHaven episodes.")

            rows = []
            for episode in episodes:
                number = int(episode.episode_number)
                rows.append({
                    "number": number,
                    "title": f"Episode {number}",
                    "slug": f"episode-{number}",
                    "url": str(episode.url),
                })
            rows.sort(key=lambda item: item["number"])
            return {
                "title": slug.replace("-", " ").title(),
                "slug": slug,
                "url": url,
                "episodes": rows,
            }
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderError(f"AniWorld HentaiHaven series lookup failed: {exc}") from exc

    async def resolve(
        self, key: str, selected_path: Path, episode_url: str | None = None
    ) -> dict:
        return await asyncio.to_thread(
            self._resolve_sync, key, selected_path, episode_url
        )

    @classmethod
    def _resolve_sync(
        cls, key: str, selected_path: Path, episode_url: str | None = None
    ) -> dict:
        try:
            from aniworld.models import HentaiHavenEpisode, HentaiHavenSeries

            series_slug, episode_number = cls.parse_key(key)
            if episode_url:
                # Bulk search already returned the canonical episode URL. Build the
                # standalone episode model directly instead of scraping the whole
                # series page again for every episode (and again on every retry).
                episode = HentaiHavenEpisode(
                    str(episode_url),
                    selected_path=str(selected_path),
                    selected_language="English Sub",
                    selected_provider="HentaiHaven",
                )
                if int(episode.episode_number) != episode_number:
                    raise ProviderError(
                        f"Episode URL number {episode.episode_number} does not match requested episode {episode_number}."
                    )
            else:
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
                    raise ProviderError(f"HentaiHaven episode {episode_number} was not found.")

            # Resolve the source before starting a download so unavailable player
            # pages fail clearly. The upstream model refreshes expired URLs itself.
            stream_url = str(episode.stream_url or "")
            parsed = urlparse(stream_url)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise ProviderError("HentaiHaven did not return a usable video stream.")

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
            raise ProviderError(f"AniWorld HentaiHaven source resolution failed: {exc}") from exc

    async def download(self, episode) -> Path:
        def run_download() -> Path:
            try:
                ensure_ffmpeg()
                # Use AniWorld Downloader's own downloader: it handles HentaiHaven's
                # HLS stream, separate audio rendition, retries and optional English
                # WebVTT subtitle muxing.
                episode.download()
                path = Path(episode._episode_path)
            except Exception as exc:
                raise ProviderError(f"AniWorld HentaiHaven download failed: {exc}") from exc
            if not path.is_file() or path.stat().st_size < 1024:
                raise ProviderError("AniWorld Downloader finished without a valid video file.")
            return path

        return await asyncio.to_thread(run_download)
