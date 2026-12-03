from __future__ import annotations

import asyncio
import json
import os
import shutil
from pathlib import Path
from urllib.parse import urlparse
import aiohttp

VIDEO_EXTS = {".mp4", ".mkv", ".avi", ".webm", ".mov", ".ts"}


class MediaError(RuntimeError):
    pass


def _validate_media_url(url: str):
    parsed = urlparse(url)
    if parsed.scheme not in ("https", "http") or not parsed.hostname or parsed.username or parsed.password:
        raise MediaError("Provider returned an invalid media URL.")
    host = parsed.hostname.lower()
    if host in {"localhost", "127.0.0.1", "::1"} or host.endswith(".local"):
        raise MediaError("Provider returned a non-public media host.")
    return parsed


def _looks_like_html(payload: bytes) -> bool:
    """Detect HTML error/age-gate pages even when a host mislabels them as video."""
    sample = (payload or b"")[:512].lstrip().lower()
    return sample.startswith((
        b"<!doctype html", b"<html", b"<head", b"<body",
        b"<?xml", b"<script", b"<form",
    ))


async def download_video(url: str, folder: str, headers: dict | None = None,
                         referer: str | None = None, ffmpeg_binary: str = "ffmpeg",
                         force_hls: bool = False) -> Path:
    parsed = _validate_media_url(url)
    os.makedirs(folder, exist_ok=True)
    request_headers = {"User-Agent": "Mozilla/5.0", "Accept": "*/*", **(headers or {})}
    if referer:
        request_headers["Referer"] = referer
    is_hls = force_hls or parsed.path.lower().endswith((".m3u8", ".m3u"))
    target = Path(folder) / ("source.mp4" if is_hls else ("source" + (Path(parsed.path).suffix.lower() if Path(parsed.path).suffix.lower() in VIDEO_EXTS else ".mp4")))
    if is_hls:
        binary = shutil.which(ffmpeg_binary)
        if not binary:
            raise MediaError("FFmpeg is required to download this HLS stream.")
        header_text = "".join(f"{k}: {v}\r\n" for k, v in request_headers.items())
        proc = await asyncio.create_subprocess_exec(
            binary, "-hide_banner", "-nostdin", "-y", "-loglevel", "error",
            "-rw_timeout", "30000000", "-headers", header_text, "-i", url,
            "-map", "0:v:0", "-map", "0:a?", "-c", "copy", "-bsf:a", "aac_adtstoasc",
            "-movflags", "+faststart", str(target),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, err = await asyncio.wait_for(proc.communicate(), timeout=3600)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise MediaError("HLS download timed out.")
        if proc.returncode:
            target.unlink(missing_ok=True)
            raise MediaError("HLS download failed: " + err.decode("utf-8", "replace")[-1200:])
    else:
        timeout = aiohttp.ClientTimeout(total=3600, connect=25, sock_read=120)
        async with aiohttp.ClientSession(timeout=timeout, headers=request_headers) as session:
            async with session.get(url, allow_redirects=True) as response:
                response.raise_for_status()
                content_type = (response.headers.get("content-type") or "").lower()
                if "text/html" in content_type:
                    raise MediaError("Provider returned a webpage instead of a video stream.")
                if response.content_length and response.content_length > 1_990_000_000:
                    raise MediaError("Source exceeds Telegram's 2 GB safety limit.")
                written = 0
                with target.open("wb") as out:
                    async for chunk in response.content.iter_chunked(1024 * 1024):
                        if written == 0 and _looks_like_html(chunk):
                            raise MediaError(
                                "Provider returned an HTML page instead of video bytes "
                                "(this can be a dead-link, consent, or access-denied page)."
                            )
                        written += len(chunk)
                        if written > 1_990_000_000:
                            raise MediaError("Downloaded source exceeds Telegram's 2 GB safety limit.")
                        out.write(chunk)
    if not target.exists() or target.stat().st_size < 1024:
        target.unlink(missing_ok=True)
        raise MediaError("Downloaded media is empty or invalid.")
    return target


def hanime_format_selector(quality: str = "720") -> str:
    """Build a yt-dlp format preference, falling back to lower public resolutions."""
    order = ["1080", "720", "480", "360"]
    requested = str(quality or "720").strip().lower().removesuffix("p")
    if requested not in order:
        requested = "720"
    start = order.index(requested)
    choices = order[start:] + ["best"]
    return "/".join(f"{item}p" if item != "best" else item for item in choices)


async def download_hanime_video(slug: str, folder: str, quality: str = "720") -> Path:
    """Download with yt-dlp's HanimeTV extractor rather than raw manifest URLs."""
    import re
    if not re.fullmatch(r"[A-Za-z0-9._-]+", str(slug or "")):
        raise MediaError("Invalid Hanime video slug.")
    output_dir = Path(folder)
    output_dir.mkdir(parents=True, exist_ok=True)
    page_url = "https://hanime.tv/videos/hentai/" + str(slug)
    options = {
        "format": hanime_format_selector(quality),
        "outtmpl": str(output_dir / "hanime.%(ext)s"),
        "merge_output_format": "mp4",
        "external_downloader": "ffmpeg",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "retries": 3,
        "fragment_retries": 8,
        "concurrent_fragment_downloads": 1,
        "socket_timeout": 35,
        "overwrites": True,
        "continuedl": True,
    }

    def run_extractor() -> Path:
        try:
            from yt_dlp import YoutubeDL
        except ImportError as exc:
            raise MediaError("Hanime extractor dependencies are missing: install yt-dlp and hanime-plugin.") from exc
        try:
            with YoutubeDL(options) as downloader:
                info = downloader.extract_info(page_url, download=True)
                candidates: list[Path] = []
                if isinstance(info, dict):
                    for item in info.get("requested_downloads") or []:
                        if isinstance(item, dict):
                            path = item.get("filepath") or item.get("_filename")
                            if path:
                                candidates.append(Path(path))
                    for key in ("filepath", "_filename"):
                        if info.get(key):
                            candidates.append(Path(info[key]))
                    try:
                        candidates.append(Path(downloader.prepare_filename(info)))
                    except Exception:
                        pass
                candidates.extend(output_dir.glob("hanime.*"))
                valid = [
                    path for path in candidates
                    if path.is_file() and path.stat().st_size >= 1024
                    and not path.name.endswith((".part", ".ytdl"))
                ]
                if not valid:
                    raise MediaError("Hanime extractor finished without producing a usable video file.")
                return max(valid, key=lambda path: path.stat().st_size)
        except MediaError:
            raise
        except Exception as exc:
            raise MediaError("Hanime yt-dlp extraction/download failed: " + str(exc)[:500]) from exc

    return await asyncio.to_thread(run_extractor)


class FFmpeg:
    def __init__(self, binary: str | None = None, threads: int = 2):
        self.binary = binary or shutil.which("ffmpeg") or ""
        self.threads = max(1, min(4, int(threads)))

    async def run(self, args: list[str], timeout: int = 7200):
        if not self.binary:
            raise MediaError("FFmpeg is not installed.")
        proc = await asyncio.create_subprocess_exec(
            self.binary, "-hide_banner", "-nostdin", "-y", "-loglevel", "error", *args,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise MediaError("FFmpeg timed out.")
        if proc.returncode:
            raise MediaError("FFmpeg failed: " + stderr.decode("utf-8", "replace")[-1600:])

    async def probe(self, path: Path) -> dict:
        binary = shutil.which("ffprobe")
        if not binary:
            raise MediaError("ffprobe is required to verify the downloaded video.")
        proc = await asyncio.create_subprocess_exec(
            binary, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out, err = await proc.communicate()
        if proc.returncode:
            raise MediaError("ffprobe could not read the video: " + err.decode("utf-8", "replace")[-500:])
        try:
            data = json.loads(out)
        except Exception as exc:
            raise MediaError("ffprobe returned invalid media information.") from exc
        if not any(x.get("codec_type") == "video" for x in data.get("streams", [])):
            raise MediaError("Downloaded file contains no video stream.")
        return data

    async def remux_or_encode(self, source: Path, folder: Path, quality: str = "720",
                              force_encode: bool = False) -> Path:
        quality = str(quality)
        heights = {"1080": 1080, "720": 720, "480": 480, "360": 360, "240": 240, "144": 144}
        widths = {"1080": 1920, "720": 1280, "480": 854, "360": 640, "240": 426, "144": 256}
        if quality not in heights:
            raise MediaError("Unsupported HANIME_QUALITY; use 1080, 720, 480, 360, 240 or 144.")
        info = await self.probe(source)
        video_stream = next(x for x in info["streams"] if x.get("codec_type") == "video")
        source_height = int(video_stream.get("height") or 0)
        output = folder / ("episode_" + quality + "p.mkv")
        # Preserve source bitstream only if it does not exceed the requested
        # output height. Never label a 1080p source as 480p by merely remuxing.
        if not force_encode and source.suffix.lower() == ".mkv" and source_height <= heights[quality]:
            await self.run(["-i", str(source), "-map", "0", "-c", "copy", str(output)])
        else:
            crf = {"1080": "23", "720": "25", "480": "27", "360": "29", "240": "31", "144": "33"}[quality]
            audio = {"1080": "128k", "720": "96k", "480": "72k", "360": "56k", "240": "40k", "144": "32k"}[quality]
            await self.run([
                "-i", str(source), "-map", "0:v:0", "-map", "0:a?", "-map", "0:s?",
                "-vf", f"scale='min({widths[quality]},iw)':-2:force_original_aspect_ratio=decrease",
                "-c:v", "libx264", "-preset", "veryfast", "-threads", str(self.threads),
                "-crf", crf, "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", audio,
                "-c:s", "copy", "-max_muxing_queue_size", "1024", str(output),
            ])
        if not output.exists() or output.stat().st_size < 1024:
            raise MediaError("FFmpeg produced no valid output.")
        await self.probe(output)
        return output
