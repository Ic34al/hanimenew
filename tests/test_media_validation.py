from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from python_app.media import FFmpeg, MediaError


class EpisodeMediaValidationTests(unittest.IsolatedAsyncioTestCase):
    async def test_1638_byte_placeholder_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "episode.mkv"
            path.write_bytes(b"x" * 1638)
            ffmpeg = object.__new__(FFmpeg)
            with self.assertRaisesRegex(MediaError, "only 1638 bytes"):
                await ffmpeg.validate_episode_file(path)

    async def test_short_video_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "episode.mkv"
            path.write_bytes(b"x" * (300 * 1024))
            ffmpeg = object.__new__(FFmpeg)
            ffmpeg.probe = AsyncMock(return_value={
                "format": {"duration": "1.2"},
                "streams": [{"codec_type": "video", "width": 1280, "height": 720}],
            })
            with self.assertRaisesRegex(MediaError, "duration is 1.20s"):
                await ffmpeg.validate_episode_file(path)

    async def test_video_without_valid_dimensions_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "episode.mkv"
            path.write_bytes(b"x" * (300 * 1024))
            ffmpeg = object.__new__(FFmpeg)
            ffmpeg.probe = AsyncMock(return_value={
                "format": {"duration": "420"},
                "streams": [{"codec_type": "video", "width": 64, "height": 64}],
            })
            with self.assertRaisesRegex(MediaError, "dimensions 64x64"):
                await ffmpeg.validate_episode_file(path)

    async def test_valid_episode_metadata_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "episode.mkv"
            path.write_bytes(b"x" * (2 * 1024 * 1024))
            ffmpeg = object.__new__(FFmpeg)
            ffmpeg.probe = AsyncMock(return_value={
                "format": {"duration": "420.5"},
                "streams": [{"codec_type": "video", "width": 1280, "height": 720}],
            })
            info = await ffmpeg.validate_episode_file(path)
            self.assertEqual(info["format"]["duration"], "420.5")
