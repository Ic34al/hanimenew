from __future__ import annotations

import unittest

from types import SimpleNamespace


from python_app.aniworld_provider import AniWorldHentaiHavenProvider
from python_app.telegram_worker import KEY_RE



class ChannelPeerRecoveryTests(unittest.IsolatedAsyncioTestCase):
    class FakeStorage:
        def __init__(self):
            self.peers = {}
            self.update_calls = []

        async def update_peers(self, peers):
            self.update_calls.append(peers)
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

    async def test_mongo_access_hash_seeds_user_session_peer_cache(self):
        worker = object.__new__(__import__(
            "python_app.telegram_worker", fromlist=["HanimeNewWorker"]
        ).HanimeNewWorker)
        user = self.FakeClient()
        bot = self.FakeClient()
        worker.user = user
        worker.bot = bot

        sender, resolved_id, access_hash = await worker._prepare_channel_sender(
            "-1001234567890", prefer_user=True, access_hash=987654321
        )
        self.assertIs(sender, user)
        self.assertEqual(resolved_id, -1001234567890)
        self.assertEqual(access_hash, 987654321)
        self.assertEqual(user.storage.peers[-1001234567890], 987654321)
        self.assertFalse(user.dialogs_called)
        self.assertFalse(bot.dialogs_called)

    async def test_old_mapping_recovers_access_hash_from_dialogs(self):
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

    async def test_user_session_is_required_for_user_created_private_channel(self):
        worker = object.__new__(__import__(
            "python_app.telegram_worker", fromlist=["HanimeNewWorker"]
        ).HanimeNewWorker)
        worker.user = None
        worker.bot = self.FakeClient()
        with self.assertRaisesRegex(RuntimeError, "TELEGRAM_USER_SESSION"):
            await worker._prepare_channel_sender(
                "-1001234567890", prefer_user=True, access_hash=987654321
            )

    async def test_old_mapping_without_peer_in_dialogs_fails_with_repair_message(self):
        worker = object.__new__(__import__(
            "python_app.telegram_worker", fromlist=["HanimeNewWorker"]
        ).HanimeNewWorker)
        worker.user = self.FakeClient()
        worker.bot = self.FakeClient()
        with self.assertRaisesRegex(RuntimeError, "access hash"):
            await worker._prepare_channel_sender(
                "-1001234567890", prefer_user=True
            )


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
