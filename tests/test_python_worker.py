from __future__ import annotations

import base64
import unittest

from python_app.telegram_worker import KEY_RE, split_series_episode_title, normalized_title_score, HanimeNewWorker
from python_app.database import Database
from python_app.providers import HanimeProvider, WatchHentaiProvider
from python_app.hentai_api import HentaiApiProvider
from python_app.media import hanime_format_selector, _looks_like_html
import hashlib


class MediaPayloadValidationTests(unittest.TestCase):
    def test_rejects_html_even_when_host_claims_video(self):
        self.assertTrue(_looks_like_html(b"<!doctype html><html><body>Access denied</body></html>"))

    def test_rejects_age_gate_html(self):
        self.assertTrue(_looks_like_html(b"  <html><body>Age verification</body></html>"))

    def test_accepts_mp4_binary_header(self):
        self.assertFalse(_looks_like_html(b"\\x00\\x00\\x00\\x18ftypisom" + b"\\x00" * 32))

    def test_accepts_hls_playlist_header(self):
        self.assertFalse(_looks_like_html(b"#EXTM3U\\n#EXT-X-VERSION:3\\n"))


class EpisodeKeyTests(unittest.TestCase):
    def test_watchhentai_key(self):
        self.assertIsNotNone(KEY_RE.fullmatch("watchhentai:episode-01"))

    def test_hanime_key_is_disabled(self):
        self.assertIsNone(KEY_RE.fullmatch("hanime:video-slug_01"))

    def test_hentaihaven_readable_path_is_disabled(self):
        self.assertIsNone(KEY_RE.fullmatch("hh:series-slug/episode-01"))

    def test_hentaihaven_base64_id_is_disabled(self):
        encoded = base64.b64encode(b"series-slug/episode-01").decode()
        self.assertIsNone(KEY_RE.fullmatch("hh:" + encoded))

    def test_hentai_api_provider_key_is_opt_in(self):
        self.assertIsNotNone(KEY_RE.fullmatch("hentaiapi:hanime:video-slug_01"))
        self.assertIsNotNone(KEY_RE.fullmatch("hentaiapi:oppai:video-123"))

    def test_hentai_api_source_normalization_keeps_media_and_skips_iframe(self):
        payload = {"streams": [
            {"url": "https://cdn.example/video.mp4", "format": "mp4", "quality": "720p"},
            {"url": "https://cdn.example/playlist.m3u8", "format": "hls"},
            {"url": "https://player.example/embed/123", "format": "iframe"},
        ]}
        sources = HentaiApiProvider._sources(payload, "hanime")
        self.assertEqual(len(sources), 2)
        self.assertTrue(any(source["is_hls"] for source in sources))
        self.assertTrue(all(source["headers"].get("Referer") == "https://hanime.tv/" for source in sources))

    def test_rejects_unknown_provider(self):
        self.assertIsNone(KEY_RE.fullmatch("anime:season-1-episode-1"))


