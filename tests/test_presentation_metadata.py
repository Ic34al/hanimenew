from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from PIL import Image

from python_app import metadata as metadata_module
from python_app.cards import make_episode_card, make_video_thumb, _brand_logo
from python_app.metadata import clean_series_title, enrich_metadata
from python_app.presentation import build_info_caption, build_video_caption


def mal_search_row(title="Kanojo no Tomodachi", synopsis=""):
    return {
        "data": [{
            "node": {
                "id": 12345,
                "title": title,
                "synopsis": synopsis,
                "alternative_titles": {
                    "en": title, "ja": "彼女の友達", "synonyms": [],
                },
            }
        }]
    }


def mal_detail(**overrides):
    data = {
        "id": 12345,
        "title": "Kanojo no Tomodachi",
        "main_picture": {
            "large": "https://cdn.myanimelist.net/images/anime/123/456789l.jpg",
            "medium": "https://cdn.myanimelist.net/images/anime/123/456789m.jpg",
        },
        "synopsis": "A real MyAnimeList synopsis for a fictional test series, with a complete description long enough to be meaningful.",
        "genres": [{"name": "Drama"}, {"name": "Romance"}],
        "start_date": "2023-04-01",
        "num_episodes": 8,
        "status": "finished_airing",
        "studios": [{"name": "Studio Example"}],
        "mean": 7.4,
        "media_type": "ona",
    }
    data.update(overrides)
    return data


class MyAnimeListSourcePolicyTests(unittest.IsolatedAsyncioTestCase):
    async def test_mal_owns_poster_and_catalogue_metadata(self):
        current = {
            "title": "Kanojo no Tomodachi",
            "poster": "https://hentaihaven.example/provider-poster.jpg",
            "thumbnail": "https://hentaihaven.example/provider-thumb.jpg",
            "synopsis": "A HentaiHaven synopsis that must not override MAL when MAL has one.",
            "genres": ["Provider Genre"],
            "rating": 9.9,
            "year": 1999,
            "studio": "Provider Studio",
            "total_episodes": 1,
            "status": "Provider Status",
        }
        with patch.object(metadata_module, "_mal_get_json", new=AsyncMock(
            side_effect=[mal_search_row(), mal_detail()]
        )) as request:
            result = await enrich_metadata(current, "test-mal-client-id")
        self.assertEqual(request.await_count, 2)
        self.assertEqual(result["poster"], "https://cdn.myanimelist.net/images/anime/123/456789l.jpg")
        self.assertEqual(result["title"], "Kanojo no Tomodachi")
        self.assertEqual(result["genres"], ["Drama", "Romance"])
        self.assertEqual(result["rating"], 7.4)
        self.assertEqual(result["year"], 2023)
        self.assertEqual(result["studio"], "Studio Example")
        self.assertEqual(result["total_episodes"], 8)
        self.assertEqual(result["status"], "Finished Airing")
        self.assertEqual(result["type"], "ONA")
        self.assertIn("MyAnimeList synopsis", result["synopsis"])

    async def test_hentaihaven_fills_synopsis_only_when_mal_synopsis_missing(self):
        fallback = "HentaiHaven official series synopsis used only because MAL has no synopsis available for this entry."
        result = await enrich_metadata({
            "title": "Kanojo no Tomodachi",
            "poster": "https://hentaihaven.example/not-allowed.jpg",
            "genres": ["Provider Genre"],
            "rating": 9.9,
            "synopsis": fallback,
        }, "")
        self.assertEqual(result["synopsis"], fallback)
        self.assertEqual(result["poster"], "")
        self.assertEqual(result["genres"], [])
        self.assertIsNone(result["rating"])
        self.assertIsNone(result["year"])
        self.assertEqual(result["studio"], "")

    async def test_mal_empty_synopsis_uses_hentaihaven_but_never_provider_poster(self):
        fallback = "The HentaiHaven series description is the sole synopsis fallback when the MyAnimeList entry has no description."
        with patch.object(metadata_module, "_mal_get_json", new=AsyncMock(
            side_effect=[mal_search_row(synopsis=""), mal_detail(synopsis="", main_picture={})]
        )):
            result = await enrich_metadata({
                "title": "Kanojo no Tomodachi",
                "poster": "https://hentaihaven.example/provider.jpg",
                "genres": ["Must Not Be Copied"],
                "synopsis": fallback,
            }, "test-mal-client-id")
        self.assertEqual(result["synopsis"], fallback)
        self.assertEqual(result["poster"], "")
        self.assertEqual(result["genres"], ["Drama", "Romance"])

    async def test_unmatched_mal_title_does_not_copy_hentaihaven_metadata(self):
        current = {
            "title": "A Completely Different Provider Title",
            "poster": "https://hentaihaven.example/provider.jpg",
            "genres": ["Provider Genre"],
            "rating": 8.8,
            "synopsis": "A valid HentaiHaven synopsis may be used only in the synopsis field.",
        }
        with patch.object(metadata_module, "_mal_get_json", new=AsyncMock(
            return_value=mal_search_row("Unrelated Anime")
        )):
            result = await enrich_metadata(current, "test-mal-client-id")
        self.assertEqual(result["poster"], "")
        self.assertEqual(result["genres"], [])
        self.assertIsNone(result["rating"])
        self.assertEqual(result["synopsis"], current["synopsis"])

    async def test_clean_series_title_removes_episode_and_release_suffixes(self):
        self.assertEqual(
            clean_series_title("Kanojo-no-Tomodachi-episode-05-uncensored-id-01"),
            "Kanojo no Tomodachi",
        )


