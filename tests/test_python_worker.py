from __future__ import annotations

import unittest

from types import SimpleNamespace


class InputPeerChannel:
    def __init__(self, access_hash):
        self.access_hash = access_hash


from python_app.aniworld_provider import AniWorldHentaiHavenProvider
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


class BulkDownloadRetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_download_retries_with_fresh_episode_resolution(self):
        import tempfile
        from pathlib import Path

        class FakeProvider:
            def __init__(self):
                self.resolve_calls = 0
                self.download_calls = 0

            async def resolve(self, key, workdir, episode_url=None):
                self.resolve_calls += 1
                return {
                    "episode": object(),
                    "title": "Test Series",
                    "fallback": {"episode_label": "Episode 1"},
                }

            async def download(self, episode):
                self.download_calls += 1
                if self.download_calls < 3:
                    raise RuntimeError("temporary source fetch failure")
                target = Path(workdir) / "episode.mkv"
                target.write_bytes(b"x" * 2048)
                return target

        with tempfile.TemporaryDirectory() as folder:
            workdir = Path(folder)
            provider = FakeProvider()
            worker = object.__new__(
                __import__("python_app.telegram_worker", fromlist=["HanimeNewWorker"]).HanimeNewWorker
            )
            worker.provider = provider
            async def report(_stage):
                return None

            initial = {
                "episode": object(),
                "title": "Test Series",
                "fallback": {"episode_label": "Episode 1"},
            }
            path, refreshed = await worker._download_episode_with_refresh(
                "hh:test-series:1", workdir, initial, report
            )
            self.assertTrue(path.is_file())
            self.assertEqual(provider.download_calls, 3)
            self.assertEqual(provider.resolve_calls, 2)
            self.assertEqual(refreshed["title"], "Test Series")

    async def test_download_reports_final_error_after_all_attempts(self):
        import tempfile
        from pathlib import Path

        class FakeProvider:
            def __init__(self):
                self.resolve_calls = 0

            async def resolve(self, key, workdir, episode_url=None):
                self.resolve_calls += 1
                return {"episode": object(), "title": "Test", "fallback": {}}

            async def download(self, episode):
                raise RuntimeError("source host unavailable")

        with tempfile.TemporaryDirectory() as folder:
            provider = FakeProvider()
            worker = object.__new__(
                __import__("python_app.telegram_worker", fromlist=["HanimeNewWorker"]).HanimeNewWorker
            )
            worker.provider = provider
            async def report(_stage):
                return None
            initial = {"episode": object(), "title": "Test", "fallback": {}}
            with self.assertRaisesRegex(RuntimeError, "after 3 fresh-source attempts"):
                await worker._download_episode_with_refresh(
                    "hh:test-series:1", Path(folder), initial, report
                )
            self.assertEqual(provider.resolve_calls, 2)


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
