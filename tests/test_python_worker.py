from __future__ import annotations

import unittest

from types import SimpleNamespace


class InputPeerChannel:
    def __init__(self, access_hash):
        self.access_hash = access_hash


from python_app.aniworld_provider import AniWorldHentaiHavenProvider, ProviderError
from pyrogram.enums import ParseMode
from python_app.uploader import TelegramPublisher
from python_app.telegram_worker import KEY_RE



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
    async def test_download_is_attempted_once_without_refresh(self):
        import tempfile

        class FakeProvider:
            def __init__(self):
                self.download_calls = 0

            async def download(self, episode):
                self.download_calls += 1
                raise RuntimeError("source mirror fetch failed")

        with tempfile.TemporaryDirectory() as folder:
            provider = FakeProvider()
            worker = object.__new__(
                __import__("python_app.telegram_worker", fromlist=["HanimeNewWorker"]).HanimeNewWorker
            )
            worker.provider = provider
            with self.assertRaisesRegex(RuntimeError, "HentaiHaven download failed"):
                await worker._download_episode_once(
                    "hh:test-series:1", {"episode": object()}
                )
            self.assertEqual(provider.download_calls, 1)

    async def test_download_returns_valid_file_on_first_attempt(self):
        import tempfile
        from pathlib import Path

        class FakeProvider:
            def __init__(self, target):
                self.target = target
                self.download_calls = 0

            async def download(self, episode):
                self.download_calls += 1
                self.target.write_bytes(b"x" * 2048)
                return self.target

        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "episode.mkv"
            provider = FakeProvider(target)
            worker = object.__new__(
                __import__("python_app.telegram_worker", fromlist=["HanimeNewWorker"]).HanimeNewWorker
            )
            worker.provider = provider
            path, resolved = await worker._download_episode_once(
                "hh:test-series:1", {"episode": object(), "title": "Test"}
            )
            self.assertEqual(path, target)
            self.assertEqual(resolved["title"], "Test")
            self.assertEqual(provider.download_calls, 1)


class HentaiHavenDownloadPayloadContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_worker_passes_full_resolved_payload_to_provider(self):
        class FakeProvider:
            def __init__(self, target):
                self.target = target
                self.received = None

            async def download(self, payload):
                self.received = payload
                self.target.write_bytes(b"x" * 2048)
                return self.target

        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "episode.mp4"
            provider = FakeProvider(target)
            worker = object.__new__(
                __import__("python_app.telegram_worker", fromlist=["HanimeNewWorker"]).HanimeNewWorker
            )
            worker.provider = provider
            resolved = {
                "episode": SimpleNamespace(),
                "output_dir": folder,
                "title": "Test",
            }
            path, returned = await worker._download_episode_once(
                "hh:test-series:1", resolved
            )
            self.assertEqual(path, target)
            self.assertIs(returned, resolved)
            self.assertIs(provider.received, resolved)


class CanonicalBulkEpisodeResolutionTests(unittest.TestCase):
    def test_bulk_mirror_url_is_not_used_as_episode_constructor_url(self):
        import sys
        import types
        from pathlib import Path
        from unittest.mock import patch

        episode = SimpleNamespace(
            episode_number=1,
            series_title="Test Series",
            description="",
            poster_url="",
            genres=[],
            url="https://hentaihaven.xxx/watch/test/episode-1/",
        )
        calls = []
        constructor_kwargs = []

        class FakeSeries:
            def __init__(self, url, **kwargs):
                calls.append(url)
                constructor_kwargs.append(kwargs)
                self.episodes = [episode]

        class ForbiddenEpisode:
            def __init__(self, *args, **kwargs):
                raise AssertionError("mirror episode URL must not be used directly")

        fake_models = types.ModuleType("aniworld.models")
        fake_models.HentaiHavenSeries = FakeSeries
        fake_models.HentaiHavenEpisode = ForbiddenEpisode
        fake_aniworld = types.ModuleType("aniworld")
        fake_aniworld.__path__ = []

        with patch.dict("os.environ", {}, clear=True), patch.dict(sys.modules, {
            "aniworld": fake_aniworld,
            "aniworld.models": fake_models,
        }):
            resolved = AniWorldHentaiHavenProvider._resolve_sync(
                "hh:test:1",
                Path("/tmp"),
                episode_url="https://myriver.top/theme/hnt/test/rcu/f",
            )
            self.assertNotIn("ANIWORLD_PROVIDER", __import__("os").environ)
            self.assertNotIn("ANIWORLD_PROVIDER_FALLBACK_ORDER", __import__("os").environ)

        self.assertEqual(calls, ["https://hentaihaven.xxx/watch/test/"])
        self.assertEqual(constructor_kwargs[0]["selected_provider"], "HentaiHaven")
        self.assertIs(resolved["episode"], episode)