class HanimeHandshakeTests(unittest.TestCase):
    def test_handshake_token_round_trip(self):
        payload = {"timestamp_unix": 1796234400, "directive": "htv_player_handshake", "slug": "sample-video"}
        self.assertEqual(HanimeProvider._open(HanimeProvider._seal(payload)), payload)

    def test_stream_extractor_ignores_promo_and_keeps_normal(self):
        payload = {"sources": [
            {"kind": "promotion", "src": "/promo.m3u8"},
            {"kind": "normal", "src": "/hls/sample/token", "height": 720}
        ]}
        streams = HanimeProvider._collect_streams(payload)
        self.assertEqual(len(streams), 1)
        self.assertEqual(streams[0]["url"], "https://hanime.tv/hls/sample/token")
        self.assertEqual(streams[0]["height"], 720)


    def test_watchhentai_player_iframe_source_unwrap(self):
        import urllib.parse
        direct = "https://hstorage.example/files/episode-03.mp4?token=abc"
        iframe = "https://watchhentai.net/jwplayer/?source=" + urllib.parse.quote(direct, safe="") + "&id=123&type=mp4"
        self.assertEqual(WatchHentaiProvider._unwrap_player_source(iframe), direct)

    def test_watchhentai_direct_cdn_source_is_kept(self):
        direct = "https://cdn.example/stream/episode"
        self.assertEqual(WatchHentaiProvider._unwrap_player_source(direct), direct)
        self.assertTrue(WatchHentaiProvider._is_probable_media(direct, "video/mp4", True))

    def test_watchhentai_rejects_player_page_as_direct_media(self):
        iframe = "https://watchhentai.net/jwplayer/?source=https%3A%2F%2Fcdn.example%2Fepisode.mp4"
        self.assertEqual(WatchHentaiProvider._unwrap_player_source(iframe), "https://cdn.example/episode.mp4")

    def test_watchhentai_download_button_extraction(self):
        html = """<div class="_4continuar">
        <button onclick="window.location.href = 'https://xupload.org/download/S/video_720p.mp4'">
        <i class="fas fa-download"></i> 720p</button>
        <button onclick="window.location.href = 'https://watchhentai.net/watch'">
        <i class="fas fa-play-circle"></i> WATCH ONLINE</button>
        </div>"""
        links = WatchHentaiProvider._extract_download_links(html)
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0]["url"], "https://xupload.org/download/S/video_720p.mp4")
    
    def test_watchhentai_direct_href_and_data_url_mirrors_are_extracted(self):
        html = """<div class="_4continuar">
        <a href="https://mirror.example/episode-720p.mp4">Download 720p</a>
        <button data-url="https://cdn.example/episode-1080p.mp4">Download 1080p</button>
        <a href="https://watchhentai.net/watch/episode">WATCH ONLINE</a>
        </div>"""
        links = WatchHentaiProvider._extract_download_links(html)
        self.assertEqual(
            {item["url"] for item in links},
            {
                "https://mirror.example/episode-720p.mp4",
                "https://cdn.example/episode-1080p.mp4",
            },
        )

    def test_watchhentai_fallback_page_ignores_social_and_navigation_links(self):
        html = """<nav><a href="https://x.com/intent/post">Share</a></nav>
        <a href="https://watchhentai.net/series/example">Series</a>
        <a href="https://cdn.example/episode-720p.mp4">Download 720p</a>"""
        links = WatchHentaiProvider._extract_download_links(html)
        self.assertEqual(
            [item["url"] for item in links],
            ["https://cdn.example/episode-720p.mp4"],
        )

    def test_watchhentai_media_extension_detection(self):
        self.assertTrue(WatchHentaiProvider._is_probable_media("https://cdn.example/episode.mp4"))
        self.assertTrue(WatchHentaiProvider._is_probable_media("https://cdn.example/playlist.m3u8"))
        self.assertFalse(WatchHentaiProvider._is_probable_media("https://cdn.example/page.html"))

class MongoDatabaseConfigTests(unittest.TestCase):
    def test_uri_without_database_uses_safe_default(self):
        db = Database("mongodb://127.0.0.1:27017")
        try:
            self.assertEqual(db.db.name, "test")
        finally:
            db.client.close()


if __name__ == "__main__":
    unittest.main()


class HanimeDownloaderFormatTests(unittest.TestCase):
    def test_default_prefers_720_then_falls_back(self):
        self.assertEqual(hanime_format_selector("720"), "720p/480p/360p/best")

    def test_1080_falls_back_to_free_resolutions(self):
        self.assertEqual(hanime_format_selector("1080"), "1080p/720p/480p/360p/best")

    def test_invalid_quality_uses_720_default(self):
        self.assertEqual(hanime_format_selector("auto"), "720p/480p/360p/best")


class HanimeAlternateProviderMatchTests(unittest.TestCase):
    def test_split_plain_trailing_episode_number(self):
        self.assertEqual(split_series_episode_title("Kegareboshi 3"), ("Kegareboshi", 3))

    def test_split_episode_word_suffix(self):
        self.assertEqual(split_series_episode_title("Kegareboshi Episode 3"), ("Kegareboshi", 3))

    def test_reject_title_without_clear_episode(self):
        self.assertIsNone(split_series_episode_title("Kegareboshi OVA"))

    def test_exact_series_match(self):
        self.assertEqual(normalized_title_score("Kegareboshi", "Kegareboshi"), 1.0)

    def test_unrelated_series_is_not_accepted(self):
        self.assertLess(normalized_title_score("Kegareboshi", "Completely Different Show"), 0.92)


class HanimeManifestMediaTypeTests(unittest.TestCase):
    def test_extensionless_manifest_m3u8_uses_hls(self):
        self.assertTrue(HanimeProvider._is_hls_stream({
            "url": "https://cdn.example/stream/token",
            "kind": "normal",
            "extension": "m3u8",
            "mime_type": "application/vnd.apple.mpegurl",
        }))

    def test_mp4_manifest_is_not_misclassified_as_hls(self):
        self.assertFalse(HanimeProvider._is_hls_stream({
            "url": "https://cdn.example/episode",
            "kind": "normal",
            "extension": "mp4",
            "mime_type": "video/mp4",
        }))