class CaptionStyleTests(unittest.TestCase):
    def test_info_caption_uses_bold_quote_blocks_and_real_newlines(self):
        caption = build_info_caption({
            "title": "Kanojo no Tomodachi",
            "season": "Season 1",
            "type": "ONA",
            "genres": ["Drama", "Romance"],
            "rating": 7.4,
            "status": "Finished Airing",
            "total_episodes": 8,
            "studio": "Studio Example",
            "synopsis": "A complete synopsis long enough to be shown in the expandable quote area and tested for real line breaks.",
        }, "Fallback title", "Episode 5")
        self.assertIn("<blockquote><b>❝ Kanojo no Tomodachi ❞</b></blockquote>", caption)
        self.assertIn("<b>Rating:</b> 7.4/10", caption)
        self.assertIn("<blockquote expandable><b>Synopsis:</b>", caption)
        self.assertIn("\n", caption)
        self.assertNotIn("\\n", caption)

    def test_video_caption_matches_hanime_format_and_real_newline(self):
        caption = build_video_caption(
            {"title": "Kanojo no Tomodachi"},
            "Fallback title",
            "Episode 5",
            "Ongoing_Anime_Time",
        )
        self.assertEqual(
            caption,
            "<b>Kanojo no Tomodachi Episode 05 [Hanime]</b>\n"
            "<b>[Join: @Ongoing_Anime_Time]</b>",
        )
        self.assertNotIn("\\n", caption)


class ReferenceEpisodeCardTests(unittest.IsolatedAsyncioTestCase):
    async def test_card_and_video_thumb_share_reference_artwork_and_logo(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            card = directory / "episode-card.jpg"
            video = directory / "episode.mkv"
            thumb = directory / "telegram-thumbnail.jpg"
            await make_episode_card(
                "Kanojo no Tomodachi",
                "Episode 5",
                None,
                card,
                synopsis="A meaningful HentaiHaven synopsis fallback for this rendering test.",
                genres=["Drama", "Romance"],
                rating=7.4,
                year=2023,
                studio="Studio Example",
                total_episodes=8,
                status="Finished Airing",
            )
            self.assertIsNotNone(_brand_logo())
            with Image.open(card) as image:
                self.assertEqual(image.size, (1920, 1080))
            self.assertEqual(await make_video_thumb(video, thumb), thumb)
            with Image.open(thumb) as image:
                self.assertEqual(image.size, (320, 180))
            self.assertLess(thumb.stat().st_size, 200 * 1024)
