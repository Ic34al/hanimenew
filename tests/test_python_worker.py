from __future__ import annotations

import unittest

from types import SimpleNamespace


class InputPeerChannel:
    def __init__(self, access_hash):
        self.access_hash = access_hash


from python_app.watchhentai_provider import WatchHentaiProvider, ProviderError
from python_app.hentaihaven_provider import HentaiHavenProvider, HentaiHavenError
from pyrogram.enums import ParseMode
from python_app.uploader import TelegramPublisher
from python_app.telegram_worker import KEY_RE, HanimeNewWorker



class ChannelPeerRecoveryTests(unittest.IsolatedAsyncioTestCase):
    class FakeStorage:
        def __init__(self):
            self.peers = {}

        async def update_peers(self, peers):
            for peer_id, access_hash, peer_type, username, phone in peers:
                self.peers[peer_id] = access_hash

        async def get_peer_by_id(self, peer_id):
            if peer_id not in self.peers:
                raise KeyError(peer_id)
            return SimpleNamespace(access_hash=self.peers[peer_id])

    class FakeClient:
        def __init__(self, chat_id=None, access_hash=0):
            self.chat_id = chat_id
            self.storage = ChannelPeerRecoveryTests.FakeStorage()
            self.dialogs_called = False
            self.access_hash = access_hash

        async def get_dialogs(self):
            self.dialogs_called = True
            if self.chat_id is not None:
                await self.storage.update_peers(
                    [(self.chat_id, self.access_hash, "channel", None, None)]
                )
                yield SimpleNamespace(chat=SimpleNamespace(id=self.chat_id))

        async def resolve_peer(self, chat_id):
            peer = await self.storage.get_peer_by_id(chat_id)
            return InputPeerChannel(peer.access_hash)

    async def test_uses_active_account_hash_not_creator_account_mongo_hash(self):
        worker = object.__new__(__import__(
            "python_app.telegram_worker", fromlist=["HanimeNewWorker"]
        ).HanimeNewWorker)
        user = self.FakeClient(-1001234567890, 222222222)
        bot = self.FakeClient()
        worker.user = user
        worker.bot = bot

        sender, resolved_id, access_hash = await worker._prepare_channel_sender(
            "-1001234567890", prefer_user=True, access_hash=111111111
        )
        self.assertIs(sender, user)
        self.assertEqual(resolved_id, -1001234567890)
        self.assertEqual(access_hash, 222222222)
        self.assertEqual(user.storage.peers[-1001234567890], 222222222)
        self.assertTrue(user.dialogs_called)
        self.assertFalse(bot.dialogs_called)

    async def test_old_mapping_recovers_access_hash_from_active_account_dialogs(self):
        worker = object.__new__(__import__(
            "python_app.telegram_worker", fromlist=["HanimeNewWorker"]
        ).HanimeNewWorker)
        user = self.FakeClient(-1001234567890, 123456789)
        worker.user = user
        worker.bot = self.FakeClient()

        sender, resolved_id, access_hash = await worker._prepare_channel_sender(
            "-1001234567890", prefer_user=True
        )
        self.assertIs(sender, user)
        self.assertEqual(resolved_id, -1001234567890)
        self.assertEqual(access_hash, 123456789)
        self.assertTrue(user.dialogs_called)

    async def test_user_session_is_required_for_user_sender(self):
        worker = object.__new__(__import__(
            "python_app.telegram_worker", fromlist=["HanimeNewWorker"]
        ).HanimeNewWorker)
        worker.user = None
        worker.bot = self.FakeClient()
        with self.assertRaisesRegex(RuntimeError, "TELEGRAM_USER_SESSION"):
            await worker._prepare_channel_sender(
                "-1001234567890", prefer_user=True, access_hash=987654321
            )

    async def test_channel_not_visible_to_active_account_fails_clearly(self):
        worker = object.__new__(__import__(
            "python_app.telegram_worker", fromlist=["HanimeNewWorker"]
        ).HanimeNewWorker)
        worker.user = self.FakeClient()
        worker.bot = self.FakeClient()
        with self.assertRaisesRegex(RuntimeError, "not present"):
            await worker._prepare_channel_sender(
                "-1001234567890", prefer_user=True, access_hash=987654321
            )



