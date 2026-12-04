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
        HentaiHavenSeries = cls._models()
        # HentaiHaven is the catalogue and media source. Its player page can
        # expose an HTML indexableSource, while playable HLS/MP4 URLs come from
        # HentaiHaven's /api/stream endpoint. Generic AniWorld hoster settings
        # (VOE/Filemoon/etc.) do not apply to this direct stream model.
        kwargs = {
            "selected_language": "English Sub",
            "selected_provider": "HentaiHaven",
        }
        if selected_path:
            kwargs["selected_path"] = selected_path
        return HentaiHavenSeries(cls._series_url(value), **kwargs)

    @staticmethod
    def _is_html_page_url(value: str) -> bool:
        parsed = urlparse(str(value or "").strip())
        return parsed.path.lower().endswith((".html", ".htm"))

    @classmethod
    def _stream_candidates(cls, episode_model) -> list[str]:
        """Resolve playable HentaiHaven media URLs, not HTML player/mirror pages."""
        from aniworld.models.hentaihaven.episode import STREAM_API
        from aniworld.models.hentai_tv.http import post_response

        player = getattr(episode_model, "_player", {}) or {}
        candidates: list[str] = []

        def add(value):
            url = str(value or "").strip()
            parsed = urlparse(url)
            if (
                parsed.scheme in {"http", "https"}
                and parsed.netloc
                and not cls._is_html_page_url(url)
                and url not in candidates
            ):
                candidates.append(url)

        # Keep indexableSource only when it looks like actual media. The failing
        # pages seen in production expose /theme/hnt/.../f_000.html, an HTML
        # page rather than the HLS/MP4 video URL.
        add(player.get("indexableSource"))

        api_error = None
        slug = str(player.get("slug") or "").strip()
        if slug:
            try:
                response = post_response(
                    STREAM_API,
                    json={
                        "slug": slug,
                        "permalink": player.get("permalink", ""),
                        "poster": player.get("poster", ""),
                    },
                )
                payload = response.json()
                data = payload.get("data") or {}
                # Preserve primary and fallback API order while skipping HTML
                # pages and duplicate URLs.
                for field in ("sources", "fallbackSources"):
                    for row in data.get(field) or []:
                        add(row.get("src") if isinstance(row, dict) else row)
            except Exception as exc:
                api_error = f"{type(exc).__name__}: {exc}"

        if not candidates:
            detail = f" Stream API error: {api_error}" if api_error else ""
            if cls._is_html_page_url(player.get("indexableSource", "")):
                raise ProviderError(
                    "HentaiHaven exposed an HTML indexableSource instead of a video stream, "
                    "and its stream API returned no direct media URL." + detail
                )
            raise ProviderError(
                "HentaiHaven did not return a usable direct HLS/MP4 source." + detail
            )
        return candidates

    @classmethod
    def _probe_media_url(cls, url: str) -> str:
        """Follow redirects and reject HTML mirrors before handing a URL to FFmpeg."""
        from aniworld.models.hentai_tv.http import get_response

        response = None
        try:
            response = get_response(
                url,
                stream=True,
                allow_redirects=True,
                headers={"Range": "bytes=0-4095"},
            )
            final_url = str(getattr(response, "url", "") or url)
            headers = getattr(response, "headers", {}) or {}
            content_type = str(headers.get("Content-Type", "")).split(";", 1)[0].strip().lower()
            final_path = urlparse(final_url).path.lower()

            iterator = getattr(response, "iter_content", None)
            if callable(iterator):
                sample = next((chunk for chunk in iterator(chunk_size=4096) if chunk), b"")
            else:
                sample = bytes(getattr(response, "content", b"") or b"")[:4096]

            sniff = sample.lstrip().lower()
            is_html = (
                final_path.endswith((".html", ".htm"))
                or content_type in {"text/html", "application/xhtml+xml"}
                or sniff.startswith((b"<!doctype html", b"<html", b"<head", b"<body"))
            )
            if is_html:
                raise ProviderError(
                    f"source redirected to an HTML page ({urlparse(final_url).hostname or final_url})"
                )

            is_hls = (
                content_type in {
                    "application/vnd.apple.mpegurl",
                    "application/x-mpegurl",
                    "audio/mpegurl",
                    "audio/x-mpegurl",
                }
                or sniff.startswith(b"#extm3u")
            )
            is_video = (
                content_type.startswith("video/")
                or sample[4:8] == b"ftyp"
                or sample.startswith(b"\x1a\x45\xdf\xa3")
                or final_path.endswith((".mp4", ".mkv", ".webm", ".ts", ".mov"))
            )
            if not (is_hls or is_video):
                raise ProviderError(
                    f"source did not identify itself as HLS or video "
                    f"(Content-Type={content_type or 'missing'}, final_host={urlparse(final_url).hostname or 'unknown'})"
                )
            return final_url
        finally:
            if response is not None:
                close = getattr(response, "close", None)
                if callable(close):
                    close()

    @staticmethod
    def _enable_single_attempt_download():
        """Let our source-list fallback try each HentaiHaven URL once."""
        from aniworld.models.common import common as common_download

        current = getattr(common_download, "SINGLE_ATTEMPT_PROVIDERS", frozenset())
        common_download.SINGLE_ATTEMPT_PROVIDERS = frozenset(
            set(current) | {"HentaiHaven"}
        )
        return common_download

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

    @classmethod
    def _download_sync(cls, episode: dict) -> Path:
        model = episode["episode"]
        output_dir = Path(episode["output_dir"])
        output_dir.mkdir(parents=True, exist_ok=True)
        before = {p.resolve() for p in output_dir.rglob("*") if p.is_file()}
        stream_candidates = cls._stream_candidates(model)
        common_download = cls._enable_single_attempt_download()
        failures = []
        validated_candidates = []

        for candidate_url in stream_candidates:
            try:
                validated_url = cls._probe_media_url(candidate_url)
                if validated_url not in validated_candidates:
                    validated_candidates.append(validated_url)
            except Exception as exc:
                host = urlparse(candidate_url).hostname or "unknown host"
                failures.append(f"{host} preflight: {type(exc).__name__}: {exc}")

        if not validated_candidates:
            detail = "; ".join(failures[-4:])
            raise ProviderError(
                f"HentaiHaven returned {len(stream_candidates)} source URL(s), but none "
                f"resolved to playable HLS/video media. HTML mirror pages are rejected. {detail}"
            )

        for stream_url in validated_candidates:
            try:
                # HentaiHavenEpisode.stream_url is a cached_property. Keep the
                # selected API URL when AniWorld resets provider-resolution
                # caches; otherwise it silently reverts to indexableSource.
                model.__dict__["stream_url"] = stream_url
                model._clear_stream_url_cache = lambda: None
                model.download()

                output_path = Path(model._episode_path)
                if output_path.is_file() and output_path.stat().st_size >= 1024:
                    return output_path

                created = [
                    path for path in output_dir.rglob("*")
                    if path.is_file()
                    and path.resolve() not in before
                    and path.suffix.lower() in {".mp4", ".mkv", ".webm", ".ts"}
                    and path.stat().st_size >= 1024
                ]
                if created:
                    return max(created, key=lambda path: path.stat().st_mtime)
                raise ProviderError(
                    "HentaiHaven downloader returned without creating a video file."
                )
            except Exception as exc:
                host = urlparse(stream_url).hostname or "unknown host"
                failures.append(f"{host}: {type(exc).__name__}: {exc}")
                # The upstream common downloader cleans partial files on error;
                # call its cleanup defensively before trying the next API URL.
                try:
                    common_download._cleanup_episode_download(model)
                    common_download._remove_episode_dirs(model)
                except Exception:
                    pass

        detail = "; ".join(failures[-4:])
        raise ProviderError(
            f"All {len(validated_candidates)} validated HentaiHaven media URL(s) failed "
            f"after preflight. No URL was repeated. {detail}"
        )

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
