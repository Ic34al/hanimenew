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

    async def test_native_episode_download_uses_episode_download_method(self):
        import tempfile

        class Episode:
            def __init__(self, path):
                self._episode_path = str(path)
                self.download_called = False

            def download(self):
                self.download_called = True
                Path(self._episode_path).write_bytes(b"episode-video" * 30000)

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "episode.mkv"
            episode = Episode(path)
            provider = HentaiHavenProvider()
            provider.ffmpeg = SimpleNamespace(
                validate_episode_file=AsyncMock(return_value={"format": {"duration": "1200"}})
            )
            result = await provider.download_resolved({
                "episode": episode,
                "episode_number": 4,
            })
            self.assertEqual(result, path)
            self.assertTrue(episode.download_called)
            provider.ffmpeg.validate_episode_file.assert_awaited_once_with(path)

    async def test_native_downloader_rejects_tiny_placeholder_files(self):
        import tempfile

        class Episode:
            def __init__(self, path):
                self._episode_path = str(path)

            def download(self):
                Path(self._episode_path).write_bytes(b"not-a-video")

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "episode.mkv"
            provider = HentaiHavenProvider()
            provider.ffmpeg = SimpleNamespace(
                validate_episode_file=AsyncMock(return_value={})
            )
            with self.assertRaisesRegex(HentaiHavenError, "assembled file is invalid"):
                await provider.download_resolved({
                    "episode": Episode(path),
                    "episode_number": 4,
                })
            provider.ffmpeg.validate_episode_file.assert_not_awaited()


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