class ParseModeUploadTests(unittest.IsolatedAsyncioTestCase):
    class FakeClient:
        def __init__(self):
            self.calls = []

        async def send_photo(self, *args, **kwargs):
            self.calls.append(("photo", args, kwargs))
            return True

        async def send_document(self, **kwargs):
            self.calls.append(("document", (), kwargs))
            return True

        async def send_video(self, **kwargs):
            self.calls.append(("video", (), kwargs))
            return True

    async def test_send_card_uses_pyrogram_html_enum(self):
        client = self.FakeClient()
        publisher = TelegramPublisher(client)
        result = await publisher.send_card(
            "-1001234567890", __import__("pathlib").Path("/tmp/card.jpg"),
            "<b>Episode</b>",
        )
        self.assertTrue(result)
        method, _, kwargs = client.calls[0]
        self.assertEqual(method, "photo")
        self.assertIs(kwargs["parse_mode"], ParseMode.HTML)

    async def test_send_document_uses_pyrogram_html_enum(self):
        import tempfile
        from pathlib import Path

        client = self.FakeClient()
        publisher = TelegramPublisher(client, client)
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "episode.mp4"
            video.write_bytes(b"fake-video")
            result = await publisher.send_video(
                "-1001234567890", video, "<b>Episode</b>", as_document=True,
                sender=client,
            )
        self.assertTrue(result)
        method, _, kwargs = client.calls[0]
        self.assertEqual(method, "document")
        self.assertIs(kwargs["parse_mode"], ParseMode.HTML)


