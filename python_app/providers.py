from __future__ import annotations
import asyncio, json, re, unicodedata
from typing import Any
from urllib.parse import quote, urlparse, urljoin, parse_qs, unquote
from html import unescape
import aiohttp
from bs4 import BeautifulSoup

UA = "HanimeNew-Python/1.0 (+provider metadata client)"

class ProviderError(RuntimeError): pass

class Http:
    timeout = aiohttp.ClientTimeout(total=22, connect=10)
    async def json(self, url: str, *, headers: dict[str,str] | None = None) -> Any:
        async with aiohttp.ClientSession(timeout=self.timeout, headers={"User-Agent": UA, **(headers or {})}) as session:
            async with session.get(url) as response:
                if response.status >= 400: raise ProviderError(f"HTTP {response.status} from {urlparse(url).hostname}")
                return await response.json(content_type=None)
    async def text(self, url: str, *, headers: dict[str,str] | None = None) -> str:
        async with aiohttp.ClientSession(timeout=self.timeout, headers={"User-Agent": UA, **(headers or {})}) as session:
            async with session.get(url) as response:
                if response.status >= 400: raise ProviderError(f"HTTP {response.status} from {urlparse(url).hostname}")
                return await response.text()

class HanimeProvider:
    SEARCH_URL = "https://guest.freeanimehentai.net/api/v11/search_hvs"
    BASE_URL = "https://hanime.tv"
    AUTH_URL = "https://auth.hanime.tv/api/v11/handshake"
    KEY_SEED = b"htv-insecure-handshake-v1"
    AAD = b"htv-insecure-v1"

    async def search(self, query: str, page: int = 1, per_page: int = 10) -> dict[str, Any]:
        payload = await Http().json(self.SEARCH_URL, headers={"Accept":"application/json","Referer":"https://hanime.tv/"})
        rows = payload if isinstance(payload, list) else payload.get("data", [])
        q = query.strip().casefold()
        hits = []
        for row in rows:
            if not isinstance(row, dict): continue
            titles = row.get("titles") or []
            if not isinstance(titles, list): titles = [str(titles)]
            searchable = " ".join(map(str, [row.get("name",""),row.get("slug",""),row.get("description",""),row.get("search_titles",""),*titles])).casefold()
            if not q or q in searchable:
                hits.append({"title":str(row.get("name") or ""), "slug":str(row.get("slug") or ""),
                    "poster":str(row.get("poster_url") or ""), "cover":str(row.get("cover_url") or ""),
                    "description":str(row.get("description") or ""), "tags":row.get("tags") or [],
                    "rating":row.get("rating"), "raw":row})
        hits.sort(key=lambda x: int(x["raw"].get("created_at_unix") or 0), reverse=True)
        page=max(1,page); per_page=max(1,min(50,per_page)); total=len(hits)
        return {"results":hits[(page-1)*per_page:page*per_page],"total":total,"page":page,"pages":(total+per_page-1)//per_page}

    @classmethod
    def _seal(cls, payload: dict[str, Any]) -> str:
        import base64, json, os
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        key = __import__("hashlib").sha256(cls.KEY_SEED).digest()
        iv = os.urandom(12)
        encrypted = AESGCM(key).encrypt(iv, json.dumps(payload, separators=(",", ":")).encode(), cls.AAD)
        ciphertext, tag = encrypted[:-16], encrypted[-16:]
        envelope = {"v":1,"alg":"AES-256-GCM",
            "iv":base64.b64encode(iv).decode(),
            "tag":base64.b64encode(tag).decode(),
            "data":base64.b64encode(ciphertext).decode()}
        return base64.b64encode(json.dumps(envelope,separators=(",", ":")).encode()).decode()

    @classmethod
    def _open(cls, token: str) -> dict[str, Any]:
        import base64, json, hashlib
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        normalized = token.replace("-", "+").replace("_", "/")
        normalized += "=" * (-len(normalized) % 4)
        envelope = json.loads(base64.b64decode(normalized).decode())
        decode = lambda value: base64.b64decode(value.replace("-", "+").replace("_", "/") + "=" * (-len(value) % 4))
        iv, tag, data = decode(envelope["iv"]), decode(envelope["tag"]), decode(envelope["data"])
        key = hashlib.sha256(cls.KEY_SEED).digest()
        plaintext = AESGCM(key).decrypt(iv, data + tag, cls.AAD)
        result = json.loads(plaintext.decode())
        if not isinstance(result, dict):
            raise ProviderError("Hanime handshake returned an invalid payload.")
        return result

    @staticmethod
    def _collect_streams(payload: Any) -> list[dict[str, Any]]:
        found: dict[str, dict[str, Any]] = {}
        def walk(node: Any, depth: int = 0):
            if depth > 10: return
            if isinstance(node, dict):
                kind = str(node.get("kind") or "").lower()
                src = node.get("src") or node.get("url")
                if isinstance(src, str) and src and kind not in {"promotion", "premium_alert"}:
                    if src.startswith("/"): src = "https://hanime.tv" + src
                    if src.startswith("https://"):
                        found[src] = {"url":src,"label":str(node.get("label") or node.get("height") or "Hanime stream"),
                                      "height":node.get("height"),
                                      "headers":{"User-Agent":"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/130.0.0.0 Safari/537.36",
                                                 "Referer":"https://player.hanime.tv/","Origin":"https://player.hanime.tv"}}
                for value in node.values(): walk(value, depth+1)
            elif isinstance(node, list):
                for value in node: walk(value, depth+1)
        walk(payload)
        return sorted(found.values(), key=lambda x:int(x.get("height") or 0), reverse=True)

    @staticmethod
    def _is_hls_stream(stream: dict[str, Any]) -> bool:
        mime_type = str(stream.get("mime_type") or stream.get("mimeType") or "").lower()
        extension = str(stream.get("extension") or "").lower().lstrip(".")
        kind = str(stream.get("kind") or "").lower()
        return (
            extension in {"m3u8", "m3u"}
            or "mpegurl" in mime_type
            or "mpegurl" in kind
            or kind in {"hls", "m3u8"}
        )

    async def streams(self, slug: str) -> list[dict[str, Any]]:
        """Resolve streams through Hanime's public v7 manifest endpoint.

        The old Python port used a fabricated/obsolete auth handshake at
        auth.hanime.tv. The original HanimeNew provider uses /rapi/v7/videos_manifests.
        """
        import secrets, time
        if not re.fullmatch(r"[A-Za-z0-9._-]+", slug):
            raise ProviderError("Invalid Hanime video slug.")
        timestamp = str(int(time.time()))
        signature = secrets.token_hex(16)
        url = f"{self.BASE_URL}/rapi/v7/videos_manifests/{quote(slug, safe='')}"
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": f"{self.BASE_URL}/videos/hentai/{quote(slug, safe='')}",
            "Origin": self.BASE_URL,
            "x-signature": signature,
            "x-time": timestamp,
            "x-signature-version": "web2",
        }
        timeout = aiohttp.ClientTimeout(total=30, connect=10)
        async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
            async with session.get(url) as response:
                body = await response.text()
                if response.status == 403:
                    if "just a moment" in body.lower() or "cloudflare" in body.lower():
                        raise ProviderError(
                            "Hanime manifest endpoint is blocked by Cloudflare (HTTP 403) "
                            "from this Heroku server. Hanime's edge challenge cannot be "
                            "completed by the bot; use WatchHentai/HentaiHaven for this episode "
                            "or retry from an allowed network."
                        )
                    raise ProviderError("Hanime manifest request was forbidden (HTTP 403).")
                if response.status >= 400:
                    raise ProviderError(f"Hanime manifest HTTP {response.status} from hanime.tv.")
                try:
                    payload = await response.json(content_type=None)
                except Exception as exc:
                    raise ProviderError("Hanime manifest returned non-JSON content.") from exc
        manifest = payload.get("videos_manifest") if isinstance(payload, dict) else None
        servers = manifest.get("servers") if isinstance(manifest, dict) else []
        found: dict[str, dict[str, Any]] = {}
        for server in servers or []:
            for stream in (server.get("streams") or []) if isinstance(server, dict) else []:
                src = stream.get("url") if isinstance(stream, dict) else None
                kind = str(stream.get("kind") or "").lower() if isinstance(stream, dict) else ""
                if not isinstance(src, str) or not src.startswith(("https://", "http://")):
                    continue
                if kind == "premium_alert":
                    continue
                mime_type = str(stream.get("mime_type") or stream.get("mimeType") or "").lower()
                extension = str(stream.get("extension") or "").lower().lstrip(".")
                is_hls = self._is_hls_stream(stream)
                found[src] = {
                    "url": src,
                    "label": f"{stream.get('height') or ''}p".strip("p") or str(kind or "Hanime stream"),
                    "height": stream.get("height"),
                    "extension": extension,
                    "mime_type": mime_type,
                    "is_hls": is_hls,
                    "headers": {"User-Agent": headers["User-Agent"], "Referer": headers["Referer"]},
                }
        streams = sorted(found.values(), key=lambda item: int(item.get("height") or 0), reverse=True)
        if not streams:
            raise ProviderError("Hanime manifest contained no downloadable non-premium streams.")
        return streams

