from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path
from urllib.parse import urlparse


class ProviderError(RuntimeError):
    pass


class AniWorldHentaiHavenProvider:
    """HentaiHaven-only adapter backed by the maintained aniworld Python package.

    Search results are canonical HentaiHaven title pages. Episode objects are
    always selected from the canonical series listing; mirror/episode URLs from
    chat callbacks are never passed back as a series constructor URL.
    """

    BASE_URL = "https://hentaihaven.xxx"
    # Keep the fallback order explicit and deterministic. Hosting environments
    # often retain stale ANIWORLD_* variables from older deployments; setdefault()
    # silently preserved those values and could disable the intended hoster chain.
    # Keep the chain to the best-supported direct stream extractors. A hoster\n    # fallback only helps when the HentaiHaven episode actually lists that hoster.\n    HOSTER_FALLBACK_ORDER = "VOE,Filemoon,Doodstream,MegaKino"
    SUPPORTED_HOSTERS = {
        "VOE", "Filemoon", "Doodstream", "MegaKino", "Gupload",
        "MoflixClick", "Vidara", "Vidmoly", "Vidoza",
    }
    _SLUG_RE = re.compile(r"^[A-Za-z0-9-]{1,120}$")
    _KEY_RE = re.compile(r"^hh:([A-Za-z0-9-]{1,120}):([1-9][0-9]{0,2})$")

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
                raise ValueError("Invalid HentaiHaven slug.")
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

    @staticmethod
    def _models():
        try:
            from aniworld import HentaiHavenSeries
        except ImportError:
            from aniworld.models import HentaiHavenSeries
        return HentaiHavenSeries

    @classmethod
    def _load_series_sync(cls, value: str, selected_path: str | None = None):
        # Set these before importing AniWorld: its config module reads process
        # environment at import time, not when the episode download starts.
        preferred = os.getenv("HENTAIHAVEN_HOSTER", "VOE").strip()
        if preferred not in cls.SUPPORTED_HOSTERS:
            preferred = "VOE"
        # Assign (rather than setdefault) before importing AniWorld because its
        # config is read at import time. This overrides stale Heroku variables.
        os.environ["ANIWORLD_PROVIDER"] = preferred
        os.environ["ANIWORLD_PROVIDER_FALLBACK_ORDER"] = cls.HOSTER_FALLBACK_ORDER
        HentaiHavenSeries = cls._models()
        # HentaiHaven is the catalogue, not the video hoster. Start with the
        # preferred real hoster and let the library try every other available
        # hoster in the configured order for the same episode.
        kwargs = {
            "selected_language": "English Sub",
            "selected_provider": preferred,
        }
        if selected_path:
            kwargs["selected_path"] = selected_path
        try:
            return HentaiHavenSeries(cls._series_url(value), **kwargs)
        except TypeError:
            # Older compatible package versions did not expose all optional
            # constructor arguments. Keep the canonical URL and retry once.
            return HentaiHavenSeries(cls._series_url(value))

    @classmethod
    def _search_sync(cls, keyword: str, limit: int):
        from aniworld.search import query_hentaihaven
        return query_hentaihaven(keyword, limit=limit)

    async def search(self, keyword: str, limit: int = 8) -> list[dict]:
        keyword = str(keyword or "").strip()
        if not keyword:
            return []
        try:
            rows = await asyncio.wait_for(
                asyncio.to_thread(self._search_sync, keyword, max(1, min(int(limit), 30))),
                timeout=60,
            )
        except Exception as exc:
            raise ProviderError(f"HentaiHaven search failed: {type(exc).__name__}: {exc}") from exc
        results = []
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            url = str(row.get("url") or row.get("link") or "").strip()
            try:
                canonical = self._series_url(url)
            except ValueError:
                continue
            slug = urlparse(canonical).path.rstrip("/").split("/")[-1]
            results.append({
                "title": str(row.get("title") or slug.replace("-", " ").title()).strip(),
                "slug": slug,
                "url": canonical,
                "poster": str(row.get("poster") or row.get("poster_url") or "").strip(),
            })
        return results

    @staticmethod
    def _episode_number(episode, index: int) -> int:
        for attr in ("episode_number", "number", "episode"):
            value = getattr(episode, attr, None)
            try:
                number = int(value)
                if number > 0:
                    return number
            except (TypeError, ValueError):
                pass
        return index

    @classmethod
    def _series_payload_sync(cls, slug: str) -> dict:
        series = cls._load_series_sync(slug)
        episodes = []
        for index, episode in enumerate(getattr(series, "episodes", []) or [], 1):
            number = cls._episode_number(episode, index)
            episodes.append({
                "number": number,
                "title": str(getattr(episode, "title_en", None) or getattr(episode, "title", None) or f"Episode {number}"),
            })
        episodes.sort(key=lambda item: item["number"])
        if not episodes:
            raise ProviderError(f"HentaiHaven returned no episodes for {slug}.")
        genres = getattr(series, "genres", []) or []
        return {
            "title": str(getattr(series, "title", None) or slug.replace("-", " ").title()),
            "slug": slug,
            "url": cls._series_url(slug),
            "poster": str(getattr(series, "poster_url", None) or getattr(series, "image_url", None) or ""),
            "synopsis": str(getattr(series, "description", None) or getattr(series, "synopsis", None) or ""),
            "genres": [str(getattr(g, "name", g)) for g in genres],
            "rating": str(getattr(series, "rating", None) or ""),
            "episodes": episodes,
        }

    async def series(self, value: str) -> dict:
        canonical = self._series_url(value)
        slug = urlparse(canonical).path.rstrip("/").split("/")[-1]
        try:
            return await asyncio.wait_for(asyncio.to_thread(self._series_payload_sync, slug), timeout=120)
        except Exception as exc:
            if isinstance(exc, ProviderError):
                raise
            raise ProviderError(f"HentaiHaven series lookup failed for {slug}: {type(exc).__name__}: {exc}") from exc

    @classmethod
    def _resolve_sync(cls, key: str, selected_path: Path, episode_url: str | None = None) -> dict:
        slug, episode_number = cls.parse_key(key)
        series = cls._load_series_sync(slug, str(selected_path))
        rows = list(getattr(series, "episodes", []) or [])
        selected = None
        for index, item in enumerate(rows, 1):
            if cls._episode_number(item, index) == episode_number:
                selected = item
                break
        if selected is None:
            raise ProviderError(f"HentaiHaven episode {episode_number} was not found in {slug}.")
        title = str(getattr(series, "title", None) or slug.replace("-", " ").title())
        genres = getattr(series, "genres", []) or []
        fallback = {
            "title": title,
            "synopsis": str(getattr(series, "description", None) or getattr(series, "synopsis", None) or ""),
            "poster": str(getattr(series, "poster_url", None) or getattr(series, "image_url", None) or ""),
            "thumbnail": str(getattr(selected, "thumbnail_url", None) or getattr(selected, "poster_url", None) or ""),
            "genres": [str(getattr(g, "name", g)) for g in genres],
            "rating": str(getattr(series, "rating", None) or ""),
            "episode_label": f"Episode {episode_number}",
            "episode_url": str(getattr(selected, "url", "") or cls._series_url(slug)),
        }
        return {
            "title": title,
            "fallback": fallback,
            "episode": selected,
            "output_dir": str(selected_path),
            "episode_number": episode_number,
        }

    async def resolve(self, key: str, selected_path: Path, episode_url: str | None = None) -> dict:
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(self._resolve_sync, key, selected_path, episode_url),
                timeout=150,
            )
        except Exception as exc:
            if isinstance(exc, ProviderError):
                raise
            raise ProviderError(f"HentaiHaven source resolution failed for {key}: {type(exc).__name__}: {exc}") from exc

    @staticmethod
    def _download_sync(episode: dict) -> Path:
        model = episode["episode"]
        output_dir = Path(episode["output_dir"])
        output_dir.mkdir(parents=True, exist_ok=True)
        before = {p.resolve() for p in output_dir.rglob("*") if p.is_file()}
        # The maintained HentaiHaven model resolves its available hoster(s) and
        # performs the actual media download. Do not wrap it in same-URL retries.
        result = model.download()
        candidates = []
        if isinstance(result, (str, Path)):
            candidate = Path(result)
            if candidate.is_file():
                candidates.append(candidate)
        for path in output_dir.rglob("*"):
            if path.is_file() and path.resolve() not in before and path.suffix.lower() in {".mp4", ".mkv", ".webm", ".ts"}:
                candidates.append(path)
        if not candidates:
            # Some model versions return the output path or store it on the object.
            for attr in ("download_path", "file_path", "selected_path", "output_path"):
                value = getattr(model, attr, None)
                if value:
                    path = Path(str(value))
                    if path.is_file() and path.suffix.lower() in {".mp4", ".mkv", ".webm", ".ts"}:
                        candidates.append(path)
        if not candidates:
            raise ProviderError(
                "HentaiHaven downloader finished without creating a video file. "
                "Check the selected hoster/source and its availability."
            )
        return max(candidates, key=lambda path: path.stat().st_mtime)

    async def download(self, episode: dict) -> Path:
        try:
            path = await asyncio.wait_for(asyncio.to_thread(self._download_sync, episode), timeout=5400)
            if not path.is_file() or path.stat().st_size < 1024:
                raise ProviderError("HentaiHaven produced an empty or incomplete video file.")
            return path
        except Exception as exc:
            if isinstance(exc, ProviderError):
                raise
            detail = f"{type(exc).__name__}: {exc}"
            lowered = detail.lower()
            if "523" in lowered or "origin is unreachable" in lowered:
                raise ProviderError(
                    "HentaiHaven source mirror returned HTTP 523 (origin unavailable). "
                    "This is an upstream HentaiHaven mirror outage, not a Telegram upload "
                    "failure. The downloader has already made its single configured hoster "
                    "pass; no repeated same-URL retries will be made. Try this episode again "
                    "when HentaiHaven restores the mirror."
                ) from exc
            if "nameresolutionerror" in lowered or "failed to resolve" in lowered:
                raise ProviderError(
                    "HentaiHaven source mirror DNS lookup failed. The selected mirror hostname "
                    "does not resolve from the hosting server; this must be corrected by the "
                    "source site or its mirror routing."
                ) from exc
            raise ProviderError(f"HentaiHaven download failed: {detail}") from exc