class BulkDownloadSinglePassTests(unittest.IsolatedAsyncioTestCase):
    async def test_hentaihaven_failure_is_reported_without_watchhentai_fallback(self):
        from unittest.mock import AsyncMock
        from python_app.hentaihaven_provider import HentaiHavenError

        worker = object.__new__(
            __import__("python_app.telegram_worker", fromlist=["HanimeNewWorker"]).HanimeNewWorker
        )
        worker.hentaihaven = SimpleNamespace(
            download_resolved=AsyncMock(side_effect=HentaiHavenError("stream unavailable"))
        )
        worker.ffmpeg = SimpleNamespace(validate_episode_file=AsyncMock(return_value={}))
        with self.assertRaisesRegex(HentaiHavenError, "stream unavailable"):
            await worker._download_episode_once(
                "watchhentai:test-series-episode-1",
                {"episode_slug": "test-series-episode-1", "output_dir": "/tmp", "fallback": {}},
            )
        worker.hentaihaven.download_resolved.assert_awaited_once()

    async def test_hentaihaven_download_returns_valid_file(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import AsyncMock

        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "episode.mkv"
            target.write_bytes(b"x" * (2 * 1024 * 1024))
            worker = object.__new__(
                __import__("python_app.telegram_worker", fromlist=["HanimeNewWorker"]).HanimeNewWorker
            )
            worker.hentaihaven = SimpleNamespace(
                download_resolved=AsyncMock(return_value=target)
            )
            worker.ffmpeg = SimpleNamespace(validate_episode_file=AsyncMock(return_value={}))
            path, resolved = await worker._download_episode_once(
                "watchhentai:test-series-episode-1",
                {"episode_slug": "test-series-episode-1", "output_dir": folder, "fallback": {}},
            )
            self.assertEqual(path, target)
            self.assertEqual(resolved["fallback"]["media_source"], "HentaiHaven")
            worker.hentaihaven.download_resolved.assert_awaited_once()


class HentaiHavenRegressionTests(unittest.IsolatedAsyncioTestCase):
    def test_single_word_series_episode_slug_is_valid(self):
        title, number = HentaiHavenProvider.parse_episode_slug(
            "overflow-episode-4-id-01"
        )
        self.assertEqual(title, "overflow")
        self.assertEqual(number, 4)

    def test_multiword_series_episode_slug_is_valid(self):
        title, number = HentaiHavenProvider.parse_episode_slug(
            "the-lonely-snow-widow-and-the-cursed-ring-episode-7-uncensored-id-01"
        )
        self.assertEqual(title, "the lonely snow widow and the cursed ring")
        self.assertEqual(number, 7)

    async def test_download_resolved_returns_after_valid_download(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import AsyncMock, patch
        import python_app.hentaihaven_provider as provider_module

        with tempfile.TemporaryDirectory() as folder:
            video = Path(folder) / "real-episode.mp4"
            video.write_bytes(b"video" * 300000)
            provider = HentaiHavenProvider()
            provider.ffmpeg = SimpleNamespace(
                validate_episode_file=AsyncMock(return_value={"format": {"duration": "1200"}})
            )
            resolved = {
                "episode_number": 4,
                "output_dir": folder,
                "sources": [{
                    "url": "https://cdn.example/episode.m3u8",
                    "headers": {},
                    "label": "720p",
                }],
            }
            with patch.object(
                provider_module, "download_video", new=AsyncMock(return_value=video)
            ) as download:
                result = await provider.download_resolved(resolved)
            self.assertEqual(result, video)
            download.assert_awaited_once()


class WatchHentaiProviderTests(unittest.TestCase):
    def test_episode_key_round_trip(self):
        key = WatchHentaiProvider.episode_key("series-episode-3-id-01")
        self.assertEqual(key, "watchhentai:series-episode-3-id-01")
        self.assertEqual(
            WatchHentaiProvider.parse_key(key),
            "series-episode-3-id-01",
        )
        self.assertIsNotNone(KEY_RE.fullmatch(key))

    def test_invalid_episode_keys_are_rejected(self):
        for key in (
            "hh:series:1",
            "hanime:video-1",
            "watchhentai:bad slug",
            "watchhentai:",
        ):
            with self.assertRaises(ValueError):
                WatchHentaiProvider.parse_key(key)

    def test_normalizes_documented_search_items(self):
        rows = WatchHentaiProvider._normalize_search_rows({
            "items": [{
                "title": "Test Series",
                "url": "https://watchhentai.net/series/test-series-id-01/",
                "poster": "https://watchhentai.net/poster.jpg",
                "episodes": [{"number": 1}],
            }]
        })
        self.assertEqual(rows[0]["slug"], "test-series-id-01")
        self.assertEqual(rows[0]["title"], "Test Series")

    def test_collects_player_sources_and_rejects_site_page(self):
        sources = WatchHentaiProvider._collect_video_sources({
            "player": {
                "src": "https://cdn.example/episode.mp4",
                "type": "mp4",
                "sources": [
                    {
                        "src": "https://cdn.example/episode-1080p.mp4",
                        "type": "video/mp4",
                        "label": "1080p",
                    },
                    {
                        "src": "https://watchhentai.net/videos/episode-1-id-01/",
                        "type": "video/mp4",
                        "label": "fake",
                    },
                ],
            }
        })
        self.assertEqual(
            [item["src"] for item in sources],
            [
                "https://cdn.example/episode.mp4",
                "https://cdn.example/episode-1080p.mp4",
            ],
        )

    def test_quality_order_prefers_requested_then_nearest_lower(self):
        sources = [
            {"src": "https://cdn.example/1080.mp4", "label": "1080p"},
            {"src": "https://cdn.example/480.mp4", "label": "480p"},
            {"src": "https://cdn.example/720.mp4", "label": "720p"},
        ]
        ordered = WatchHentaiProvider._order_sources(sources, "720")
        self.assertEqual(
            [item["label"] for item in ordered],
            ["720p", "480p", "1080p"],
        )


class WatchHentaiAPITests(unittest.IsolatedAsyncioTestCase):
    async def test_search_normalizes_api_rows(self):
        provider = WatchHentaiProvider()
        async def fake_get(path, params=None):
            self.assertEqual(path, "/search")
            self.assertEqual(params, {"q": "test"})
            return {
                "items": [{
                    "title": "Test Series",
                    "url": "https://watchhentai.net/series/test-id-01/",
                }]
            }
        provider._get_json = fake_get
        rows = await provider.search("test")
        self.assertEqual(rows[0]["slug"], "test-id-01")

    async def test_series_returns_canonical_episode_slugs(self):
        provider = WatchHentaiProvider()
        async def fake_get(path, params=None):
            return {
                "title": "Test Series",
                "poster": "https://watchhentai.net/poster.jpg",
                "synopsis": "A useful synopsis for a test series.",
                "genres": [{"name": "Action"}],
                "episodes": [{
                    "number": 2,
                    "title": "Episode 2",
                    "url": "https://watchhentai.net/videos/test-series-episode-2-id-01/",
                }],
            }
        provider._get_json = fake_get
        series = await provider.series("test-series-id-01")
        self.assertEqual(series["episodes"][0]["number"], 2)
        self.assertEqual(
            series["episodes"][0]["slug"],
            "test-series-episode-2-id-01",
        )
        self.assertEqual(series["genres"], ["Action"])

    async def test_watch_uses_direct_player_sources_before_download_fallback(self):
        provider = WatchHentaiProvider()
        calls = []
        async def fake_get(path, params=None):
            calls.append(path)
            return {
                "title": "Test Series – Episode 1",
                "seriesTitle": "Test Series",
                "episodeTitle": "Episode 1",
                "seriesPoster": "https://watchhentai.net/poster.jpg",
                "player": {
                    "src": "https://cdn.example/test.mp4",
                    "type": "mp4",
                    "sources": [{
                        "src": "https://cdn.example/test-720p.mp4",
                        "type": "video/mp4",
                        "label": "720p",
                    }],
                },
            }
        provider._get_json = fake_get
        episode = await provider.watch("test-series-episode-1-id-01")
        self.assertEqual(calls, ["/watch/test-series-episode-1-id-01"])
        self.assertTrue(
            any(source["src"].endswith("test-720p.mp4") for source in episode["sources"])
        )

    async def test_download_api_is_used_when_watch_api_has_no_media(self):
        provider = WatchHentaiProvider()
        calls = []
        async def fake_get(path, params=None):
            calls.append(path)
            if path.startswith("/watch/"):
                return {"title": "Test Series", "player": {"sources": []}}
            return {
                "title": "Test Series",
                "sources": [{
                    "url": "https://cdn.example/test-720p.mp4",
                    "label": "720p",
                }],
            }
        provider._get_json = fake_get
        episode = await provider.watch("test-series-episode-1-id-01")
        self.assertEqual(
            calls,
            [
                "/watch/test-series-episode-1-id-01",
                "/download/test-series-episode-1-id-01",
            ],
        )
        self.assertEqual(len(episode["sources"]), 1)


class StaleUploadLeaseTests(unittest.IsolatedAsyncioTestCase):
    class FakeJobs:
        def __init__(self, row):
            self.row = row
            self.query = None
            self.update = None

        async def find_one(self, query):
            return self.row

        async def find_one_and_update(self, query, update, return_document=None):
            self.query = query
            self.update = update
            return {**self.row, "status": "processing"}

        async def update_one(self, query, update):
            self.query = query
            self.update = update
            return SimpleNamespace(modified_count=1)

    async def test_live_processing_job_heartbeat_refreshes_lease(self):
        from datetime import datetime, timezone
        from python_app.database import Database

        jobs = self.FakeJobs({
            "_id": "job-heartbeat", "slug": "watchhentai:series:heartbeat",
            "status": "processing", "updatedAt": datetime.now(timezone.utc),
        })
        db = object.__new__(Database)
        db.jobs = jobs
        await db.touch_job("watchhentai:series:heartbeat")
        self.assertEqual(
            jobs.update,
            {"$set": {"updatedAt": jobs.update["$set"]["updatedAt"]}},
        )
        self.assertIsNotNone(jobs.update["$set"]["updatedAt"].tzinfo)


    async def test_stale_processing_job_is_reclaimed_atomically(self):
        from datetime import datetime, timedelta, timezone
        from python_app.database import Database

        stale = datetime.now(timezone.utc) - timedelta(hours=13)
        jobs = self.FakeJobs({
            "_id": "job-1", "slug": "watchhentai:series:1",
            "status": "processing", "updatedAt": stale,
        })
        db = object.__new__(Database)
        db.jobs = jobs
        result = await db.claim_job("watchhentai:series:1", 123)
        self.assertEqual(result["status"], "processing")
        self.assertEqual(jobs.query["status"], "processing")
        self.assertIn("$lte", jobs.query["updatedAt"])
        self.assertEqual(jobs.update["$inc"]["attempts"], 1)

    async def test_naive_mongo_utc_timestamp_is_normalized_before_comparison(self):
        from datetime import datetime, timedelta, timezone
        from python_app.database import Database

        stale = (datetime.now(timezone.utc) - timedelta(hours=13)).replace(tzinfo=None)
        jobs = self.FakeJobs({
            "_id": "job-naive", "slug": "watchhentai:series:naive",
            "status": "processing", "updatedAt": stale,
        })
        db = object.__new__(Database)
        db.jobs = jobs
        result = await db.claim_job("watchhentai:series:naive", 123)
        self.assertEqual(result["status"], "processing")
        self.assertEqual(jobs.query["status"], "processing")

    async def test_naive_recent_timestamp_is_not_stolen(self):
        from datetime import datetime, timezone
        from python_app.database import Database

        recent = datetime.now(timezone.utc).replace(tzinfo=None)
        jobs = self.FakeJobs({
            "_id": "job-naive-recent", "slug": "watchhentai:series:naive-recent",
            "status": "processing", "updatedAt": recent,
        })
        db = object.__new__(Database)
        db.jobs = jobs
        with self.assertRaisesRegex(RuntimeError, "already being processed"):
            await db.claim_job("watchhentai:series:naive-recent", 123)

    async def test_recent_processing_job_is_not_stolen(self):
        from datetime import datetime, timezone
        from python_app.database import Database

        jobs = self.FakeJobs({
            "_id": "job-2", "slug": "watchhentai:series:2",
            "status": "processing", "updatedAt": datetime.now(timezone.utc),
        })
        db = object.__new__(Database)
        db.jobs = jobs
        with self.assertRaisesRegex(RuntimeError, "already being processed"):
            await db.claim_job("watchhentai:series:2", 123)
        self.assertIsNone(jobs.query)


class EpisodeCallbackTokenTests(unittest.TestCase):
    def test_episode_callback_token_is_short_and_resolves_to_slug(self):
        worker = object.__new__(HanimeNewWorker)
        worker._episode_tokens = {}
        slug = "an-episode-with-a-long-watchhentai-api-slug-id-01"
        token = worker._episode_token(slug)
        self.assertEqual(len(token), 12)
        self.assertEqual(worker._episode_slug_from_token(token), slug)

    def test_expired_episode_callback_token_fails_clearly(self):
        worker = object.__new__(HanimeNewWorker)
        worker._episode_tokens = {}
        with self.assertRaisesRegex(ValueError, "selection expired"):
            worker._episode_slug_from_token("0123456789ab")