class WatchHentaiProvider:
    def __init__(self, base: str): self.base=base.rstrip("/")
    async def get(self, path: str) -> dict[str, Any]:
        last=None
        for attempt in range(3):
            try:
                data=await Http().json(self.base+path,headers={"Accept":"application/json"})
                if data.get("success") is False: raise ProviderError(str(data.get("error") or "Provider request failed"))
                return data.get("data") if isinstance(data.get("data"),dict) else data
            except Exception as exc:
                last=exc
                if isinstance(exc,ProviderError) and "HTTP 4" in str(exc) and "429" not in str(exc): raise
                if attempt<2: await asyncio.sleep((attempt+1)*1.2)
        raise ProviderError(f"WatchHentai unavailable after retries: {last}")
    def _rows(self,data: Any) -> list[dict[str,Any]]:
        rows=data if isinstance(data,list) else data.get("results") or data.get("items") or data.get("series") or []
        out=[]
        for x in rows:
            if not isinstance(x,dict): continue
            slug=str(x.get("slug") or x.get("url") or "").rstrip("/").split("/")[-1]
            title=str(x.get("title") or x.get("name") or "")
            if title and re.fullmatch(r"[A-Za-z0-9-]+",slug):
                count=next((x.get(k) for k in ("episodeCount","episode_count","totalEpisodes","total_episodes","episodesCount","episodes_count","episodeTotal","episode_total") if x.get(k) is not None),None)
                if count is None and isinstance(x.get("episodes"),list): count=len(x["episodes"])
                out.append({"title":title,"slug":slug,"poster":str(x.get("poster") or x.get("cover") or ""),"episodeCount":count})
        return out
    async def search(self, query: str) -> list[dict[str,Any]]:
        q=query.strip()
        if not q:return []
        search_error = None
        try:
            data = await self.get("/search?q="+quote(q))
            rows = self._rows(data)
            if rows:
                return rows[:10]
        except Exception as exc:
            search_error = exc
            __import__("logging").getLogger("hanimenew").warning(
                "WatchHentai search endpoint failed for %s: %s", q, exc
            )

        # The API's search-page parser can legitimately return an empty list
        # when WatchHentai changes its HTML markup. Search multiple series
        # archive pages rather than only page one; the API supports ?page=N.
        norm = re.sub(r"[^a-z0-9]+", " ", q.casefold()).strip()
        matched: dict[str, dict[str, Any]] = {}
        archive_errors = []
        for page in range(1, 6):
            try:
                data = await self.get("/series?page="+str(page))
                for row in self._rows(data):
                    title_norm = re.sub(r"[^a-z0-9]+", " ", row["title"].casefold()).strip()
                    slug_norm = re.sub(r"[^a-z0-9]+", " ", row["slug"].casefold()).strip()
                    if norm and (norm in title_norm or title_norm in norm or norm in slug_norm):
                        matched[row["slug"]] = row
            except Exception as exc:
                archive_errors.append(str(exc))
                __import__("logging").getLogger("hanimenew").warning(
                    "WatchHentai series archive page %s failed: %s", page, exc
                )
                # If page one fails, later pages are unlikely to help.
                if page == 1:
                    break
        if matched:
            return list(matched.values())[:10]
        if search_error and archive_errors:
            raise ProviderError(
                f"WatchHentai search failed ({search_error}); archive fallback failed ({archive_errors[0]})"
            )
        if search_error:
            raise search_error
        return []

    async def series(self, slug: str) -> dict[str,Any]:
        if not re.fullmatch(r"[A-Za-z0-9-]+",slug): raise ProviderError("Invalid series slug")
        data=await self.get("/series/"+quote(slug,safe=""))
        eps=[]
        for ep in data.get("episodes") or []:
            ep_slug=str(ep.get("url") or ep.get("slug") or "").rstrip("/").split("/")[-1]
            if re.fullmatch(r"[A-Za-z0-9-]+",ep_slug):
                eps.append({"number":int(ep.get("number") or 0),"title":str(ep.get("title") or "Episode"),"slug":ep_slug})
        return {"title":str(data.get("title") or slug),"slug":slug,"poster":str(data.get("poster") or data.get("seriesPoster") or ""),"synopsis":str(data.get("synopsis") or ""),"genres":data.get("genres") or [],"episodes":eps}
    @staticmethod
    def _unwrap_player_source(raw: str) -> str:
        """Extract a direct CDN URL from a JWPlayer iframe or a wrapped source URL."""
        value = unescape(str(raw or "").replace("\\/", "/").strip())
        if not value:
            return ""
        for _ in range(4):
            try:
                parsed = urlparse(value)
                query = parse_qs(parsed.query)
                embedded = (query.get("source") or query.get("file") or query.get("url") or [""])[0]
            except Exception:
                embedded = ""
            if not embedded or embedded == value:
                break
            value = unquote(embedded).strip()
        parsed = urlparse(value)
        if parsed.scheme not in ("https", "http") or not parsed.netloc:
            return ""
        if parsed.hostname and (parsed.hostname.lower() == "watchhentai.net" or parsed.hostname.lower().endswith(".watchhentai.net")):
            return ""
        return value

    @staticmethod
    def _is_probable_media(url: str, mime: str = "", allow_extensionless: bool = False) -> bool:
        parsed = urlparse(url)
        path = parsed.path.lower()
        if re.search(r"[.](mp4|m3u8|mpd|webm|mkv|mov|ts)(?:$)", path):
            return True
        mime = str(mime or "").lower()
        return mime.startswith("video/") or "mpegurl" in mime or (allow_extensionless and bool(parsed.netloc))

    @staticmethod
    def _extract_download_links(page_html: str) -> list[dict[str, str]]:
        """Parse WatchHentai's actual download-button markup into CDN candidates."""
        soup = BeautifulSoup(page_html, "lxml")
        containers = soup.select("._4continuar")
        # If the site changes its wrapper class, inspect only controls that
        # explicitly look like download/quality actions. Never treat every
        # external navigation/social link on the page as a video candidate.
        if not containers:
            containers = [soup]
        found: dict[str, dict[str, str]] = {}
        patterns = [
            re.compile(r"""(?:window[.])?location[.]href\s*=\s*['"]([^'"]+)['"]""", re.I),
            re.compile(r"""(?:window[.])?location[.]assign[(]\s*['"]([^'"]+)['"]""", re.I),
            re.compile(r"""window[.]open[(]\s*['"]([^'"]+)['"]""", re.I),
        ]
        for container in containers:
            for button in container.select("button, a, [data-url], [data-href]"):
                label = button.get_text(" ", strip=True)
                classes = " ".join(button.get("class", []))
                if "watch online" in label.lower() or "play-circle" in classes:
                    continue
                raw_values = [
                    str(button.get("onclick") or ""),
                    str(button.get("href") or ""),
                    str(button.get("data-url") or ""),
                    str(button.get("data-href") or ""),
                ]
                extracted = []
                for raw in raw_values:
                    if not raw or raw == "#":
                        continue
                    if raw.startswith(("https://", "http://", "//", "/")):
                        extracted.append(raw)
                    for pattern in patterns:
                        match = pattern.search(raw)
                        if match:
                            extracted.append(match.group(1))
                if not soup.select("._4continuar"):
                    # Fallback markup: accept only controls whose visible text
                    # or attributes identify a download/quality action.
                    searchable = " ".join([label, classes, *raw_values]).casefold()
                    if not (re.search(r"\b\d{3,4}p\b", searchable)
                            or "download" in searchable or "fa-download" in searchable):
                        continue
                for raw in extracted:
                    candidate = urljoin("https://watchhentai.net/", unescape(raw).strip())
                    parsed = urlparse(candidate)
                    if (parsed.scheme in ("https", "http") and parsed.netloc
                            and parsed.hostname
                            and parsed.hostname.lower() not in {"watchhentai.net", "www.watchhentai.net"}
                            and not parsed.hostname.lower().endswith(".watchhentai.net")):
                        found[candidate] = {"url": candidate, "label": label or "WatchHentai download"}
        return list(found.values())

    @staticmethod
    def _collect_video_sources(payload: Any, *, trust_download_sources: bool = False) -> list[dict[str, Any]]:
        """Collect only direct media candidates from the WatchHentai API schema.

        The API exposes player.sources on /watch and direct CDN sources on
        /download. A landing page must never be relabelled as video/mp4 merely
        because it appears in a field named src or url.
        """
        found: dict[str, dict[str, Any]] = {}
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
            "Referer": "https://watchhentai.net/",
            "Origin": "https://watchhentai.net",
        }
        media_extensions = {".mp4", ".m3u8", ".m3u", ".mpd", ".webm", ".mkv", ".mov", ".ts"}

        def add(raw: Any, label: str, mime: str = "", *, allow_extensionless: bool = False) -> None:
            if not isinstance(raw, str) or not raw.strip():
                return
            value = unescape(raw.strip()).replace("\\/", "/").replace("&amp;", "&")
            for _ in range(3):
                decoded = unquote(value)
                if decoded == value:
                    break
                value = decoded
            # JWPlayer/Plyr wrappers put the real CDN stream into ?source=.
            parsed = urlparse(value)
            if parsed.scheme in ("https", "http") and parsed.netloc:
                embedded = (parse_qs(parsed.query).get("source")
                            or parse_qs(parsed.query).get("file")
                            or parse_qs(parsed.query).get("url")
                            or [""])[0]
                if embedded:
                    value = unquote(unescape(embedded)).strip()
                    parsed = urlparse(value)
            if parsed.scheme not in ("https", "http") or not parsed.netloc:
                return
            path = parsed.path.lower()
            extension_media = any(path.endswith(ext) for ext in media_extensions)
            normalized_mime = str(mime or "").lower().strip()
            mime_media = (
                normalized_mime.startswith("video/")
                or "mpegurl" in normalized_mime
                or "dash+xml" in normalized_mime
                or normalized_mime in {"mp4", "m3u8", "m3u", "mpd", "hls"}
            )
            host = (parsed.hostname or "").lower().removeprefix("www.")
            # The API can expose the WatchHentai episode/download page in a
            # player field. Reject those pages unless the URL itself is a media file.
            if host == "watchhentai.net" and not extension_media:
                return
            if not (extension_media or mime_media or allow_extensionless):
                return
            if value in found:
                return
            source_type = normalized_mime or (
                "application/vnd.apple.mpegurl" if path.endswith((".m3u8", ".m3u"))
                else "application/dash+xml" if path.endswith(".mpd")
                else "video/mp4" if extension_media else ""
            )
            found[value] = {
                "url": value,
                "label": str(label or "WatchHentai source"),
                "type": source_type,
                "headers": headers,
                "is_hls": "mpegurl" in source_type or source_type in {"hls", "m3u8"} or path.endswith((".m3u8", ".m3u")),
            }

        def scan(node: Any, key: str = "", inherited_mime: str = "", depth: int = 0) -> None:
            if depth > 8 or node is None:
                return
            if isinstance(node, list):
                for item in node:
                    scan(item, key, inherited_mime, depth + 1)
                return
            if isinstance(node, dict):
                local_mime = str(node.get("type") or node.get("mimeType") or node.get("mime") or inherited_mime or "")
                media_keys = ("src", "file", "url", "downloadUrl", "originalSrc", "alternateSrc")
                media_key_set = set(media_keys)
                for candidate_key in media_keys:
                    candidate = node.get(candidate_key)
                    if isinstance(candidate, str):
                        add(candidate, str(node.get("label") or node.get("quality") or candidate_key), local_mime)
                for child_key, child in node.items():
                    if child_key not in media_key_set:
                        scan(child, child_key, local_mime, depth + 1)
                return
            if isinstance(node, str) and key.lower() in {
                "src", "file", "url", "href", "link", "downloadurl", "originalsrc", "alternatesrc"
            }:
                add(node, key or "WatchHentai source", inherited_mime)

        scan(payload)
        if isinstance(payload, dict):
            data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
            player = data.get("player") if isinstance(data.get("player"), dict) else {}
            # Preserve the API's explicit player.type (normally "mp4"/"m3u8").
            if player.get("src"):
                add(player["src"], "WatchHentai player", player.get("type") or "")
            for item in player.get("sources") or []:
                if isinstance(item, dict):
                    add(item.get("src") or item.get("file") or item.get("url"),
                        item.get("label") or item.get("quality") or "WatchHentai quality",
                        item.get("type") or item.get("mimeType") or "")
            # /api/download returns {sources:[{url,label,host}]}; these are the
            # provider's documented direct CDN candidates, but download_video
            # still validates the actual HTTP content-type and rejects HTML.
            download = data.get("download") if isinstance(data.get("download"), dict) else data
            for item in download.get("sources") or []:
                if isinstance(item, dict):
                    add(item.get("url") or item.get("src"),
                        item.get("label") or item.get("host") or "WatchHentai download",
                        item.get("type") or item.get("mimeType") or "",
                        allow_extensionless=trust_download_sources)
        def quality(source: dict[str, Any]) -> int:
            match = re.search(r"(\d{3,4})p", str(source.get("label") or ""), re.I)
            return int(match.group(1)) if match else 0
        return sorted(found.values(), key=quality, reverse=True)

    @staticmethod
    def _extract_player_page_sources(page_html: str) -> list[dict[str, Any]]:
        """Extract real JWPlayer/JSON-LD file URLs from API-provided iframe pages."""
        found: dict[str, dict[str, Any]] = {}

        def add(raw: str, label: str, mime: str = "video/mp4") -> None:
            value = unescape(str(raw or "")).replace("\\/", "/").strip()
            for _ in range(3):
                decoded = unquote(value)
                if decoded == value:
                    break
                value = decoded
            if not WatchHentaiProvider._is_probable_media(value, mime, False):
                return
            parsed = urlparse(value)
            if parsed.scheme not in ("https", "http") or not parsed.netloc:
                return
            if parsed.hostname and (
                parsed.hostname.lower() == "watchhentai.net"
                or parsed.hostname.lower().endswith(".watchhentai.net")
            ):
                return
            found[value] = {
                "url": value,
                "label": label,
                "type": mime or "video/mp4",
                "headers": {
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
                    "Referer": "https://watchhentai.net/",
                    "Origin": "https://watchhentai.net",
                },
                "is_hls": "mpegurl" in str(mime).lower() or value.lower().split("?", 1)[0].endswith((".m3u8", ".m3u")),
            }

        # The documented player page commonly exposes var jw = {"file": "..."}.
        jw = re.search(r"var\s+jw\s*=\s*(\{[\s\S]*?\})\s*(?:</script>|;)", page_html, re.I)
        if jw:
            file_match = re.search(r"""["']file["']\s*:\s*["']([^"']+)["']""", jw.group(1), re.I)
            if file_match:
                add(file_match.group(1), "WatchHentai JWPlayer file")

        # Some player versions expose quality-specific sources arrays instead.
        for block in re.findall(r"sources\s*:\s*\[([\s\S]*?)\]", page_html, re.I):
            for entry in re.finditer(r"\{([\s\S]*?)\}", block):
                body = entry.group(1)
                file_match = re.search(r"""["']?(?:file|src)["']?\s*:\s*["']([^"']+)["']""", body, re.I)
                if not file_match:
                    continue
                type_match = re.search(r"""["']?type["']?\s*:\s*["']([^"']+)["']""", body, re.I)
                label_match = re.search(r"""["']?label["']?\s*:\s*["']([^"']+)["']""", body, re.I)
                add(file_match.group(1), label_match.group(1) if label_match else "WatchHentai player quality",
                    type_match.group(1) if type_match else "video/mp4")

        # JSON-LD can be the only source when the player script is minified.
        for match in re.finditer(
            r"<script[^>]+type=['\"]application/ld\+json['\"][^>]*>([\s\S]*?)</script>",
            page_html, re.I,
        ):
            try:
                value = json.loads(match.group(1).strip())
                if isinstance(value, dict):
                    add(str(value.get("contentUrl") or ""), "WatchHentai player schema",
                        str(value.get("encodingFormat") or "video/mp4"))
            except Exception:
                continue

        return list(found.values())

    async def watch(self, slug: str) -> dict[str,Any]:
        if not re.fullmatch(r"[A-Za-z0-9-]+", slug):
            raise ProviderError("Invalid episode slug")
        encoded_slug = quote(slug, safe="")
        watch_data: dict[str, Any] = {}
        download_data: dict[str, Any] = {}
        watch_error = None
        download_error = None
        try:
            watch_data = await self.get("/watch/" + encoded_slug)
        except Exception as exc:
            watch_error = exc
            __import__("logging").getLogger("hanimenew").warning(
                "WatchHentai /watch API failed for %s: %s", slug, exc
            )

        # The dedicated /download endpoint is the preferred source: it
        # returns WatchHentai's quality-specific external download candidates.
        # Keep /watch/player streams as fallbacks because they may be stale.
        sources: list[dict[str, Any]] = []

        # Always inspect both player URLs, even when the API already returned a
        # candidate. The existing candidate may be a stale CDN object (404).
        player = watch_data.get("player") if isinstance(watch_data.get("player"), dict) else {}
        player_urls = [
            value for value in (player.get("originalSrc"), player.get("alternateSrc"))
            if isinstance(value, str) and value.startswith(("https://", "http://"))
        ]
        player_scrape_errors = []
        browser_headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": "https://watchhentai.net/",
        }
        timeout = aiohttp.ClientTimeout(total=25, connect=10)
        for player_url in dict.fromkeys(player_urls):
            try:
                async with aiohttp.ClientSession(timeout=timeout, headers=browser_headers) as session:
                    async with session.get(player_url, allow_redirects=True) as response:
                        if response.status >= 400:
                            player_scrape_errors.append(f"player HTTP {response.status}")
                            continue
                        player_html = await response.text()
                for item in self._extract_player_page_sources(player_html):
                    candidate = self._collect_video_sources({"sources": [item]})
                    for source in candidate:
                        if not any(existing["url"] == source["url"] for existing in sources):
                            sources.append(source)
            except Exception as exc:
                player_scrape_errors.append(str(exc)[:180])
                __import__("logging").getLogger("hanimenew").warning(
                    "WatchHentai iframe-player scrape failed for %s: %s", slug, exc
                )

        # Always query /download, not only when /watch returns zero candidates.
        # Some API versions provide a misleading player.src landing page while
        # /download contains the real quality-specific CDN links.
        try:
            download_data = await self.get("/download/" + encoded_slug)
            for source in self._collect_video_sources(download_data, trust_download_sources=True):
                source["_priority"] = 0
                if not any(existing["url"] == source["url"] for existing in sources):
                    sources.append(source)
        except Exception as exc:
            download_error = exc
            __import__("logging").getLogger("hanimenew").warning(
                "WatchHentai /download API failed for %s: %s", slug, exc
            )

        # Always scrape the canonical download page and both known page URLs.
        # The API may return one stale HStorage URL while the download page still
        # exposes alternate mirrors (e.g. XUpload). A non-empty source list is
        # not proof that any CDN is alive; the worker validates every candidate.
        direct_scrape_error = None
        player = watch_data.get("player") if isinstance(watch_data.get("player"), dict) else {}
        page_urls = [
            str(player.get("downloadUrl") or ""),
            str(download_data.get("downloadUrl") or ""),
            str(watch_data.get("downloadUrl") or ""),
            f"https://watchhentai.net/download/{encoded_slug}/",
            f"https://watchhentai.net/videos/{encoded_slug}/",
        ]
        browser_headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": "https://watchhentai.net/",
        }
        timeout = aiohttp.ClientTimeout(total=30, connect=10)
        for page_url in dict.fromkeys(url for url in page_urls if url.startswith(("https://", "http://"))):
            try:
                async with aiohttp.ClientSession(timeout=timeout, headers=browser_headers) as session:
                    async with session.get(page_url, allow_redirects=True) as response:
                        if response.status >= 400:
                            direct_scrape_error = f"download page HTTP {response.status}"
                            continue
                        page_html = await response.text()
                        for item in self._extract_download_links(page_html):
                            source = self._collect_video_sources(
                                {"sources": [{"url": item["url"], "label": item["label"]}]},
                                trust_download_sources=True,
                            )
                            for candidate in source:
                                if not any(existing["url"] == candidate["url"] for existing in sources):
                                    sources.append(candidate)
            except Exception as exc:
                direct_scrape_error = exc
                __import__("logging").getLogger("hanimenew").warning(
                    "WatchHentai direct download scrape failed for %s at %s: %s",
                    slug, urlparse(page_url).path, exc
                )

        # Add /watch and player candidates after /download candidates so the
        # uploader attempts the actual download-page mirrors first.
        for source in self._collect_video_sources(watch_data):
            source.setdefault("_priority", 1)
            if not any(existing["url"] == source["url"] for existing in sources):
                sources.append(source)
        sources.sort(key=lambda item: int(item.get("_priority", 1)))

        if not sources:
            def keys(value: Any) -> str:
                return ",".join(sorted(value.keys())) if isinstance(value, dict) else "none"
            raise ProviderError(
                f"WatchHentai could not resolve a direct media source for '{slug}'. "
                f"/watch fields=[{keys(watch_data)}], player fields=[{keys(watch_data.get('player') if isinstance(watch_data, dict) else None)}], "
                f"/download fields=[{keys(download_data)}]. "
                f"{'watch API: ' + str(watch_error) + '. ' if watch_error else ''}"
                f"{'download API: ' + str(download_error) + '. ' if download_error else ''}"
                f"{'player scrape: ' + '; '.join(player_scrape_errors) + '. ' if player_scrape_errors else ''}"
                f"{'page scrape: ' + str(direct_scrape_error) if direct_scrape_error else ''}"
            )

        meta = watch_data if watch_data else download_data
        player = meta.get("player") if isinstance(meta.get("player"), dict) else {}
        return {
            "title": str(meta.get("seriesTitle") or meta.get("title") or download_data.get("seriesTitle") or slug),
            "synopsis": str(meta.get("synopsis") or meta.get("description") or download_data.get("synopsis") or ""),
            "poster": str(meta.get("seriesPoster") or meta.get("thumbnail") or download_data.get("thumbnail") or player.get("thumbnail") or ""),
            "sources": sources,
        }

