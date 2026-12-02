from __future__ import annotations

import base64
import unittest

from python_app.telegram_worker import KEY_RE
from python_app.database import Database


class EpisodeKeyTests(unittest.TestCase):
    def test_watchhentai_key(self):
        self.assertIsNotNone(KEY_RE.fullmatch("watchhentai:episode-01"))

    def test_hanime_key(self):
        self.assertIsNotNone(KEY_RE.fullmatch("hanime:video-slug_01"))

    def test_hentaihaven_readable_path(self):
        self.assertIsNotNone(KEY_RE.fullmatch("hh:series-slug/episode-01"))

    def test_hentaihaven_base64_id(self):
        encoded = base64.b64encode(b"series-slug/episode-01").decode()
        self.assertIsNotNone(KEY_RE.fullmatch("hh:" + encoded))

    def test_rejects_unknown_provider(self):
        self.assertIsNone(KEY_RE.fullmatch("anime:season-1-episode-1"))


class MongoDatabaseConfigTests(unittest.TestCase):
    def test_uri_without_database_uses_safe_default(self):
        db = Database("mongodb://127.0.0.1:27017")
        try:
            self.assertEqual(db.db.name, "test")
        finally:
            db.client.close()


if __name__ == "__main__":
    unittest.main()
