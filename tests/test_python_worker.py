from __future__ import annotations

import unittest

from types import SimpleNamespace


from python_app.aniworld_provider import AniWorldHentaiHavenProvider
from python_app.telegram_worker import KEY_RE



class ChannelPeerRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_saved_mapping_prefers_user_session_and_warms_peer(self):
        class FakeClient:
            def __init__(self, chat_id):
                self.chat_id = chat_id
                self.dialogs_called = False

            async def get_dialogs(self):
                self.dialogs_called = True
                yield SimpleNamespace(chat=SimpleNamespace(id=self.chat_id))

            async def get_chat(self, chat_id):
                raise AssertionError("get_chat should not be needed after dialog cache warmup")

        worker = object.__new__(__import__(
            "python_app.telegram_worker", fromlist=["HanimeNewWorker"]
        ).HanimeNewWorker)
        user = FakeClient(-1001234567890)
        bot = FakeClient(-1001234567890)
        worker.user = user
        worker.bot = bot

        sender, resolved_id = await worker._prepare_channel_sender(
            "-1001234567890", prefer_user=True
        )
        self.assertIs(sender, user)
        self.assertEqual(resolved_id, -1001234567890)
        self.assertTrue(user.dialogs_called)
        self.assertFalse(bot.dialogs_called)

    async def test_unresolvable_channel_returns_actionable_error(self):
        class FakeClient:
            async def get_dialogs(self):
                if False:
                    yield None

            async def get_chat(self, chat_id):
                raise ValueError("PEER_ID_INVALID")

        worker = object.__new__(__import__(
            "python_app.telegram_worker", fromlist=["HanimeNewWorker"]
        ).HanimeNewWorker)
        worker.user = FakeClient()
        worker.bot = FakeClient()
        with self.assertRaisesRegex(RuntimeError, "still a member/admin"):
            await worker._prepare_channel_sender("-1001234567890", prefer_user=True)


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
