from __future__ import annotations
import os, re
from typing import Any
from urllib.parse import quote, urlparse
import aiohttp

class HentaiApiError(RuntimeError):
    pass

class HentaiApiProvider:
    """Client for a self-hosted mdtahseen7/HENTAI_API instance."""
    PROVIDERS = {"hanime", "hh", "hentaitv", "hentaicity", "oppai"}
    SEARCH = {"hanime":"api/hanime/search/{q}", "hh":"api/hh/search/{q}",
              "hentaitv":"api/hentaitv/search/{q}", "oppai":"api/oppai/search/{q}"}
    INFO = {"hanime":"api/hanime/{id}", "hh":"api/hh/{id}",
            "hentaitv":"api/hentaitv/info/{id}", "hentaicity":"api/hentaicity/info/{id}"}
    SOURCES = {"hanime":"api/hanime/streams/{id}", "hh":"api/hh/sources/{id}",
               "hentaitv":"api/hentaitv/watch/{id}", "hentaicity":"api/hentaicity/watch/{id}",
               "oppai":"api/oppai/watch/{id}"}
    REFERERS = {"hanime":"https://hanime.tv/", "hh":"https://hentaihaven.xxx/",
                "hentaitv":"https://hentaitv.com/", "hentaicity":"https://hentaicity.com/",
                "oppai":"https://oppai.stream/"}
    UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"

    def __init__(self, base_url: str = ""):
        self.base_url = (base_url or os.getenv("HENTAI_API_BASE_URL", "")).strip().rstrip("/")
        self.api_key = os.getenv("HENTAI_API_KEY", "").strip()

    def _base(self) -> str:
        if not self.base_url:
            raise HentaiApiError("Set HENTAI_API_BASE_URL to your deployed HENTAI_API HTTPS URL.")
        parsed = urlparse(self.base_url)
        if parsed.scheme != "https" or not parsed.netloc:
            raise HentaiApiError("HENTAI_API_BASE_URL must be a valid HTTPS URL.")
        return self.base_url

    async def _get(self, route: str) -> Any:
        headers = {"Accept":"application/json", "User-Agent":self.UA}
        if self.api_key:
            headers["x-api-key"] = self.api_key
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=35, connect=10), headers=headers) as session:
                async with session.get(self._base()+"/"+route.lstrip("/"), allow_redirects=True) as response:
                    if response.status >= 400:
                        raise HentaiApiError(f"HENTAI_API HTTP {response.status}: {(await response.text())[:200]}")
                    return await response.json(content_type=None)
        except HentaiApiError:
            raise
        except Exception as exc:
            raise HentaiApiError(f"Could not reach HENTAI_API ({type(exc).__name__}).") from exc

    @staticmethod
    def _walk(value: Any):
        if isinstance(value, dict):
            yield value
            for child in value.values(): yield from HentaiApiProvider._walk(child)
        elif isinstance(value, list):
            for child in value: yield from HentaiApiProvider._walk(child)

    async def search(self, provider: str, query: str) -> list[dict[str,str]]:
        provider, query = provider.lower().strip(), query.strip()
        if provider not in self.PROVIDERS: raise HentaiApiError("Use hanime, hh, hentaitv, hentaicity or oppai.")
        if provider not in self.SEARCH:
            raise HentaiApiError("HentaiCity search is not exposed by this API; use another provider.")
        if not query: raise HentaiApiError("Search query cannot be empty.")
        payload = await self._get(self.SEARCH[provider].format(q=quote(query, safe="")))
        rows = {}
        for item in self._walk(payload):
            title = str(item.get("title") or item.get("name") or "").strip()
            item_id = str(item.get("id") or item.get("slug") or "").strip()
            if not item_id and isinstance(item.get("url"), str): item_id = item["url"].rstrip("/").split("/")[-1]
            if title and re.fullmatch(r"[A-Za-z0-9._-]+", item_id):
                rows[item_id] = {"id":item_id, "title":title[:200],
                                 "poster":str(item.get("cover") or item.get("poster") or item.get("thumbnail") or "")}
        return list(rows.values())[:15]

    @staticmethod
    def _metadata(payload: Any, item_id: str) -> dict[str,Any]:
        meta = {"title":item_id, "poster":"", "synopsis":"", "genres":[]}
        for item in HentaiApiProvider._walk(payload):
            if meta["title"] == item_id: meta["title"] = str(item.get("title") or item.get("name") or item_id)
            if not meta["synopsis"]: meta["synopsis"] = str(item.get("synopsis") or item.get("description") or "")
            if not meta["poster"]:
                for key in ("poster","cover","thumbnail","image"):
                    value = item.get(key)
                    if isinstance(value,str) and value.startswith("https://"): meta["poster"] = value; break
            if not meta["genres"] and isinstance(item.get("genres"),list): meta["genres"] = item["genres"]
            for key in ("rating","episode","episode_number"):
                if item.get(key) is not None: meta[key] = item[key]
        return meta

    @staticmethod
    def _sources(payload: Any, provider: str) -> list[dict[str,Any]]:
        found = {}
        url_keys = ("url","src","stream","downloadURL","download_url","videoUrl","file")
        for item in HentaiApiProvider._walk(payload):
            url = next((item.get(k) for k in url_keys if isinstance(item.get(k),str)
                        and item.get(k).startswith(("https://","http://"))), None)
            if not url: continue
            fmt = str(item.get("format") or item.get("type") or item.get("mime_type") or item.get("mimeType") or item.get("extension") or "").lower()
            path = urlparse(url).path.lower()
            hls = "hls" in fmt or "mpegurl" in fmt or path.endswith((".m3u8",".m3u"))
            if "iframe" in fmt or "subtitle" in fmt or path.endswith((".srt",".vtt")): continue
            if not (hls or "mp4" in fmt or "video/" in fmt or item.get("quality") or item.get("height") or path.endswith((".mp4",".webm",".mkv",".mov",".mpd",".ts"))): continue
            headers = item.get("headers") if isinstance(item.get("headers"),dict) else {}
            headers = {str(k):str(v) for k,v in headers.items() if isinstance(v,(str,int,float))}
            headers.setdefault("User-Agent", HentaiApiProvider.UA)
            headers.setdefault("Referer", HentaiApiProvider.REFERERS[provider])
            found[url] = {"url":url, "label":str(item.get("label") or item.get("quality") or item.get("height") or fmt or provider),
                          "headers":headers, "is_hls":hls}
        return sorted(found.values(), key=lambda x:x["is_hls"])

    async def resolve(self, provider: str, item_id: str) -> dict[str,Any]:
        provider = provider.lower().strip()
        if provider not in self.PROVIDERS: raise HentaiApiError("Unsupported HENTAI_API provider.")
        if not re.fullmatch(r"[A-Za-z0-9._-]+", item_id): raise HentaiApiError("Invalid provider ID.")
        encoded = quote(item_id, safe="")
        info = await self._get(self.INFO[provider].format(id=encoded)) if provider in self.INFO else {}
        payload = await self._get(self.SOURCES[provider].format(id=encoded))
        sources = self._sources(payload, provider)
        if not sources:
            raise HentaiApiError("API returned no direct MP4/HLS source; iframe/webpage URLs are not downloadable media.")
        fallback = self._metadata(info, item_id)
        source_meta = self._metadata(payload, item_id)
        for key in ("title","poster","synopsis","genres","rating","episode","episode_number"):
            if fallback.get(key) in (None,"",[]): fallback[key] = source_meta.get(key)
        fallback["episode_label"] = str(fallback.get("episode") or fallback.get("episode_number") or item_id)
        return {"title":fallback["title"], "fallback":fallback, "sources":sources}
