from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path
from urllib.parse import urlparse

LOG = logging.getLogger("hanimenew.hentaihaven")


class HentaiHavenError(RuntimeError):
    """HentaiHaven catalogue or media download failure."""


class HentaiHavenProvider:
    """HentaiHaven adapter using AniWorld Downloader's native episode resolver.

    The native downloader handles the provider's player pages, HLS playlists,
    separate audio renditions and segment assembly. Do not download a player
    page URL as if it were an MP4.
    """

    BASE_URL = "https://hentaihaven.xxx"
    SLUG_RE = re.compile(r"^[A-Za-z0-9-]{1,180}$")

    def __init__(self, api_base: str | None = None):
        # Keep the constructor compatible with the existing Settings object.
        self.api_base = api_base or self.BASE_URL
        from .media import FFmpeg
        self.ffmpeg = FFmpeg()

    @staticmethod
    def _models():
        try:
            from aniworld.models import HentaiHavenSeries
            from aniworld.search import query_hentaihaven
        except Exception as exc:
            raise HentaiHavenError(
                "AniWorld Downloader 5.7.0 is unavailable; install the pinned requirements."
            ) from exc
        return HentaiHavenSeries, query_hentaihaven

    @classmethod
    def normalize_series_slug(cls, value: str) -> str:
        """Accept a raw HentaiHaven slug or its canonical /watch/<slug>/ URL."""
        raw = str(value or "").strip()
        if not raw:
            raise HentaiHavenError("HentaiHaven series slug is empty.")
        if "://" in raw:
            parsed = urlparse(raw)
            if parsed.scheme not in {"http", "https"} or parsed.hostname not in {
                "hentaihaven.xxx", "www.hentaihaven.xxx"
            }:
                raise HentaiHavenError("Series URL is not hosted by HentaiHaven.")
            match = re.fullmatch(r"/(?:[a-z]{2}/)?watch/([A-Za-z0-9-]+)/?", parsed.path, re.I)
            if not match:
                raise HentaiHavenError(f"Unsupported HentaiHaven series URL path: {parsed.path!r}")
            raw = match.group(1)
        else:
            raw = raw.strip("/")
            if raw.startswith("watch/"):
                raw = raw[6:].strip("/")
            if "/" in raw:
                raise HentaiHavenError(f"Invalid HentaiHaven series slug: {raw!r}")
        if not cls.SLUG_RE.fullmatch(raw):
            raise HentaiHavenError(f"Invalid HentaiHaven series slug: {raw!r}")
        return raw

    @classmethod
    def _series_url(cls, slug: str) -> str:
        slug = cls.normalize_series_slug(slug)
        return f"{cls.BASE_URL}/watch/{slug}/"

    @classmethod
    def _slug_from_url(cls, value: str) -> str:
        parsed = urlparse(str(value or "").strip())
        if parsed.scheme not in {"http", "https"} or parsed.hostname not in {
            "hentaihaven.xxx", "www.hentaihaven.xxx"
        }:
            raise HentaiHavenError("Search returned a non-HentaiHaven title URL.")
        match = re.fullmatch(r"/(?:[a-z]{2}/)?watch/([A-Za-z0-9-]+)/?", parsed.path, re.I)
        if not match:
            raise HentaiHavenError("Search returned an invalid HentaiHaven title URL.")
        return match.group(1)

    @classmethod
    def parse_episode_slug(cls, slug: str) -> tuple[str, int]:
        clean = str(slug or "").strip().strip("/")
        match = re.search(r"-episode-(\d{1,3})(?:-[A-Za-z0-9-]+)?$", clean, re.I)
        if not match:
            raise HentaiHavenError("Cannot extract an exact episode number from the selected slug.")
        series_slug = clean[:match.start()].strip("-")
        if not series_slug:
            raise HentaiHavenError("Cannot derive a series title from the selected episode slug.")
        return series_slug.replace("-", " "), int(match.group(1))

    async def search(self, query: str, limit: int = 8) -> list[dict]:
        query = str(query or "").strip()
        if not query:
            return []
        _, query_hentaihaven = self._models()
        def run():
            rows = query_hentaihaven(query, limit=max(1, min(int(limit), 20)))
            results, seen = [], set()
            for row in rows or []:
                if not isinstance(row, dict):
                    continue
                try:
                    slug = self._slug_from_url(row.get("url") or row.get("link") or "")
                except HentaiHavenError:
                    continue
                if slug in seen:
                    continue
                seen.add(slug)
                title = str(row.get("title") or slug.replace("-", " ").title()).strip()
                results.append({
                    "slug": slug,
                    "title": title,
                    "poster": str(row.get("poster") or row.get("poster_url") or ""),
                })
            # Exact title matches must outrank related titles. Without this,
            # searching "Overflow" can put "Overflow Hentai" (one episode)
            # ahead of the exact "Overflow" series (eight episodes).
            normalized_query = " ".join(query.casefold().split())
            def relevance(item):
                normalized_title = " ".join(item["title"].casefold().split())
                if normalized_title == normalized_query:
                    return (0, len(normalized_title))
                if normalized_title.startswith(normalized_query + " "):
                    return (1, len(normalized_title))
                if normalized_query in normalized_title:
                    return (2, len(normalized_title))
                return (3, len(normalized_title))
            results.sort(key=relevance)
            return results
        try:
            return await asyncio.wait_for(asyncio.to_thread(run), timeout=45)
        except asyncio.TimeoutError as exc:
            raise HentaiHavenError("HentaiHaven catalogue search timed out.") from exc
        except HentaiHavenError:
            raise
        except Exception as exc:
            raise HentaiHavenError(f"HentaiHaven search failed: {type(exc).__name__}: {exc}") from exc

    async def series(self, slug: str) -> dict:
        HentaiHavenSeries, _ = self._models()
        def run():
            series = HentaiHavenSeries(self._series_url(slug))
            rows = []
            for episode in list(series.episodes or []):
                number = int(episode.episode_number)
                if number > 0:
                    rows.append({
                        "number": number,
                        "title": f"Episode {number}",
                        "slug": f"{slug}-episode-{number}",
                    })
            rows.sort(key=lambda item: item["number"])
            return {
                "slug": slug,
                "title": str(slug).replace("-", " ").title(),
                "episodes": rows,
            }
        try:
            return await asyncio.wait_for(asyncio.to_thread(run), timeout=90)
        except asyncio.TimeoutError as exc:
            raise HentaiHavenError("HentaiHaven episode listing timed out.") from exc
        except HentaiHavenError:
            raise
        except Exception as exc:
            raise HentaiHavenError(f"HentaiHaven series lookup failed: {type(exc).__name__}: {exc}") from exc

    @staticmethod
    def episode_key(episode_slug: str) -> str:
        slug = str(episode_slug or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9-]{1,180}", slug):
            raise HentaiHavenError("Invalid HentaiHaven episode slug.")
        return "watchhentai:" + slug

    async def resolve_episode(
        self, episode_slug: str, output_dir: Path, series_slug_hint: str | None = None
    ) -> dict:
        parsed_series_slug, episode_number = self.parse_episode_slug(episode_slug)
        # Search/callback selection already carries the canonical series slug.
        # Prefer it over re-deriving a title from a generated episode key.
        series_slug = self.normalize_series_slug(series_slug_hint or parsed_series_slug)
        HentaiHavenSeries, _ = self._models()
        def run():
            episode_dir = output_dir / "aniworld-download"
            series = HentaiHavenSeries(
                self._series_url(series_slug),
                selected_path=str(episode_dir),
                selected_language="English Sub",
                selected_provider="HentaiHaven",
            )
            episode = next(
                (item for item in series.episodes if int(item.episode_number) == episode_number),
                None,
            )
            if episode is None:
                raise HentaiHavenError(
                    f"HentaiHaven series {series_slug!r} has no episode {episode_number}."
                )
            stream_url = str(getattr(episode, "stream_url", "") or "")
            parsed = urlparse(stream_url)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                raise HentaiHavenError("HentaiHaven did not expose a playable episode stream.")
            title = str(
                getattr(episode, "series_title", "")
                or series_slug.replace("-", " ").title()
            )
            fallback = {
                "poster": str(getattr(episode, "poster_url", "") or ""),
                "synopsis": str(getattr(episode, "description", "") or ""),
                "genres": list(getattr(episode, "genres", []) or []),
                "episode_label": f"Episode {episode_number}",
                "media_source": "HentaiHaven",
            }
            return {
                "title": title,
                "episode_slug": episode_slug,
                "episode_number": episode_number,
                "fallback": fallback,
                "episode": episode,
            }
        try:
            return await asyncio.wait_for(asyncio.to_thread(run), timeout=180)
        except asyncio.TimeoutError as exc:
            raise HentaiHavenError("HentaiHaven stream resolution timed out.") from exc
        except HentaiHavenError:
            raise
        except Exception as exc:
            raise HentaiHavenError(f"HentaiHaven stream resolution failed: {type(exc).__name__}: {exc}") from exc

    async def download_resolved(self, resolved: dict) -> Path:
        """Assemble the actual HentaiHaven HLS video/audio segments.

        HentaiHaven's stream_url is an HLS playlist, not an MP4 file. Never
        pass that playlist to the direct-file downloader: doing so can save a
        tiny .m3u8 response and mistakenly treat it as an episode.
        """
        episode = resolved.get("episode")
        if episode is None:
            raise HentaiHavenError("Resolved HentaiHaven episode is missing.")

        def run():
            import ffmpeg
            import certifi
            import niquests
            from aniworld.models.common import hls

            stream_url = str(episode.stream_url)
            headers = {
                "User-Agent": "Mozilla/5.0",
                "Referer": "https://hentaihaven.xxx/",
                "Origin": "https://hentaihaven.xxx",
            }
            # The library's default HLS worker sessions use the platform DNS
            # resolver. Use its existing Cloudflare DoH session factory for
            # every HLS worker thread, including segment requests.
            original_session_factory = hls._session

            def doh_session():
                session = getattr(hls._thread_local, "session", None)
                if session is None:
                    session = niquests.Session(
                        resolver=["doh+cloudflare://"],
                        disable_http3=True,
                        multiplexed=False,
                        headers=hls._default_headers(headers),
                    )
                    session.verify = certifi.where()
                    hls._thread_local.session = session
                return session

            hls._session = doh_session
            temp_prefix = Path(episode.selected_path) / "hentaihaven-hls"
            temp_prefix.parent.mkdir(parents=True, exist_ok=True)
            output = temp_prefix.parent / f"episode-{resolved['episode_number']}.mkv"
            try:
                parts = hls.download_hls_parallel(
                    stream_url,
                    temp_prefix,
                    headers=headers,
                    preferred_audio_lang="eng",
                    label=f"HentaiHaven Episode {resolved['episode_number']}",
                )
                if not parts:
                    raise HentaiHavenError("HentaiHaven HLS downloader returned no media segments.")
                if len(parts) >= 2:
                    node = ffmpeg.output(
                        ffmpeg.input(str(parts[0])).video,
                        ffmpeg.input(str(parts[1])).audio,
                        str(output),
                        vcodec="copy",
                        acodec="copy",
                        **{"metadata:s:a:0": "language=eng"},
                    )
                else:
                    node = ffmpeg.input(str(parts[0])).output(
                        str(output), map="0", c="copy"
                    )
                node.overwrite_output().run(
                    cmd=self.ffmpeg.binary or "ffmpeg",
                    capture_stdout=True,
                    capture_stderr=True,
                )
                if not output.is_file() or output.stat().st_size < 256 * 1024:
                    size = output.stat().st_size if output.is_file() else 0
                    raise HentaiHavenError(
                        f"HentaiHaven HLS assembly produced only {size} bytes; refusing to upload."
                    )
                return output
            except HentaiHavenError:
                raise
            except Exception as exc:
                detail = str(exc)
                if "NameResolutionError" in detail or "Failed to resolve" in detail:
                    raise HentaiHavenError(
                        "HentaiHaven media CDN DNS lookup failed even with DNS-over-HTTPS. "
                        "The selected CDN hostname is currently unresolvable; no valid video "
                        "was assembled, so the bot correctly stopped instead of uploading a playlist."
                    ) from exc
                raise HentaiHavenError(
                    f"HentaiHaven HLS download/assembly failed: {type(exc).__name__}: {detail[:500]}"
                ) from exc
            finally:
                hls._session = original_session_factory
                try:
                    hls.cleanup_temp_files(temp_prefix)
                except Exception:
                    LOG.warning("Could not clean HentaiHaven HLS temporary segments")

        try:
            path = await asyncio.wait_for(asyncio.to_thread(run), timeout=5400)
            await self.ffmpeg.validate_episode_file(path)
            LOG.info(
                "HentaiHaven HLS assembled episode %s (%s bytes)",
                resolved.get("episode_number"), path.stat().st_size,
            )
            return path
        except asyncio.TimeoutError as exc:
            raise HentaiHavenError("HentaiHaven HLS download timed out after 90 minutes.") from exc
