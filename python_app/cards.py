from __future__ import annotations

import base64
import io
import re
from pathlib import Path

import aiohttp
from PIL import Image, ImageDraw, ImageFont, ImageOps

from .brand_asset import LOGO_JPEG_B64

LAYOUT_WIDTH = 1280
LAYOUT_HEIGHT = 720
OUTPUT_WIDTH = 1920
OUTPUT_HEIGHT = 1080
POSTER_WIDTH = 500
PURPLE = (112, 34, 184)
PANEL = (250, 248, 255)
INK = (33, 16, 62)


def _font(size: int, bold: bool = False):
    paths = (
        ["/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "DejaVuSans-Bold.ttf"]
        if bold else
        ["/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "DejaVuSans.ttf"]
    )
    for path in paths:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    return ImageFont.load_default()


def _clean_text(value: object) -> str:
    text = str(value or "").replace("\\n", " ").replace("\r", " ").replace("\n", " ")
    return re.sub(r"\s+", " ", text).strip()


def _wrap(draw: ImageDraw.ImageDraw, value: object, font, max_width: int, max_lines: int) -> list[str]:
    words = _clean_text(value).split()
    lines: list[str] = []
    current = ""
    for word in words:
        candidate = f"{current} {word}".strip()
        if not current or draw.textbbox((0, 0), candidate, font=font)[2] <= max_width:
            current = candidate
        else:
            lines.append(current)
            current = word
        if len(lines) >= max_lines:
            break
    if current and len(lines) < max_lines:
        lines.append(current)
    if len(lines) == max_lines and len(" ".join(lines).replace("…", "")) < len(" ".join(words)):
        lines[-1] = lines[-1].rstrip(" .") + "…"
    return lines


def _fit_font(draw: ImageDraw.ImageDraw, value: str, max_width: int, start: int, minimum: int = 11):
    size = start
    while size > minimum and draw.textbbox((0, 0), value, font=_font(size, True))[2] > max_width:
        size -= 1
    return _font(size, True)


async def _load_mal_poster(url: str | None) -> Image.Image | None:
    """Only MyAnimeList poster URLs are accepted; no HentaiHaven poster fallback."""
    if not url or not str(url).lower().startswith("https://"):
        return None
    try:
        timeout = aiohttp.ClientTimeout(total=15, connect=6)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(str(url), headers={"User-Agent": "HanimeSoul/1.0"}) as response:
                response.raise_for_status()
                payload = await response.read()
        if not payload or len(payload) > 15 * 1024 * 1024:
            return None
        with Image.open(io.BytesIO(payload)) as image:
            image.verify()
        return Image.open(io.BytesIO(payload)).convert("RGB")
    except Exception:
        return None


def _brand_logo(size: int = 126) -> Image.Image | None:
    try:
        payload = base64.b64decode(LOGO_JPEG_B64, validate=True)
        with Image.open(io.BytesIO(payload)) as source:
            logo = source.convert("RGBA")
        logo = ImageOps.fit(logo, (size, size), method=Image.Resampling.LANCZOS)
        mask = Image.new("L", (size, size), 0)
        ImageDraw.Draw(mask).ellipse((1, 1, size - 1, size - 1), fill=255)
        logo.putalpha(mask)
        return logo
    except Exception:
        return None


def _episode_number(value: object) -> str:
    text = _clean_text(value)
    match = re.search(r"(?:episode|ep)\s*[-#]?\s*0*(\d+)", text, re.I)
    if not match:
        match = re.search(r"\b0*(\d+)\b", text)
    return (match.group(1) if match else "1").zfill(2)


def _format_rating(value: object) -> str:
    try:
        number = float(value)
        return f"{number:.1f}/10" if number > 0 else "—"
    except (TypeError, ValueError):
        return "—"


def _draw_poster_placeholder(draw: ImageDraw.ImageDraw) -> None:
    for y in range(LAYOUT_HEIGHT):
        t = y / max(1, LAYOUT_HEIGHT - 1)
        draw.line(
            (0, y, POSTER_WIDTH, y),
            fill=(int(105 - 42 * t), int(65 - 35 * t), int(145 - 48 * t)),
        )
    draw.text((POSTER_WIDTH // 2, 340), "MYANIMELIST POSTER",
              font=_font(24, True), fill="white", anchor="mm")


async def make_episode_card(
    title: str,
    episode: str,
    poster_url: str | None,
    output: Path,
    synopsis: str = "",
    genres: list[str] | None = None,
    rating: str | float | None = None,
    season: str | None = None,
    year: str | int | None = None,
    studio: str | None = None,
    total_episodes: str | int | None = None,
    status: str | None = None,
) -> Path:
    """Port of the reference 16:9 info-card layout with the supplied Hanime Soul logo."""
    poster = await _load_mal_poster(poster_url)
    canvas = Image.new("RGB", (LAYOUT_WIDTH, LAYOUT_HEIGHT), PANEL)
    draw = ImageDraw.Draw(canvas)
    if poster is not None:
        canvas.paste(
            ImageOps.fit(
                poster, (POSTER_WIDTH, LAYOUT_HEIGHT),
                method=Image.Resampling.LANCZOS, centering=(0.5, 0.42),
            ),
            (0, 0),
        )
    else:
        _draw_poster_placeholder(draw)

    fade = Image.new("RGBA", (POSTER_WIDTH, 205), (0, 0, 0, 0))
    fade_draw = ImageDraw.Draw(fade)
    for y in range(205):
        alpha = int(12 + (y / 204) * 190)
        fade_draw.line((0, y, POSTER_WIDTH, y), fill=(0, 0, 0, alpha))
    canvas_rgba = canvas.convert("RGBA")
    canvas_rgba.alpha_composite(fade, (0, 515))
    canvas = canvas_rgba.convert("RGB")
    draw = ImageDraw.Draw(canvas)

    logo = _brand_logo(126)
    if logo is not None:
        draw.ellipse((15, 13, 151, 149), fill=(21, 12, 35), outline=(230, 90, 185), width=4)
        canvas.paste(logo, (20, 18), logo)
        draw = ImageDraw.Draw(canvas)

    display_title = _clean_text(title)
    left_lines = _wrap(draw, display_title, _font(30, True), 430, 3)
    left_size = 30
    left_width = max(
        (draw.textbbox((0, 0), line, font=_font(left_size, True))[2] for line in left_lines),
        default=1,
    )
    while left_width > 430 and left_size > 20:
        left_size -= 1
        left_width = max(
            (draw.textbbox((0, 0), line, font=_font(left_size, True))[2] for line in left_lines),
            default=1,
        )
    left_font = _font(left_size, True)
    left_y = 594 - (len(left_lines) - 1) * (left_size + 10)
    for line in left_lines:
        draw.text((250, left_y), line, font=left_font, fill="white", anchor="mm",
                  stroke_width=2, stroke_fill=(18, 10, 28))
        left_y += left_size + 10

    digits = _episode_number(episode)
    season_label = _clean_text(season or "Season 1").upper()[:18]
    episode_label = f"EPISODE {digits}"
    draw.rounded_rectangle((42, 652, 458, 704), radius=8, fill=(13, 10, 22))
    draw.text((250, 679), f"{season_label}  •  {episode_label}",
              font=_font(20, True), fill="white", anchor="mm")

    draw.rectangle((POSTER_WIDTH, 0, LAYOUT_WIDTH, LAYOUT_HEIGHT), fill=PANEL)
    draw.rectangle((POSTER_WIDTH, 0, LAYOUT_WIDTH, 9), fill=(118, 34, 189))
    draw.text((552, 54), "H-ANIME", font=_font(24, True), fill=(20, 14, 35))
    draw.text((674, 54), "/ STREAM", font=_font(21, True), fill=(218, 57, 144))
    draw.text((1040, 54), "HOME", font=_font(16, True), fill=(30, 22, 43))
    draw.text((1165, 54), "LIBRARY", font=_font(16, True), fill=(30, 22, 43))

    right_lines = _wrap(draw, display_title, _font(40, True), 650, 2)
    right_size = 40
    right_width = max(
        (draw.textbbox((0, 0), line, font=_font(right_size, True))[2] for line in right_lines),
        default=1,
    )
    while right_width > 650 and right_size > 25:
        right_size -= 1
        right_width = max(
            (draw.textbbox((0, 0), line, font=_font(right_size, True))[2] for line in right_lines),
            default=1,
        )
    right_y = 132 if len(right_lines) > 1 else 154
    for line in right_lines:
        draw.text((552, right_y), line, font=_font(right_size, True), fill=INK)
        right_y += right_size + 4
    draw.rounded_rectangle((552, 190, 1222, 195), radius=3, fill=PURPLE)

    draw.rounded_rectangle((552, 204, 742, 256), radius=26, fill=(101, 26, 177))
    draw.text((647, 230), season_label, font=_font(17, True), fill="white", anchor="mm")
    draw.rounded_rectangle((758, 204, 988, 256), radius=26, fill="white", outline=(98, 32, 168), width=2)
    draw.text((873, 230), episode_label, font=_font(18, True), fill=(36, 19, 61), anchor="mm")
    draw.rounded_rectangle((1095, 204, 1220, 256), radius=26, fill="white", outline=PURPLE, width=2)
    draw.text((1157, 230), "HD", font=_font(20, True), fill=PURPLE, anchor="mm")

    draw.text((552, 286), "Synopsis", font=_font(23, True), fill=PURPLE)
    synopsis_lines = _wrap(draw, synopsis or "Synopsis unavailable.", _font(19), 650, 3)
    for index, line in enumerate(synopsis_lines):
        draw.text((552, 320 + index * 34), line, font=_font(19), fill=(37, 32, 52))

    draw.rounded_rectangle((552, 420, 832, 474), radius=27, fill=(101, 26, 177))
    draw.text((692, 447), "▶  WATCH NOW", font=_font(20, True), fill="white", anchor="mm")
    draw.ellipse((853, 420, 907, 474), fill="white", outline=PURPLE, width=2)
    draw.text((880, 447), "☆", font=_font(29), fill=PURPLE, anchor="mm")

    draw.rounded_rectangle((535, 495, 1225, 571), radius=15, fill=(239, 232, 250),
                           outline=(220, 207, 238), width=1)
    columns = [
        ("YEAR", _clean_text(year)[:8] or "—"),
        ("STUDIO", _clean_text(studio)[:20] or "—"),
        ("EPISODES", _clean_text(total_episodes)[:8] or "—"),
        ("STATUS", _clean_text(status)[:16] or "—"),
    ]
    starts = [558, 725, 915, 1085]
    for index, (label, value) in enumerate(columns):
        if index:
            draw.line((starts[index] - 14, 506, starts[index] - 14, 559), fill=(202, 185, 222), width=1)
        draw.text((starts[index], 518), label, font=_font(13, True), fill=(95, 80, 112))
        draw.text((starts[index], 547), value, font=_fit_font(draw, value, 138, 18), fill=(28, 22, 40))

    rating_label = _format_rating(rating)
    if rating_label != "—":
        draw.text((552, 592), f"RATING {rating_label}", font=_font(16, True), fill=(90, 62, 125))
    draw.text((552, 612), "◆  Genres", font=_font(18, True), fill=PURPLE)
    genre_items = [str(item).strip() for item in (genres or []) if str(item).strip()][:4]
    x = 552
    for genre in genre_items:
        font = _font(14, True)
        label = genre[:16]
        width = min(190, max(104, draw.textbbox((0, 0), label, font=font)[2] + 34))
        if x + width > 1220:
            break
        draw.rounded_rectangle((x, 660, x + width, 698), radius=19, fill=(108, 33, 183))
        draw.text((x + width / 2, 679), label, font=font, fill="white", anchor="mm")
        x += width + 14
    if not genre_items:
        draw.text((552, 665), "No MAL genres listed", font=_font(15), fill=(90, 80, 105))

    output.parent.mkdir(parents=True, exist_ok=True)
    canvas.resize((OUTPUT_WIDTH, OUTPUT_HEIGHT), Image.Resampling.LANCZOS).save(
        output, "JPEG", quality=95, optimize=True, progressive=True
    )
    return output


async def make_video_thumb(video: Path, output: Path, ffmpeg: str = "ffmpeg") -> Path | None:
    """Use the same generated MAL/brand card artwork for the MKV thumbnail."""
    card_path = video.parent / "episode-card.jpg"
    if not card_path.is_file():
        return None
    try:
        with Image.open(card_path) as source:
            thumb = ImageOps.fit(source.convert("RGB"), (320, 180), method=Image.Resampling.LANCZOS)
        output.parent.mkdir(parents=True, exist_ok=True)
        for quality in (84, 76, 68, 60, 52):
            thumb.save(output, "JPEG", quality=quality, optimize=True, progressive=True)
            if output.stat().st_size < 190 * 1024:
                return output
        output.unlink(missing_ok=True)
        return None
    except Exception:
        output.unlink(missing_ok=True)
        return None