class WatchHentaiApiSourceCollectionTests(unittest.TestCase):
    def test_reject_watch_page_returned_in_player_src(self):
        payload = {
            "player": {
                "src": "https://watchhentai.net/videos/sample-episode/",
                "type": "mp4",
            }
        }
        self.assertEqual(WatchHentaiProvider._collect_video_sources(payload), [])

    def test_player_quality_sources_are_sorted_highest_first(self):
        payload = {
            "player": {
                "sources": [
                    {"src": "https://hstorage.example/episode-720p.mp4", "type": "video/mp4", "label": "720p"},
                    {"src": "https://hstorage.example/episode-1080p.mp4", "type": "video/mp4", "label": "1080p"},
                ]
            }
        }
        sources = WatchHentaiProvider._collect_video_sources(payload)
        self.assertEqual([item["label"] for item in sources], ["1080p", "720p"])

    def test_extract_jwplayer_file_from_api_iframe_page(self):
        page = '<script>var jw = {"file":"https://cdn.example/kegareboshi-720p.mp4"};</script>'
        sources = WatchHentaiProvider._extract_player_page_sources(page)
        self.assertEqual(len(sources), 1)
        self.assertEqual(sources[0]["url"], "https://cdn.example/kegareboshi-720p.mp4")

    def test_extract_quality_sources_from_player_page(self):
        page = """<script>
        sources: [
          {file: "https://cdn.example/kegareboshi-1080p.mp4", type: "video/mp4", label: "1080p"},
          {file: "https://cdn.example/kegareboshi-720p.m3u8", type: "application/vnd.apple.mpegurl", label: "720p"}
        ];
        </script>"""
        sources = WatchHentaiProvider._extract_player_page_sources(page)
        self.assertEqual(len(sources), 2)
        self.assertEqual({item["label"] for item in sources}, {"1080p", "720p"})
        self.assertTrue(any(item["is_hls"] for item in sources))

    def test_keep_player_quality_sources(self):
        payload = {
            "player": {
                "type": "mp4",
                "sources": [
                    {"src": "https://hstorage.example/files/episode-720p.mp4", "type": "video/mp4", "label": "720p"}
                ],
            }
        }
        sources = WatchHentaiProvider._collect_video_sources(payload)
        self.assertEqual(len(sources), 1)
        self.assertEqual(sources[0]["label"], "720p")
        self.assertEqual(sources[0]["url"], "https://hstorage.example/files/episode-720p.mp4")

    def test_keep_download_endpoint_extensionless_cdn_candidate(self):
        payload = {
            "sources": [
                {"url": "https://xupload.org/download/token/episode", "label": "720p", "host": "xupload.org"}
            ]
        }
        sources = WatchHentaiProvider._collect_video_sources(payload, trust_download_sources=True)
        self.assertEqual(len(sources), 1)
        self.assertEqual(sources[0]["url"], "https://xupload.org/download/token/episode")

    def test_merge_watch_and_download_endpoint_candidates(self):
        watch = {
            "player": {
                "sources": [
                    {"src": "https://hstorage.example/episode-720p.mp4", "type": "video/mp4", "label": "720p"}
                ]
            }
        }
        download = {
            "sources": [
                {"url": "https://xupload.org/download/token/episode-1080p.mp4", "label": "1080p"}
            ]
        }
        combined = WatchHentaiProvider._collect_video_sources(watch)
        for source in WatchHentaiProvider._collect_video_sources(download, trust_download_sources=True):
            if not any(item["url"] == source["url"] for item in combined):
                combined.append(source)
        self.assertEqual({x["label"] for x in combined}, {"720p", "1080p"})


class WatchHentaiHanimeFallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_watchhentai_guessed_exact_episode_slug_when_search_misses(self):
        class FakeWatchHentai:
            def __init__(self):
                self.requested = []

            async def search(self, query):
                return []

            async def series(self, slug):
                raise AssertionError("series lookup should not be required when search returns no match")

            async def watch(self, slug):
                self.requested.append(slug)
                return {
                    "title": "Kegareboshi",
                    "sources": [{
                        "url": "https://cdn.example/kegareboshi-episode-3.m3u8",
                        "label": "720p",
                        "type": "application/vnd.apple.mpegurl",
                        "headers": {"Referer": "https://watchhentai.net/"},
                        "is_hls": True,
                    }],
                }

        class FakeHentaiHaven:
            async def search(self, query):
                return []

            async def series(self, slug):
                raise AssertionError("series lookup should not be required when search returns no match")

        worker = object.__new__(HanimeNewWorker)
        worker.wh = FakeWatchHentai()
        worker.hh = FakeHentaiHaven()

        result = await worker._alternate_hanime_sources("Kegareboshi 3")

        self.assertIsNotNone(result)
        sources, metadata = result
        self.assertEqual(
            worker.wh.requested,
            ["kegareboshi-episode-3-id-01"],
        )
        self.assertTrue(sources[0]["is_hls"])
        self.assertEqual(sources[0]["type"], "application/vnd.apple.mpegurl")
        self.assertEqual(metadata["episode_label"], "Episode 3")


class HanimeFallbackCandidateAggregationTests(unittest.IsolatedAsyncioTestCase):
    async def test_watchhentai_and_hentaihaven_candidates_are_both_collected(self):
        class FakeWatchHentai:
            async def search(self, query):
                return [{"title": "Kegareboshi", "slug": "kegareboshi"}]

            async def series(self, slug):
                return {
                    "title": "Kegareboshi",
                    "episodes": [{"number": 3, "slug": "kegareboshi-episode-3-id-01"}],
                }

            async def watch(self, slug):
                return {
                    "title": "Kegareboshi",
                    "sources": [{
                        "url": "https://cdn.example/watchhentai-landing",
                        "label": "WatchHentai page",
                        "headers": {"Referer": "https://watchhentai.net/"},
                    }],
                }

        class FakeHentaiHaven:
            called = False

            async def search(self, query):
                return [{"title": "Kegareboshi", "slug": "kegareboshi"}]

            async def series(self, slug):
                return {
                    "title": "Kegareboshi",
                    "episodes": [{"number": 3, "slug": "episode-3", "id": "encoded-episode-3"}],
                }

            async def sources(self, episode_id):
                self.called = True
                self.episode_id = episode_id
                return {
                    "sources": [{
                        "url": "https://cdn.example/kegareboshi-episode-3.m3u8",
                        "label": "720p",
                        "headers": {"Referer": "https://hentaihaven.xxx/"},
                        "type": "application/vnd.apple.mpegurl",
                        "is_hls": True,
                    }],
                }

        worker = object.__new__(HanimeNewWorker)
        worker.wh = FakeWatchHentai()
        worker.hh = FakeHentaiHaven()

        result = await worker._alternate_hanime_sources("Kegareboshi 3")

        self.assertIsNotNone(result)
        sources, metadata = result
        self.assertEqual(len(sources), 2)
        self.assertTrue(worker.hh.called)
        self.assertEqual(worker.hh.episode_id, "encoded-episode-3")
        self.assertEqual(sources[1]["label"], "HentaiHaven · 720p")
        self.assertTrue(sources[1]["is_hls"])
        self.assertEqual(metadata["episode_label"], "Episode 3")

    async def test_watchhentai_exact_slug_is_tried_when_search_api_raises(self):
        class FakeWatchHentai:
            async def search(self, query):
                raise RuntimeError("search endpoint down")

            async def series(self, slug):
                raise AssertionError("series lookup should not be required")

            async def watch(self, slug):
                self.slug = slug
                return {
                    "title": "Kegareboshi",
                    "sources": [{
                        "url": "https://cdn.example/kegareboshi-episode-3.mp4",
                        "label": "720p",
                        "headers": {"Referer": "https://watchhentai.net/"},
                    }],
                }

        class FakeHentaiHaven:
            async def search(self, query):
                return []

            async def series(self, slug):
                raise AssertionError("HentaiHaven series lookup should not be required when search returns no match")

        worker = object.__new__(HanimeNewWorker)
        worker.wh = FakeWatchHentai()
        worker.hh = FakeHentaiHaven()

        result = await worker._alternate_hanime_sources("Kegareboshi 3")

        self.assertIsNotNone(result)
        sources, _ = result
        self.assertEqual(worker.wh.slug, "kegareboshi-episode-3-id-01")
        self.assertEqual(len(sources), 1)

    async def test_hanime_provider_is_disabled_in_watchhentai_only_worker(self):
        worker = object.__new__(HanimeNewWorker)
        with self.assertRaisesRegex(ValueError, "WatchHentai only"):
            await worker._resolve("hanime:kegareboshi-3")
