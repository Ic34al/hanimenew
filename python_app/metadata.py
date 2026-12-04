from __future__ import annotations

import logging
import re
import unicodedata
from typing import Any

import aiohttp

LOG = logging.getLogger("hanimenew.metadata")
SEARCH_FIELDS = "alternative_titles,synopsis"
DETAIL_FIELDS = (
    "id,title,main_picture,synopsis,genres,start_date,num_episodes,"
    "status,studios,alternative_titles,mean,media_type"
)
MAL_SEARCH_URL = "https://api.myanimelist.net/v2/anime"


def _clean(value: object) -> str:
    text = str(value or "")
    text = re.sub(r"\[nr\]", " ", text, flags=re.I)
    text = re.sub(r"<[^>]*>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def clean_series_title(value: object) -> str:
    title = _clean(value)
    title = re.sub(r"\.[a-z0-9]{2,5}$", "", title, flags=re.I)
    title = re.sub(r"[_-]+", " ", title)
    title = re.sub(r"\s+", " ", title).strip()
    title = re.sub(r"\b(?:episode|ep)\s*[-#]?\s*0*\d+\b.*$", "", title, flags=re.I)
    title = re.sub(r"\b(?:id|video)\s*[-#]?\s*0*\d+\b.*$", "", title, flags=re.I)
    title = re.sub(r"\b(?:uncensored|censored|1080p|720p|480p|2160p|hd|full\s*hd)\b.*$", "", title, flags=re.I)
    return re.sub(r"[\s|–—,:;._-]+$", "", title).strip()


def _normalize(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value.lower())
    plain = "".join(char for char in decomposed if not unicodedata.combining(char))
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", plain)).strip()


def _similarity(left: str, right: str) -> float:
    a, b = _normalize(left), _normalize(right)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if a in b or b in a:
        return 0.94
    a_words, b_words = set(a.split()), set(b.split())
    return (2.0 * len(a_words & b_words)) / max(1, len(a_words) + len(b_words))


def _title_candidates(node: dict[str, Any]) -> list[str]:
    alternatives = node.get("alternative_titles") or {}
    synonyms = alternatives.get("synonyms") if isinstance(alternatives, dict) else []
    values = [
        str(node.get("title") or ""),
        str(alternatives.get("en") or "") if isinstance(alternatives, dict) else "",
        str(alternatives.get("ja") or "") if isinstance(alternatives, dict) else "",
    ]
    if isinstance(synonyms, list):
        values.extend(str(value) for value in synonyms)
    return [value for value in values if value.strip()]


def _clean_synopsis(value: object) -> str:
    return _clean(value).replace("[Written by MAL Rewrite]", "").strip()


def _has_real_synopsis(value: object) -> bool:
    synopsis = _clean_synopsis(value)
    if len(synopsis) < 40:
        return False
    return not re.fullmatch(
        r"(?:episode details unavailable|synopsis unavailable|no synopsis available|not available|n/?a|unknown)\.?",
        synopsis,
        flags=re.I,
    )


async def _mal_get_json(url: str, params: dict[str, str] | None, client_id: str) -> dict[str, Any]:
    timeout = aiohttp.ClientTimeout(total=15, connect=5)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(
            url,
            params=params,
            headers={"X-MAL-CLIENT-ID": client_id, "Accept": "application/json"},
        ) as response:
            if response.status >= 400:
                detail = (await response.text())[:240]
                raise RuntimeError(f"MyAnimeList returned HTTP {response.status}: {detail}")
            payload = await response.json(content_type=None)
    if not isinstance(payload, dict):
        raise RuntimeError("MyAnimeList returned an unexpected response.")
    return payload


def _number(value: object) -> float | None:
    try:
        number = float(value)
        return number if number > 0 else None
    except (TypeError, ValueError):
        return None


def _int_number(value: object) -> int | None:
    number = _number(value)
    return int(number) if number is not None else None


async def enrich_metadata(current: dict[str, Any] | None, client_id: str = "") -> dict[str, Any]:
    """MAL supplies poster/catalogue data; HentaiHaven supplies synopsis only when MAL has none."""
    supplied = dict(current or {})
    provider_title = _clean(supplied.get("title"))
    query = clean_series_title(provider_title) or provider_title
    result: dict[str, Any] = {
        "title": query or "H-Anime",
        "poster": "",
        "thumbnail": "",
        "synopsis": "",
        "genres": [],
        "rating": None,
        "year": None,
        "studio": "",
        "total_episodes": None,
        "status": "",
        "type": "",
        "season": "Season 1",
        "mal_id": None,
    }

    if client_id and query:
        try:
            search = await _mal_get_json(
                MAL_SEARCH_URL,
                {"q": query[:120], "limit": "20", "nsfw": "true", "fields": SEARCH_FIELDS},
                client_id,
            )
            rows = search.get("data") if isinstance(search.get("data"), list) else []
            candidates = []
            for row in rows:
                node = row.get("node") if isinstance(row, dict) and isinstance(row.get("node"), dict) else row
                if not isinstance(node, dict):
                    continue
                try:
                    mal_id = int(node.get("id") or 0)
                except (TypeError, ValueError):
                    continue
                score = max((_similarity(query, title) for title in _title_candidates(node)), default=0.0)
                if mal_id > 0 and score >= 0.68:
                    candidates.append((score, mal_id, node))
            candidates.sort(key=lambda item: item[0], reverse=True)

            if candidates:
                best_score, mal_id, search_node = candidates[0]
                if len(candidates) > 1 and abs(best_score - candidates[1][0]) < 0.015:
                    LOG.warning("MAL title match is ambiguous for %s; leaving MAL fields empty", query)
                else:
                    detail = await _mal_get_json(
                        f"https://api.myanimelist.net/v2/anime/{mal_id}",
                        {"fields": DETAIL_FIELDS},
                        client_id,
                    )
                    picture = detail.get("main_picture") if isinstance(detail.get("main_picture"), dict) else {}
                    poster = str(picture.get("large") or picture.get("medium") or "").strip()
                    genre_rows = detail.get("genres") if isinstance(detail.get("genres"), list) else []
                    studio_rows = detail.get("studios") if isinstance(detail.get("studios"), list) else []
                    genres = [
                        str(item.get("name") or "").strip()
                        for item in genre_rows if isinstance(item, dict) and item.get("name")
                    ]
                    studios = [
                        str(item.get("name") or "").strip()
                        for item in studio_rows if isinstance(item, dict) and item.get("name")
                    ]
                    date_match = re.match(r"^(\d{4})", str(detail.get("start_date") or ""))
                    result.update({
                        "title": str(detail.get("title") or search_node.get("title") or query),
                        "poster": poster,
                        "thumbnail": poster,
                        "synopsis": _clean_synopsis(detail.get("synopsis")) or _clean_synopsis(search_node.get("synopsis")),
                        "genres": genres,
                        "rating": _number(detail.get("mean")),
                        "year": int(date_match.group(1)) if date_match else None,
                        "studio": ", ".join(studios[:2]),
                        "total_episodes": _int_number(detail.get("num_episodes")),
                        "status": str(detail.get("status") or "").replace("_", " ").title(),
                        "type": str(detail.get("media_type") or "").upper(),
                        "mal_id": mal_id,
                    })
                    LOG.info(
                        "MAL metadata resolved: id=%s poster=%s synopsis=%s genres=%s",
                        mal_id, bool(poster), bool(result["synopsis"]), len(genres),
                    )
            else:
                LOG.info("MAL search returned no confident title match for %s", query)
        except Exception as exc:
            LOG.warning("MAL metadata lookup failed for %s: %s", query, type(exc).__name__)

    # Only synopsis may fall back to HentaiHaven. Its poster/genres/rating/year/
    # studio/status/episode count are deliberately never copied into the MAL card.
    if not _has_real_synopsis(result.get("synopsis")):
        fallback_synopsis = _clean_synopsis(supplied.get("synopsis"))
        if _has_real_synopsis(fallback_synopsis):
            result["synopsis"] = fallback_synopsis
    return result