class HentaiHavenStreamSourceTests(unittest.TestCase):
    def test_api_sources_replace_html_indexable_source_and_keep_fallbacks(self):
        import sys
        import types
        from unittest.mock import patch

        class FakeResponse:
            def json(self):
                return {
                    "data": {
                        "sources": [
                            {"src": "https://mirror.example/theme/hnt/show/rcu/f_000.html"},
                            {"src": "https://cdn.example/episode/master.m3u8?token=one"},
                        ],
                        "fallbackSources": [
                            {"src": "https://backup.example/episode/master.m3u8?token=two"},
                            {"src": "https://cdn.example/episode/master.m3u8?token=one"},
                        ],
                    }
                }

        calls = []
        episode_module = types.ModuleType("aniworld.models.hentaihaven.episode")
        episode_module.STREAM_API = "https://hentaihaven.xxx/api/stream/"
        http_module = types.ModuleType("aniworld.models.hentai_tv.http")

        def fake_post(url, **kwargs):
            calls.append((url, kwargs["json"]))
            return FakeResponse()

        http_module.post_response = fake_post
        model = SimpleNamespace(
            _player={
                "slug": "taboo-charming-mother4",
                "permalink": "/watch/taboo-charming-mother/episode-4",
                "poster": "https://hentaihaven.xxx/poster.jpg",
                "indexableSource": "https://myriver.top/theme/hnt/taboo-charming-mother4/rcu/f_000.html",
            },
            url="https://hentaihaven.xxx/watch/taboo-charming-mother/episode-4",
        )
        with patch.dict(sys.modules, {
            "aniworld.models.hentaihaven.episode": episode_module,
            "aniworld.models.hentai_tv.http": http_module,
        }):
            candidates = AniWorldHentaiHavenProvider._stream_candidates(model)

        self.assertEqual(
            candidates,
            [
                "https://cdn.example/episode/master.m3u8?token=one",
                "https://backup.example/episode/master.m3u8?token=two",
            ],
        )
        self.assertEqual(calls[0][0], episode_module.STREAM_API)
        self.assertEqual(calls[0][1]["slug"], "taboo-charming-mother4")



    def test_probe_rejects_redirected_html_mirror_page(self):
        import sys
        import types
        from unittest.mock import patch

        class FakeResponse:
            url = "https://eng-terragona.top/theme/hnt/show/rcu/f_000.html"
            headers = {"Content-Type": "text/html; charset=utf-8"}
            def iter_content(self, chunk_size):
                yield b"<!doctype html><html><body>mirror error</body></html>"
            def close(self):
                pass

        http_module = types.ModuleType("aniworld.models.hentai_tv.http")
        http_module.get_response = lambda *args, **kwargs: FakeResponse()
        with patch.dict(sys.modules, {"aniworld.models.hentai_tv.http": http_module}):
            with self.assertRaisesRegex(ProviderError, "redirected to an HTML page"):
                AniWorldHentaiHavenProvider._probe_media_url(
                    "https://master-lengs.org/redirect?id=episode"
                )

    def test_probe_accepts_redirected_hls_media_url(self):
        import sys
        import types
        from unittest.mock import patch

        class FakeResponse:
            url = "https://cdn.example/media/master.m3u8?token=ok"
            headers = {"Content-Type": "application/vnd.apple.mpegurl"}
            def iter_content(self, chunk_size):
                yield b"#EXTM3U\\n#EXT-X-VERSION:3\\n"
            def close(self):
                pass

        http_module = types.ModuleType("aniworld.models.hentai_tv.http")
        http_module.get_response = lambda *args, **kwargs: FakeResponse()
        with patch.dict(sys.modules, {"aniworld.models.hentai_tv.http": http_module}):
            self.assertEqual(
                AniWorldHentaiHavenProvider._probe_media_url(
                    "https://redirect.example/start"
                ),
                "https://cdn.example/media/master.m3u8?token=ok",
            )

    def test_stream_api_failure_is_clear_when_only_indexable_url_is_html(self):
        import sys
        import types
        from unittest.mock import patch

        class BrokenResponse:
            def json(self):
                raise ValueError("invalid JSON")

        episode_module = types.ModuleType("aniworld.models.hentaihaven.episode")
        episode_module.STREAM_API = "https://hentaihaven.xxx/api/stream/"
        http_module = types.ModuleType("aniworld.models.hentai_tv.http")
        http_module.post_response = lambda *args, **kwargs: BrokenResponse()
        model = SimpleNamespace(
            _player={
                "slug": "taboo-charming-mother4",
                "indexableSource": "https://myriver.top/theme/hnt/show/rcu/f_000.html",
            },
            url="https://hentaihaven.xxx/watch/taboo-charming-mother/",
        )
        with patch.dict(sys.modules, {
            "aniworld.models.hentaihaven.episode": episode_module,
            "aniworld.models.hentai_tv.http": http_module,
        }):
            with self.assertRaisesRegex(ProviderError, "HTML indexableSource"):
                AniWorldHentaiHavenProvider._stream_candidates(model)

    def test_download_tries_each_direct_source_once_until_one_creates_a_video(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from aniworld.models.common import common as common_module

        class FakeModel:
            def __init__(self, path):
                self._episode_path = path
                self.url = "https://hentaihaven.xxx/watch/example/episode-1"
                self.__dict__["stream_url"] = None
                self.calls = []

            def _clear_stream_url_cache(self):
                self.__dict__.pop("stream_url", None)

            def download(self):
                # The dead first source is rejected by preflight, so FFmpeg's
                # downloader is only invoked for the already-validated second URL.
                self.calls.append(self.__dict__["stream_url"])
                self._episode_path.parent.mkdir(parents=True, exist_ok=True)
                self._episode_path.write_bytes(b"x" * 2048)

        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "episode.mkv"
            model = FakeModel(target)
            original_single_attempt = common_module.SINGLE_ATTEMPT_PROVIDERS
            try:
                with patch.object(
                    AniWorldHentaiHavenProvider,
                    "_stream_candidates",
                    return_value=[
                        "https://dead.example/video/master.m3u8",
                        "https://working.example/video/master.m3u8",
                    ],
                ), patch.object(
                    AniWorldHentaiHavenProvider,
                    "_probe_media_url",
                    side_effect=[
                        OSError("DNS lookup failed"),
                        "https://working.example/video/master.m3u8",
                    ],
                ):
                    result = AniWorldHentaiHavenProvider._download_sync({
                        "episode": model, "output_dir": folder,
                    })

                self.assertEqual(result, target)
                self.assertEqual(len(model.calls), 1)
                self.assertIn("HentaiHaven", common_module.SINGLE_ATTEMPT_PROVIDERS)
            finally:
                common_module.SINGLE_ATTEMPT_PROVIDERS = original_single_attempt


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
            "_id": "job-heartbeat", "slug": "hh:series:heartbeat",
            "status": "processing", "updatedAt": datetime.now(timezone.utc),
        })
        db = object.__new__(Database)
        db.jobs = jobs
        await db.touch_job("hh:series:heartbeat")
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
            "_id": "job-1", "slug": "hh:series:1",
            "status": "processing", "updatedAt": stale,
        })
        db = object.__new__(Database)
        db.jobs = jobs
        result = await db.claim_job("hh:series:1", 123)
        self.assertEqual(result["status"], "processing")
        self.assertEqual(jobs.query["status"], "processing")
        self.assertIn("$lte", jobs.query["updatedAt"])
        self.assertEqual(jobs.update["$inc"]["attempts"], 1)

    async def test_naive_mongo_utc_timestamp_is_normalized_before_comparison(self):
        from datetime import datetime, timedelta, timezone
        from python_app.database import Database

        stale = (datetime.now(timezone.utc) - timedelta(hours=13)).replace(tzinfo=None)
        jobs = self.FakeJobs({
            "_id": "job-naive", "slug": "hh:series:naive",
            "status": "processing", "updatedAt": stale,
        })
        db = object.__new__(Database)
        db.jobs = jobs
        result = await db.claim_job("hh:series:naive", 123)
        self.assertEqual(result["status"], "processing")
        self.assertEqual(jobs.query["status"], "processing")

    async def test_naive_recent_timestamp_is_not_stolen(self):
        from datetime import datetime, timezone
        from python_app.database import Database

        recent = datetime.now(timezone.utc).replace(tzinfo=None)
        jobs = self.FakeJobs({
            "_id": "job-naive-recent", "slug": "hh:series:naive-recent",
            "status": "processing", "updatedAt": recent,
        })
        db = object.__new__(Database)
        db.jobs = jobs
        with self.assertRaisesRegex(RuntimeError, "already being processed"):
            await db.claim_job("hh:series:naive-recent", 123)

    async def test_recent_processing_job_is_not_stolen(self):
        from datetime import datetime, timezone
        from python_app.database import Database

        jobs = self.FakeJobs({
            "_id": "job-2", "slug": "hh:series:2",
            "status": "processing", "updatedAt": datetime.now(timezone.utc),
        })
        db = object.__new__(Database)
        db.jobs = jobs
        with self.assertRaisesRegex(RuntimeError, "already being processed"):
            await db.claim_job("hh:series:2", 123)
        self.assertIsNone(jobs.query)
