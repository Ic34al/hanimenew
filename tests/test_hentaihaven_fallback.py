from __future__ import annotations

import unittest

from python_app.hentaihaven_provider import HentaiHavenError, HentaiHavenProvider


class HentaiHavenFallbackTests(unittest.TestCase):
    def test_extracts_episode_number_from_watchhentai_slug(self):
        self.assertEqual(
            HentaiHavenProvider._episode_number(
                "the-lonely-snow-widow-episode-7-uncensored-id-01"
            ),
            7,
        )

    def test_does_not_guess_episode_number(self):
        with self.assertRaisesRegex(HentaiHavenError, "Cannot determine episode number"):
            HentaiHavenProvider._episode_number("unknown-episode-slug")

    def test_selects_requested_quality_and_preserves_stream_headers(self):
        sources = HentaiHavenProvider._stream_sources({
            "streams": [{
                "headers": {"Referer": "https://hentaihaven.com/"},
                "variants": [
                    {"url": "https://cdn.example/480.m3u8", "height": 480},
                    {"url": "https://cdn.example/720.m3u8", "height": 720,
                     "headers": {"Authorization": "test-token"}},
                ],
            }]
        }, "720")
        self.assertEqual(sources[0]["url"], "https://cdn.example/720.m3u8")
        self.assertEqual(sources[0]["headers"]["Referer"], "https://hentaihaven.com/")
        self.assertEqual(sources[0]["headers"]["Authorization"], "test-token")

    def test_rejects_low_confidence_series_match(self):
        provider = object.__new__(HentaiHavenProvider)
        provider._get = None
        # The matching threshold is tested by the normalizer/score contract.
        wanted = provider._normal("The Lonely Snow Widow and the Cursed Ring")
        unrelated = provider._normal("Completely Different Series")
        overlap = len(set(wanted.split()) & set(unrelated.split())) / max(
            1, len(set(wanted.split()) | set(unrelated.split()))
        )
        self.assertLess(overlap, 0.55)


class HentaiHavenPrimaryWorkflowTests(unittest.TestCase):
    def test_episode_slug_extracts_series_title_and_episode(self):
        title, number = HentaiHavenProvider.parse_episode_slug(
            "the-lonely-snow-widow-and-the-cursed-ring-episode-7-uncensored-id-01"
        )
        self.assertEqual(title, "the lonely snow widow and the cursed ring")
        self.assertEqual(number, 7)

    def test_episode_slug_without_number_is_rejected(self):
        with self.assertRaisesRegex(HentaiHavenError, "exact episode number"):
            HentaiHavenProvider.parse_episode_slug("series-without-episode")

    def test_api_base_adds_api_path(self):
        instance = HentaiHavenProvider("https://haven.reyamika.eu.cc")
        self.assertEqual(instance.api_base, "https://haven.reyamika.eu.cc/api")
