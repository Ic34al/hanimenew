from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
from pathlib import Path
from urllib.parse import quote, urlparse

import aiohttp

from .media import FFmpeg, download_video

LOG = logging.getLogger("hanimenew.hentaihaven")


class HentaiHavenError(RuntimeError):
    """HentaiHaven API or media extraction failure."""


class HentaiHavenProvider:
    """Primary HentaiHaven catalogue and playback provider using its documented REST API."""

    DEFAULT_API_BASE = "https://haven.reyamika.eu.cc/api"
    EPISODE_RE = re.compile(r"(?:-episode|-ep)-?(\d{1,3})(?:-|$)", re.I)

    def __init__(self, api_base: str | None = None):
        base = (api_base or self.DEFAULT_API_BASE).strip().rstrip("/")
        if not base.endswith("/api"):
            base += "/api"
        self.api_base = base
        parsed = urlparse(self.api_base)
        if parsed.scheme not in {"https", "http"} or not parsed.hostname:
            raise ValueError("HENTAIHAVEN_API_BASE must be an absolute HTTP(S) API URL.")
        self.ffmpeg = FFmpeg()

    async def _get(self, path: str, params: dict | None = None):
        timeout = aiohttp.ClientTimeout(total=45, connect=12, sock_read=35)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(
                self.api_base + path,
                params=params,
                headers={"accept": "application/json", "user-agent": "hanimenew-pyrogram-worker/1.1"},
            ) as response:
                if response.status >= 400:
                    detail = (await response.text())[:300]
                    raise HentaiHavenError(
                        f"HentaiHaven API HTTP {response.status} at {path}: {detail}"
                    )
                try:
                    body = await response.json(content_type=None)
                except Exception as exc:
                    raise HentaiHavenError("HentaiHaven API returned invalid JSON.") from exc
        if isinstance(body, dict) and body.get("error"):
            raise HentaiHavenError(str(body["error"]))
        if isinstance(body, dict) and isinstance(body.get("data"), (dict, list)):
            return body["data"]
        return body

    @staticmethod
    def _rows(payload, *keys) -> list[dict]:
        if isinstance(payload, list):
            return [x for x in payload if isinstance(x, dict)]
        if isinstance(payload, dict):
            for key in keys:
                value = payload.get(key)
                if isinstance(value, list):
                    return [x for x in value if isinstance(x, dict)]
        return []

    @staticmethod
    def _normal(value: str) -> str:
        return re.sub(r"[^a-z0-9]+", " ", str(value or "").casefold()).strip()

    @staticmethod
    def _episode_number(slug: str) -> int:
        match = re.search(r"(?:episode|ep)[- _]?(\d{1,3})", slug, re.I)
        if not match:
            raise HentaiHavenError(
                "Cannot determine episode number from selected episode slug; refusing to guess."
            )
        return int(match.group(1))

    @classmethod
    def parse_episode_slug(cls, slug: str) -> tuple[str, int]:
        clean = str(slug or "").strip().strip("/")
        match = cls.EPISODE_RE.search(clean)
        if not match:
            raise HentaiHavenError("Cannot extract an exact episode number from the selected slug.")
        title_slug = clean[:match.start()].strip("-")
        title = re.sub(r"[-_]+", " ", title_slug).strip()
        # Single-word series titles (for example "Overflow") are valid.
        if not title:
            raise HentaiHavenError("Cannot derive a series title from the selected episode slug.")
        return title, int(match.group(1))

    async def search(self, query: str, limit: int = 8) -> list[dict]:
        payload = await self._get("/search", {"q": query, "page": 1, "pages": 5})
        rows = self._rows(payload, "items", "results", "anime", "titles")
        results, seen = [], set()
        for row in rows:
            slug = str(row.get("slug") or "").strip()
            title = str(row.get("title") or row.get("name") or "").strip()
            if not slug or not title or slug in seen:
                continue
            if not re.fullmatch(r"[A-Za-z0-9-]{1,180}", slug):
                continue
            seen.add(slug)
            results.append({"slug": slug, "title": title})
            if len(results) >= max(1, min(int(limit), 20)):
                break
        return results

    async def series(self, slug: str) -> dict:
        slug = str(slug or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9-]{1,180}", slug):
            raise HentaiHavenError("Invalid HentaiHaven series slug.")
        detail = await self._get("/anime/" + quote(slug, safe=""))
        if not isinstance(detail, dict):
            raise HentaiHavenError("HentaiHaven returned invalid series metadata.")
        raw_episodes = detail.get("episodes") if isinstance(detail.get("episodes"), list) else None
        if raw_episodes is None:
            payload = await self._get("/anime/" + quote(slug, safe="") + "/episodes")
            raw_episodes = self._rows(payload, "episodes", "items")
        episodes = []
        for index, item in enumerate(raw_episodes, 1):
            if not isinstance(item, dict):
                continue
            number = self._episode_item_number(item) or index
            episodes.append({
                "number": number,
                "title": str(item.get("title") or item.get("name") or f"Episode {number}"),
                "slug": f"{slug}-episode-{number}",
            })
        episodes.sort(key=lambda x: x["number"])
        return {
            "slug": slug,
            "title": str(detail.get("title") or slug.replace("-", " ").title()),
            "poster": str(detail.get("posterUrl") or detail.get("poster") or ""),
            "synopsis": str(detail.get("description") or detail.get("synopsis") or ""),
            "genres": detail.get("genres") if isinstance(detail.get("genres"), list) else [],
            "episodes": episodes,
        }

    @staticmethod
    def episode_key(episode_slug: str) -> str:
        return "watchhentai:" + str(episode_slug).strip()

    @staticmethod
    def _episode_item_number(item: dict) -> int:
        for field in ("number", "episodeNumber", "episode", "ep"):
            try:
                number = int(item.get(field))
                if number > 0:
                    return number
            except (TypeError, ValueError):
                pass
        text = " ".join(str(item.get(k) or "") for k in ("title", "name", "slug"))
        match = re.search(r"(?:episode|ep)[\s_-]*(\d{1,3})", text, re.I)
        return int(match.group(1)) if match else 0

    async def _find_series(self, title: str) -> dict:
        # Always search the clean series title, never the complete episode slug.
        payload = await self._get("/search", {"q": title, "page": 1, "pages": 5})
        rows = self._rows(payload, "items", "results", "anime", "titles")
        if not rows:
            raise HentaiHavenError(f"No HentaiHaven search results for {title!r}.")
        wanted = self._normal(title)
        ranked = []
        for row in rows:
            candidate = str(row.get("title") or row.get("name") or "")
            slug = str(row.get("slug") or "").strip()
            if not slug:
                continue
            normalized = self._normal(candidate)
            if normalized == wanted:
                score = 100
            else:
                a, b = set(wanted.split()), set(normalized.split())
                score = int(100 * len(a & b) / max(1, len(a | b)))
            ranked.append((score, row))
        if not ranked:
            raise HentaiHavenError("HentaiHaven search returned no usable series slugs.")
        ranked.sort(key=lambda item: item[0], reverse=True)
        if ranked[0][0] < 55:
            raise HentaiHavenError(
                "HentaiHaven search results did not confidently match the requested series title."
            )
        if len(ranked) > 1 and ranked[0][0] == ranked[1][0]:
            raise HentaiHavenError("HentaiHaven returned ambiguous series matches; refusing the wrong series.")
        return ranked[0][1]

    @staticmethod
    def _stream_sources(payload, preferred_quality: str) -> list[dict]:
        streams = HentaiHavenProvider._rows(payload, "streams")
        found = []
        for stream in streams:
            base_headers = stream.get("headers") if isinstance(stream.get("headers"), dict) else {}
            variants = stream.get("variants") if isinstance(stream.get("variants"), list) else []
            if variants:
                for variant in variants:
                    if not isinstance(variant, dict):
                        continue
                    url = str(variant.get("url") or variant.get("src") or "").strip()
                    if not url:
                        continue
                    headers = dict(base_headers)
                    if isinstance(variant.get("headers"), dict):
                        headers.update(variant["headers"])
                    quality = variant.get("height") or variant.get("quality") or variant.get("label") or ""
                    found.append({"url": url, "headers": headers, "label": str(quality)})
            else:
                url = str(stream.get("url") or stream.get("src") or "").strip()
                if url:
                    found.append({
                        "url": url,
                        "headers": base_headers,
                        "label": str(stream.get("height") or stream.get("quality") or ""),
                    })
        try:
            target = int(preferred_quality)
        except (TypeError, ValueError):
            target = 720
        def height(item):
            match = re.search(r"(\d{3,4})", str(item.get("label") or ""))
            return int(match.group(1)) if match else 0
        found.sort(key=lambda x: (
            0 if height(x) == target else
            1 if 0 < height(x) < target else
            2 if height(x) > target else 3,
            abs(height(x) - target) if height(x) else 9999,
        ))
        return found

    async def resolve_episode(self, episode_slug: str, output_dir: Path) -> dict:
        series_title, episode_number = self.parse_episode_slug(episode_slug)
        series = await self._find_series(series_title)
        series_slug = str(series.get("slug") or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9-]{1,180}", series_slug):
            raise HentaiHavenError("HentaiHaven returned an invalid series slug.")
        episode_payload = await self._get(
            "/anime/" + quote(series_slug, safe="") + "/episodes"
        )
        episodes = self._rows(episode_payload, "episodes", "items")
        selected = next((
            item for item in episodes
            if int(item.get("number") or item.get("episode") or 0) == episode_number
        ), None)
        if not selected:
            raise HentaiHavenError(
                f"HentaiHaven series {series_slug!r} has no episode {episode_number}."
            )
        stream_payload = await self._get(
            "/anime/" + quote(series_slug, safe="") + "/episodes/"
            + str(episode_number) + "/stream"
        )
        sources = self._stream_sources(stream_payload, os.getenv("VIDEO_QUALITY", "720"))
        if not sources:
            raise HentaiHavenError("HentaiHaven stream API returned no usable media URLs.")
        detail = await self._get("/anime/" + quote(series_slug, safe=""))
        detail = detail if isinstance(detail, dict) else {}
        output_dir.mkdir(parents=True, exist_ok=True)
        return {
            "title": str(detail.get("title") or series.get("title") or series_title),
            "episode_slug": episode_slug,
            "episode_number": episode_number,
            "fallback": {
                "poster": str(detail.get("posterUrl") or detail.get("poster") or series.get("posterUrl") or ""),
                "thumbnail": str(selected.get("thumbnail") or ""),
                "synopsis": str(detail.get("description") or detail.get("synopsis") or ""),
                "genres": detail.get("genres") if isinstance(detail.get("genres"), list) else [],
                "rating": str(detail.get("rating") or ""),
                "episode_label": str(selected.get("title") or f"Episode {episode_number}"),
                "episode_slug": episode_slug,
                "media_source": "HentaiHaven",
            },
            "output_dir": str(output_dir),
            "sources": sources,
        }

    async def download_resolved(self, resolved: dict) -> Path:
        output_dir = Path(resolved["output_dir"])
        failures = []
        for index, source in enumerate(resolved.get("sources") or [], 1):
            parsed = urlparse(source["url"])
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                continue
            attempt_dir = output_dir / f"hentaihaven-source-{index}"
            shutil.rmtree(attempt_dir, ignore_errors=True)
            attempt_dir.mkdir(parents=True, exist_ok=True)
            try:
                path = await asyncio.wait_for(
                    download_video(
                        source["url"], str(attempt_dir),
                        headers={
                            "User-Agent": "Mozilla/5.0",
                            "Accept": "*/*",
                            **source.get("headers", {}),
                        },
                        referer="https://hentaihaven.com/",
                    ),
                    timeout=3600,
                )
                await self.ffmpeg.validate_episode_file(path)
                episode_number = int(resolved.get("episode_number") or 0)
                if episode_number < 1:
                    raise HentaiHavenError("Resolved HentaiHaven episode number is missing or invalid.")
                LOG.info(
                    "HentaiHaven supplied episode %s at %s bytes",
                    episode_number, path.stat().st_size,
                )
                return path
            except Exception as exc:
                failures.append(f"{parsed.hostname}: {type(exc).__name__}: {exc}")
                LOG.warning("HentaiHaven media candidate failed: %s", failures[-1])
        raise HentaiHavenError(
            "All HentaiHaven media candidates failed validation/download: "
            + "; ".join(failures[-5:])
        )

    async def download_episode(self, series_title: str, episode_slug: str, output_dir: Path) -> Path:
        resolved = await self.resolve_episode(episode_slug, output_dir)
        return await self.download_resolved(resolved)