class MyAnimeListProvider:
    def __init__(self, client_id: str): self.client_id=client_id
    @staticmethod
    def norm(value: str) -> str:
        value=unicodedata.normalize("NFKD",value.casefold())
        return re.sub(r"[^a-z0-9]+"," ",value).strip()
    @classmethod
    def score(cls,a: str,b: str) -> float:
        x,y=cls.norm(a),cls.norm(b)
        if not x or not y:return 0.0
        if x==y:return 1.0
        if x in y or y in x:return .94
        aa,bb=set(x.split()),set(y.split())
        return 2*len(aa&bb)/(len(aa)+len(bb))
    async def find(self, query: str) -> dict[str,Any] | None:
        if not self.client_id or not query.strip():return None
        url="https://api.myanimelist.net/v2/anime?q="+quote(query[:120])+"&limit=20&nsfw=true&fields=alternative_titles,synopsis"
        payload=await Http().json(url,headers={"X-MAL-CLIENT-ID":self.client_id,"Accept":"application/json"})
        candidates=[]
        for row in payload.get("data") or []:
            node=row.get("node") or row
            alt=node.get("alternative_titles") or {}
            names=[node.get("title",""),alt.get("en",""),alt.get("ja",""),*(alt.get("synonyms") or [])]
            score=max((self.score(query,str(name)) for name in names),default=0)
            if node.get("id") and score>=.68:candidates.append((score,node))
        if not candidates:return None
        _,best=max(candidates,key=lambda x:x[0])
        detail=await Http().json(f"https://api.myanimelist.net/v2/anime/{best['id']}?fields=id,title,main_picture,synopsis,genres,start_date,num_episodes,status,studios,alternative_titles,mean,media_type",headers={"X-MAL-CLIENT-ID":self.client_id})
        return {"title":detail.get("title") or best.get("title") or query,"synopsis":detail.get("synopsis") or best.get("synopsis") or "","poster":(detail.get("main_picture") or {}).get("large") or (detail.get("main_picture") or {}).get("medium") or "","genres":[x.get("name","") for x in detail.get("genres") or []],"year":str(detail.get("start_date") or "")[:4],"studio":", ".join(x.get("name","") for x in detail.get("studios") or []),"totalEpisodes":detail.get("num_episodes"),"status":detail.get("status"),"type":detail.get("media_type"),"rating":detail.get("mean")}
