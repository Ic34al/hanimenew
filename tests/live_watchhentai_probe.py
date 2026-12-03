#!/usr/bin/env python3
"""Live WatchHentai API/CDN smoke probe. Reads at most 1 KiB per candidate."""
from __future__ import annotations

import json
import os
import asyncio
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

# When launched as "python tests/live_watchhentai_probe.py", make the repo
# root importable so the probe can exercise the exact production providers.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

BASE = os.getenv("WATCHHENTAI_API_BASE", "https://watchhentai-api.vercel.app/api").rstrip("/")
SERIES_QUERY = os.getenv("LIVE_PROBE_SERIES", "Kegareboshi")
EPISODE_NUMBER = int(os.getenv("LIVE_PROBE_EPISODE", "3"))
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131 Safari/537.36"


def request(url: str, *, headers: dict | None = None, byte_range: bool = False):
    req_headers = {"User-Agent": UA, "Accept": "*/*", **(headers or {})}
    if byte_range:
        req_headers["Range"] = "bytes=0-1023"
    req = urllib.request.Request(url, headers=req_headers)
    try:
        response = urllib.request.urlopen(req, timeout=18)
        try:
            body = response.read(1024 if byte_range else 2_000_000)
            return response.status, response.headers, response.geturl(), body
        finally:
            response.close()
    except urllib.error.HTTPError as exc:
        body = exc.read(1024)
        return exc.code, exc.headers, exc.geturl(), body


def get_json(path: str) -> dict:
    url = BASE + path
    status, headers, final, body = request(url, headers={"Accept": "application/json"})
    if status >= 400:
        raise RuntimeError(f"{path}: HTTP {status}")
    try:
        payload = json.loads(body.decode("utf-8", "replace"))
    except Exception as exc:
        raise RuntimeError(f"{path}: non-JSON response ({headers.get('Content-Type')})") from exc
    if payload.get("success") is False:
        raise RuntimeError(f"{path}: {payload.get('error')}")
    data = payload.get("data", payload)
    return data if isinstance(data, dict) else {"items": data}


def rows(data):
    if isinstance(data, list):
        return data
    for key in ("results", "items", "series", "data"):
        value = data.get(key) if isinstance(data, dict) else None
        if isinstance(value, list):
            return value
    return []


