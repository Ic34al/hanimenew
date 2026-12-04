from __future__ import annotations

import unittest

from python_app.aniworld_provider import AniWorldHentaiHavenProvider
from python_app.telegram_worker import KEY_RE


class DefaultProviderTests(unittest.TestCase):
    def test_only_hentaihaven_episode_keys_are_accepted(self):
        self.assertIsNotNone(KEY_RE.fullmatch("hh:overflow:1"))
        self.assertIsNotNone(KEY_RE.fullmatch("hh:some-long-series-slug:99"))
        self.assertIsNone(KEY_RE.fullmatch("watchhentai:episode-01"))
        self.assertIsNone(KEY_RE.fullmatch("hentaiapi:hanime:video-01"))
        self.assertIsNone(KEY_RE.fullmatch("hanime:video-01"))

    def test_series_url_is_built_from_a_slug(self):
        self.assertEqual(
            AniWorldHentaiHavenProvider._series_url("overflow"),
            "https://hentaihaven.xxx/watch/overflow/",
        )

    def test_series_url_accepts_only_hentaihaven_title_pages(self):
        self.assertEqual(
            AniWorldHentaiHavenProvider._series_url(
                "https://hentaihaven.xxx/watch/overflow/"
            ),
            "https://hentaihaven.xxx/watch/overflow/",
        )
        with self.assertRaises(ValueError):
            AniWorldHentaiHavenProvider._series_url(
                "https://example.com/watch/overflow/"
            )
        with self.assertRaises(ValueError):
            AniWorldHentaiHavenProvider._series_url(
                "https://hentaihaven.xxx/embed/overflow/"
            )

    def test_episode_key_round_trip(self):
        key = AniWorldHentaiHavenProvider.episode_key("overflow", 3)
        self.assertEqual(key, "hh:overflow:3")
        self.assertEqual(
            AniWorldHentaiHavenProvider.parse_key(key),
            ("overflow", 3),
        )

    def test_invalid_episode_keys_are_rejected(self):
        for key in ("hh:overflow:0", "hh:overflow:-1", "hh:bad slug:1", "wh:overflow:1"):
            with self.assertRaises(ValueError):
                AniWorldHentaiHavenProvider.parse_key(key)


if __name__ == "__main__":
    unittest.main()
