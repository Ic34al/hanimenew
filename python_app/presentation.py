from __future__ import annotations

import html
import re
from typing import Any


def _clean(value: object) -> str:
    text = str(value or "").replace("\\n", " ").replace("\r", " ").replace("\n", " ")
    return re.sub(r"\s+", " ", text).strip()


def _episode_number(value: object) -> str:
    text = _clean(value)
    match = re.search(r"(?:episode|ep)\s*[-#]?\s*0*(\d+)", text, re.I)
    if not match:
        match = re.search(r"\b0*(\d+)\b", text)
    return (match.group(1) if match else "1").zfill(2)


def _season(value: object) -> str:
    match = re.search(r"season\s*[-#]?\s*(\d+)", _clean(value), re.I)
    return f"Season {match.group(1)}" if match else "Season 1"


def _limited_html(value: object, maximum: int) -> str:
    escaped = html.escape(_clean(value), quote=True)
    if len(escaped) <= maximum:
        return escaped
    clipped = escaped[:max(0, maximum - 1)]
    clipped = re.sub(r"&(?:#\d*|#x[0-9a-fA-F]*|[A-Za-z]*)?$", "", clipped)
    return clipped.rstrip() + "…"


def build_info_caption(metadata: dict[str, Any], fallback_title: str, episode_label: str,
                       max_length: int = 1024) -> str:
    """Reference-style bold title quote, MAL details, and expandable synopsis."""
    title = _limited_html(metadata.get("title") or fallback_title, 180)
    title_part = f"<blockquote><b>❝ {title} ❞</b></blockquote>"
    details = [
        f"<b>Season:</b> {html.escape(_season(metadata.get('season') or episode_label))}",
        f"<b>Episode:</b> {_episode_number(episode_label)}",
    ]
    media_type = _clean(metadata.get("type"))
    genres = metadata.get("genres") if isinstance(metadata.get("genres"), list) else []
    genres_text = ", ".join(_clean(item) for item in genres if _clean(item))
    if media_type:
        details.append(f"<b>Type:</b> {html.escape(media_type)}")
    if genres_text:
        details.append(f"<b>Genres:</b> {_limited_html(genres_text, 240)}")
    try:
        rating = float(metadata.get("rating"))
        rating_text = f"{rating:.1f}/10" if rating > 0 else ""
    except (TypeError, ValueError):
        rating_text = ""
    if rating_text:
        details.append(f"<b>Rating:</b> {rating_text}")
    status = _clean(metadata.get("status"))
    if status:
        details.append(f"<b>Status:</b> {html.escape(status)}")
    if metadata.get("total_episodes"):
        details.append(f"<b>Episodes:</b> {int(metadata['total_episodes'])}")
    studio = _clean(metadata.get("studio"))
    if studio:
        details.append(f"<b>Studio:</b> {_limited_html(studio, 120)}")

    divider = "━━━━━━━━━━━━━━━━━━"
    fixed = "\n".join((
        title_part,
        divider,
        "<blockquote>" + "\n".join(details) + "</blockquote>",
        divider,
    ))
    synopsis = _clean(metadata.get("synopsis"))
    if len(synopsis) < 40:
        return fixed[:max_length]
    overhead = len("\n<blockquote expandable><b>Synopsis:</b> </blockquote>")
    budget = max(0, max_length - len(fixed) - overhead)
    if budget < 20:
        return fixed[:max_length]
    synopsis_part = (
        "<blockquote expandable><b>Synopsis:</b> "
        + _limited_html(synopsis, budget)
        + "</blockquote>"
    )
    return (fixed + "\n" + synopsis_part)[:max_length]


def build_video_caption(metadata: dict[str, Any], fallback_title: str,
                        episode_label: str, join_username: str = "Ongoing_Anime_Time") -> str:
    """The requested .mkv caption uses a real newline and the Hanime join tag."""
    title = _limited_html(metadata.get("title") or fallback_title, 180)
    username = _clean(join_username).lstrip("@") or "Ongoing_Anime_Time"
    return (
        f"<b>{title} Episode {_episode_number(episode_label)} [Hanime]</b>\n"
        f"<b>[Join: @{html.escape(username)}]</b>"
    )