def norm(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", value.casefold()).strip()


def episode_no(item: dict) -> int | None:
    for key in ("number", "episode", "episodeNumber", "episode_number"):
        try:
            if item.get(key) is not None:
                return int(item[key])
        except (TypeError, ValueError):
            pass
    title = str(item.get("title") or "")
    match = re.search(r"(?:episode|ep)\s*(\d+)", title, re.I)
    return int(match.group(1)) if match else None


def source_candidates(payload: dict, endpoint: str):
    found = {}
    player = payload.get("player") if isinstance(payload.get("player"), dict) else {}
    for item in player.get("sources") or []:
        if isinstance(item, dict):
            url = item.get("src") or item.get("file") or item.get("url")
            if isinstance(url, str):
                found[url] = str(item.get("label") or item.get("type") or "player source")
    if player.get("src"):
        found[str(player["src"])] = "player src"
    for item in payload.get("sources") or []:
        if isinstance(item, dict):
            url = item.get("url") or item.get("src")
            if isinstance(url, str):
                found[url] = str(item.get("label") or item.get("host") or "download source")
    return [(url, label) for url, label in found.items()]


def player_page_candidates(url: str):
    """Fetch the iframe URL returned by /watch and parse JWPlayer's actual file."""
    status, headers, final_url, body = request(
        url,
        headers={
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Referer": "https://watchhentai.net/",
        },
    )
    ctype = (headers.get("Content-Type") or "").lower()
    if status >= 400:
        print(f"PLAYER_PAGE_FAIL url={safe_display(final_url)} HTTP={status} type={ctype}")
        return []
    if "text/html" not in ctype and not body.lstrip().startswith((b"<", b"<!doctype")):
        print(f"PLAYER_PAGE_NOT_HTML url={safe_display(final_url)} type={ctype}")
        return []
    html = body.decode("utf-8", "replace").replace("\\/", "/")
    found = {}
    jw = re.search(r"var\s+jw\s*=\s*(\{[\s\S]*?\})\s*(?:</script>|;)", html, re.I)
    if jw:
        file_match = re.search(r"""["']file["']\s*:\s*["']([^"']+)["']""", jw.group(1), re.I)
        if file_match:
            found[file_match.group(1)] = "JWPlayer file"
    for block in re.findall(r"sources\s*:\s*\[([\s\S]*?)\]", html, re.I):
        for entry in re.finditer(r"\{([\s\S]*?)\}", block):
            body_text = entry.group(1)
            file_match = re.search(r"""["']?(?:file|src)["']?\s*:\s*["']([^"']+)["']""", body_text, re.I)
            if file_match:
                label_match = re.search(r"""["']?label["']?\s*:\s*["']([^"']+)["']""", body_text, re.I)
                found[file_match.group(1)] = label_match.group(1) if label_match else "JWPlayer quality"
    for match in re.finditer(r"<script[^>]+type=['\"]application/ld\+json['\"][^>]*>([\s\S]*?)</script>", html, re.I):
        try:
            data = json.loads(match.group(1).strip())
            if isinstance(data, dict) and data.get("contentUrl"):
                found[str(data["contentUrl"])] = "player JSON-LD"
        except Exception:
            pass
    print(f"PLAYER_PAGE_OK url={safe_display(final_url)} extracted_sources={len(found)}")
    return list(found.items())


def safe_display(url: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path}"


def inspect_download_page(slug: str):
    """Log current download-page markup without exposing tokens or query strings."""
    try:
        from bs4 import BeautifulSoup
        url = f"https://watchhentai.net/download/{urllib.parse.quote(slug, safe='')}/"
        status, headers, final_url, body = request(
            url,
            headers={
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Referer": "https://watchhentai.net/",
            },
        )
        html = body.decode("utf-8", "replace")
        soup = BeautifulSoup(html, "lxml")
        print(
            "DOWNLOAD_PAGE_DIAGNOSTIC",
            "status=", status,
            "content_type=", headers.get("Content-Type"),
            "final_url=", safe_display(final_url),
            "download_container=", bool(soup.select("._4continuar")),
        )
        controls = []
        for node in soup.select("button, a, [data-url], [data-href]"):
            label = node.get_text(" ", strip=True)
            attrs = [
                str(node.get("href") or ""),
                str(node.get("onclick") or ""),
                str(node.get("data-url") or ""),
                str(node.get("data-href") or ""),
            ]
            parent_form = node.find_parent("form")
            form_action = str(parent_form.get("action") or "") if parent_form else ""
            details = {
                "tag": node.name,
                "label": label[:80],
                "class": " ".join(node.get("class", []))[:120],
                "type": str(node.get("type") or ""),
                "href": safe_display(urllib.parse.urljoin(final_url, attrs[0])) if attrs[0].startswith(("https://", "http://", "/")) else attrs[0][:100],
                "onclick": attrs[1][:240],
                "data_url": attrs[2][:160],
                "data_href": attrs[3][:160],
                "form_action": safe_display(urllib.parse.urljoin(final_url, form_action)) if form_action else "",
            }
            print("DOWNLOAD_CONTROL_DETAIL", details)
            searchable = " ".join([label, *attrs, form_action]).casefold()
            if "download" not in searchable and not re.search(r"\b\d{3,4}p\b", searchable):
                continue
            target = next((value for value in attrs if value.startswith(("https://", "http://", "/"))), "")
            controls.append((label[:80], safe_display(urllib.parse.urljoin(final_url, target)) if target else ""))
        print("DOWNLOAD_PAGE_CONTROLS", controls[:25])
    except Exception as exc:
        print("DOWNLOAD_PAGE_DIAGNOSTIC_ERROR", str(exc)[:300])


def probe_media(url: str, extra_headers: dict | None = None, referer: str = "https://watchhentai.net/"):
    headers = {"Referer": referer, "Origin": "https://watchhentai.net", **(extra_headers or {})}
    status, response_headers, final_url, body = request(url, headers=headers, byte_range=True)
    ctype = (response_headers.get("Content-Type") or "").lower()
    final = urllib.parse.urlsplit(final_url)
    if status >= 400:
        return False, f"HTTP {status} {final.netloc} {ctype}"
    if "text/html" in ctype or body.lstrip().lower().startswith((b"<!doctype html", b"<html")):
        return False, f"HTML page returned by {final.netloc} ({ctype or 'unknown content-type'})"
    if "mpegurl" in ctype or body.lstrip().startswith(b"#EXTM3U"):
        text = body.decode("utf-8", "replace")
        segment = next((line.strip() for line in text.splitlines()
                        if line.strip() and not line.startswith("#")), "")
        if segment:
            segment_url = urllib.parse.urljoin(final_url, segment)
            seg_status, seg_headers, seg_final, seg_body = request(
                segment_url, headers=headers, byte_range=True
            )
            seg_type = (seg_headers.get("Content-Type") or "").lower()
            if seg_status < 400 and "text/html" not in seg_type and not seg_body.lstrip().lower().startswith(b"<html"):
                return True, f"HLS playlist + first segment reachable ({seg_status}, {seg_type or 'unknown type'})"
            return False, f"HLS playlist present but first segment failed: HTTP {seg_status} {seg_type}"
        return False, "HLS playlist has no media segments"
    if ctype.startswith("video/") or "application/octet-stream" in ctype or response_headers.get("Content-Range"):
        return True, f"media bytes reachable: HTTP {status}, {ctype or 'range response'}"
    return False, f"not confirmed as media: HTTP {status}, {ctype or 'unknown content-type'}"


async def live_python_provider_probe():
    """Exercise the actual Python provider clients used by the worker."""
    import asyncio
    from python_app.providers import WatchHentaiProvider
    from python_app.hentai_haven import HentaiHavenProvider

    playable = []

    # Test WatchHentai's real Python resolver, including iframe-page extraction.
    try:
        wh = WatchHentaiProvider(BASE)
        matches = await asyncio.wait_for(wh.search(SERIES_QUERY), timeout=55)
        exact = next((row for row in matches if norm(row.get("title", "")) == norm(SERIES_QUERY)), None)
        slugs = []
        if exact:
            try:
                series = await asyncio.wait_for(wh.series(exact["slug"]), timeout=35)
                for ep in series.get("episodes") or []:
                    if episode_no(ep) == EPISODE_NUMBER and ep.get("slug"):
                        slugs.append(ep["slug"])
            except Exception as exc:
                print("WH_PY_SERIES_ERROR", str(exc)[:220])
        fallback_slug = re.sub(r"[^a-z0-9]+", "-", SERIES_QUERY.casefold()).strip("-")
        slugs.append(f"{fallback_slug}-episode-{EPISODE_NUMBER}-id-01")
        slugs = list(dict.fromkeys(slugs))
        print("WH_PY_SERIES_MATCH", exact, "episode_slugs", slugs)
        for slug in slugs[:3]:
            try:
                data = await asyncio.wait_for(wh.watch(slug), timeout=70)
                sources = data.get("sources") or []
                print(f"WH_PY_WATCH {slug} sources={len(sources)}")
                raw_watch = get_json("/watch/" + urllib.parse.quote(slug, safe=""))
                raw_player = raw_watch.get("player") if isinstance(raw_watch.get("player"), dict) else {}
                referers = [
                    "https://watchhentai.net/",
                    str(raw_player.get("originalSrc") or ""),
                    str(raw_player.get("alternateSrc") or ""),
                    f"https://watchhentai.net/videos/{slug}/",
                    f"https://watchhentai.net/download/{slug}/",
                ]
                referers = list(dict.fromkeys(x for x in referers if x.startswith("https://")))
                for source in sources:
                    url = source.get("url") or source.get("src")
                    attempts = []
                    for referer in referers:
                        try:
                            ok, detail = probe_media(url, source.get("headers"), referer=referer)
                        except Exception as exc:
                            ok, detail = False, str(exc)
                        attempts.append((safe_display(referer), ok, detail))
                        if ok:
                            playable.append(("WatchHentai", slug, url))
                            break
                    print(f"WH_PY_MEDIA {'PASS' if any(x[1] for x in attempts) else 'FAIL'} label={source.get('label')} url={safe_display(url)} referer_attempts={attempts}")
            except Exception as exc:
                print(f"WH_PY_WATCH_ERROR {slug}: {str(exc)[:350]}")
    except Exception as exc:
        print("WH_PY_PROVIDER_ERROR", str(exc)[:350])

    # Test HentaiHaven's actual series -> episode -> player/API source route.
    try:
        hh = HentaiHavenProvider()
        matches = await asyncio.wait_for(hh.search(SERIES_QUERY), timeout=40)
        exact = next((row for row in matches if norm(row.get("title", "")) == norm(SERIES_QUERY)), None)
        print("HH_PY_SERIES_MATCH", exact)
        if exact:
            series = await asyncio.wait_for(hh.series(exact["slug"]), timeout=40)
            episode = next((ep for ep in series.get("episodes") or []
                            if episode_no(ep) == EPISODE_NUMBER), None)
            print("HH_PY_EPISODE_MATCH", episode)
            if episode:
                episode_id = str(episode.get("id") or episode.get("slug") or "")
                result = await asyncio.wait_for(hh.sources(episode_id), timeout=50)
                sources = result.get("sources") or []
                print(f"HH_PY_SOURCES episode={episode_id} count={len(sources)}")
                for source in sources:
                    url = source.get("url") or source.get("src")
                    try:
                        ok, detail = probe_media(url, source.get("headers"))
                    except Exception as exc:
                        ok, detail = False, str(exc)
                    print(f"HH_PY_MEDIA {'PASS' if ok else 'FAIL'} label={source.get('label')} url={safe_display(url)} detail={detail}")
                    if ok:
                        playable.append(("HentaiHaven", episode_id, url))
    except Exception as exc:
        print("HH_PY_PROVIDER_ERROR", str(exc)[:350])

    return playable


def main():
    print(f"LIVE_PROBE base={BASE} series={SERIES_QUERY!r} episode={EPISODE_NUMBER}")
    series_candidates = []
    search_error = None
    try:
        search_data = get_json("/search?q=" + urllib.parse.quote(SERIES_QUERY))
        for row in rows(search_data):
            title = str(row.get("title") or row.get("name") or "")
            slug = str(row.get("slug") or row.get("url") or "").rstrip("/").split("/")[-1]
            if title and slug and norm(title) == norm(SERIES_QUERY):
                series_candidates.append((slug, title))
    except Exception as exc:
        search_error = str(exc)
        print("SEARCH_ERROR", search_error)

    if not series_candidates:
        for page in range(1, 6):
            try:
                data = get_json("/series?page=" + str(page))
                for row in rows(data):
                    title = str(row.get("title") or row.get("name") or "")
                    slug = str(row.get("slug") or row.get("url") or "").rstrip("/").split("/")[-1]
                    if title and slug and norm(title) == norm(SERIES_QUERY):
                        series_candidates.append((slug, title))
            except Exception as exc:
                print(f"SERIES_ARCHIVE_ERROR page={page}: {exc}")
                if page == 1:
                    break
    print("SERIES_MATCHES", series_candidates)

    episode_slugs = []
    for series_slug, title in series_candidates:
        try:
            data = get_json("/series/" + urllib.parse.quote(series_slug, safe=""))
            for ep in data.get("episodes") or []:
                if episode_no(ep) == EPISODE_NUMBER:
                    slug = str(ep.get("slug") or ep.get("url") or "").rstrip("/").split("/")[-1]
                    if slug:
                        episode_slugs.append(slug)
        except Exception as exc:
            print(f"SERIES_DETAIL_ERROR {series_slug}: {exc}")

    guessed = re.sub(r"[^a-z0-9]+", "-", SERIES_QUERY.casefold()).strip("-")
    episode_slugs.append(f"{guessed}-episode-{EPISODE_NUMBER}-id-01")
    episode_slugs = list(dict.fromkeys(episode_slugs))
    print("EPISODE_SLUGS", episode_slugs)
    if episode_slugs:
        inspect_download_page(episode_slugs[0])

    playable = []
    for slug in episode_slugs:
        for endpoint in ("watch", "download"):
            path = f"/{endpoint}/" + urllib.parse.quote(slug, safe="")
            try:
                payload = get_json(path)
            except Exception as exc:
                print(f"API_ERROR {path}: {exc}")
                continue
            candidates = source_candidates(payload, endpoint)
            player = payload.get("player") if isinstance(payload.get("player"), dict) else {}
            print(f"API_OK {path} candidates={len(candidates)} keys={sorted(payload.keys())} player_keys={sorted(player.keys())}")
            if endpoint == "watch":
                for player_key in ("originalSrc", "alternateSrc"):
                    player_url = player.get(player_key)
                    if isinstance(player_url, str) and player_url.startswith(("https://", "http://")):
                        try:
                            candidates.extend(player_page_candidates(player_url))
                        except Exception as exc:
                            print(f"PLAYER_PAGE_ERROR {player_key}: {exc}")
                episodes = payload.get("episodes") or []
                matching = [ep for ep in episodes if isinstance(ep, dict) and episode_no(ep) == EPISODE_NUMBER]
                if matching:
                    print("WATCH_EPISODE_INDEX_MATCHES", matching[:3])
            for url, label in candidates:
                try:
                    ok, detail = probe_media(url)
                except Exception as exc:
                    ok, detail = False, str(exc)
                print(f"MEDIA_PROBE {'PASS' if ok else 'FAIL'} label={label!r} url={safe_display(url)} detail={detail}")
                if ok:
                    playable.append((slug, endpoint, url, label))
    python_provider_playable = asyncio.run(live_python_provider_probe())
    playable.extend(python_provider_playable)
    if playable:
        print("LIVE_PROBE_RESULT=PASS")
        print("PLAYABLE_CANDIDATE_COUNT", len(playable))
        return 0
    print("LIVE_PROBE_RESULT=FAIL")
    print("No WatchHentai/HentaiHaven candidate delivered a confirmed video byte or playable HLS segment.")
    if search_error:
        print("Initial search error was:", search_error)
    return 1


if __name__ == "__main__":
    sys.exit(main())
