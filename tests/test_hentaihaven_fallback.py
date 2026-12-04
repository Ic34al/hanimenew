from __future__ import annotations

import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from python_app.hentaihaven_provider import HentaiHavenError, HentaiHavenProvider


class HentaiHavenPrimaryWorkflowTests(unittest.IsolatedAsyncioTestCase):
    def test_episode_slug_extracts_series_title_and_episode(self):
        title, number = HentaiHavenProvider.parse_episode_slug(
            "the-lonely-snow-widow-and-the-cursed-ring-episode-7-uncensored-id-01"
        )
        self.assertEqual(title, "the lonely snow widow and the cursed ring")
        self.assertEqual(number, 7)

    def test_single_word_series_slug_is_valid(self):
        title, number = HentaiHavenProvider.parse_episode_slug("overflow-episode-4")
        self.assertEqual(title, "overflow")
        self.assertEqual(number, 4)

    def test_episode_slug_without_number_is_rejected(self):
        with self.assertRaisesRegex(HentaiHavenError, "exact episode number"):
            HentaiHavenProvider.parse_episode_slug("series-without-episode")

    def test_series_url_is_canonical_hentaihaven(self):
        self.assertEqual(
            HentaiHavenProvider._series_url("overflow"),
            "https://hentaihaven.xxx/watch/overflow/",
        )

    def test_episode_key_preserves_existing_mongo_key_prefix(self):
        self.assertEqual(
            HentaiHavenProvider.episode_key("overflow-episode-4"),
            "watchhentai:overflow-episode-4",
        )

    def test_native_dependency_imports_from_aniworld(self):
        import aniworld.models
        import aniworld.search
        self.assertTrue(hasattr(aniworld.models, "HentaiHavenSeries"))
        self.assertTrue(hasattr(aniworld.search, "query_hentaihaven"))

    async def _run_mock_hls_download(self, folder, payload_size):
        import tempfile
        import ffmpeg
        from aniworld.models.common import hls

        class Episode:
            selected_path = folder
            stream_url = "https://media.example/master.m3u8"

        class Node:
            def overwrite_output(self):
                return self
            def run(self, **kwargs):
                output = Path(kwargs.pop("_target", target_path))
                output.write_bytes(b"x" * payload_size)

        target_path = Path(folder) / "episode-4.mkv"
        def fake_output(*args, **kwargs):
            class OutputNode:
                def overwrite_output(self):
                    return self
                def run(self, **run_kwargs):
                    target_path.write_bytes(b"x" * payload_size)
            return OutputNode()

        def fake_hls(*args, **kwargs):
            # Exercise the custom per-thread DoH session factory rather than
            # only mocking the HLS call around it.
            self.assertIsNotNone(hls._session())
            video = Path(folder) / "video.ts"
            audio = Path(folder) / "audio.ts"
            video.write_bytes(b"video")
            audio.write_bytes(b"audio")
            return [video, audio]

        provider = HentaiHavenProvider()
        provider.ffmpeg = SimpleNamespace(
            binary="ffmpeg",
            validate_episode_file=AsyncMock(return_value={"format": {"duration": "1200"}}),
        )
        with patch.object(hls, "download_hls_parallel", side_effect=fake_hls), \
             patch.object(ffmpeg, "input", return_value=SimpleNamespace(video=object(), audio=object())), \
             patch.object(ffmpeg, "output", side_effect=fake_output):
            result = await provider.download_resolved({
                "episode": Episode(),
                "episode_number": 4,
            })
        return result, provider

    async def test_hentaihaven_download_assembles_hls_video_and_audio(self):
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            path, provider = await self._run_mock_hls_download(folder, 400000)
            self.assertEqual(path.stat().st_size, 400000)
            provider.ffmpeg.validate_episode_file.assert_awaited_once_with(path)

    async def test_hentaihaven_hls_rejects_tiny_placeholder_files(self):
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaisesRegex(HentaiHavenError, "HLS assembly produced only"):
                await self._run_mock_hls_download(folder, 100)

    def test_normalize_series_slug_accepts_canonical_url_and_raw_slug(self):
        self.assertEqual(
            HentaiHavenProvider.normalize_series_slug(
                "https://hentaihaven.xxx/watch/overflow-hentai/"
            ),
            "overflow-hentai",
        )
        self.assertEqual(
            HentaiHavenProvider.normalize_series_slug("overflow-hentai"),
            "overflow-hentai",
        )

    def test_normalize_series_slug_rejects_non_hentaihaven_urls(self):
        with self.assertRaisesRegex(HentaiHavenError, "not hosted by HentaiHaven"):
            HentaiHavenProvider.normalize_series_slug(
                "https://example.com/watch/overflow/"
            )


    async def test_search_ranks_exact_series_title_before_related_title(self):
        rows = [
            {"title": "Overflow Hentai", "url": "https://hentaihaven.xxx/watch/overflow-hentai/"},
            {"title": "Overflow", "url": "https://hentaihaven.xxx/watch/overflow/"},
        ]
        provider = HentaiHavenProvider()
        with patch.object(
            HentaiHavenProvider, "_models",
            return_value=(object, lambda _query, limit=8: rows),
        ):
            results = await provider.search("Overflow")
        self.assertEqual(results[0]["slug"], "overflow")
        self.assertEqual(results[0]["title"], "Overflow")
