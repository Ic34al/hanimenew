from __future__ import annotations
import asyncio, re, unicodedata
from typing import Any
from urllib.parse import quote, urlparse, urljoin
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
    async def search(self, query: str, page: int = 1, per_page: int = 10) -> dict[str, Any]:
        payload = await Http().json(self.SEARCH_URL, headers={"Accept":"application/json","Referer":"https://hanime.tv/"})
        rows = payload if isinstance(payload, list) else payload.get("data", [])
        q = query.strip().casefold()
        hits = []
        for row in rows:
            if not isinstance(row, dict): continue
            searchable = " ".join(map(str, [row.get("name",""),row.get("slug",""),row.get("description",""),row.get("search_titles",""),*(row.get("titles") or [])])).casefold()
            if not q or q in searchable:
                hits.append({"title":str(row.get("name") or ""), "slug":str(row.get("slug") or ""),
                    "poster":str(row.get("poster_url") or ""), "cover":str(row.get("cover_url") or ""),
                    "description":str(row.get("description") or ""), "tags":row.get("tags") or [],
                    "rating":row.get("rating"), "raw":row})
        hits.sort(key=lambda x: int(x["raw"].get("created_at_unix") or 0), reverse=True)
        page=max(1,page); per_page=max(1,min(50,per_page)); total=len(hits)
        return {"results":hits[(page-1)*per_page:page*per_page],"total":total,"page":page,"pages":(total+per_page-1)//per_page}
    async def streams(self, slug: str) -> list[dict[str, Any]]:
        # Try the legacy public video API first; some hosted IPs receive 403
        # from the newer rapi manifest endpoint even for valid public slugs.
        browser = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
            "Accept": "application/json, text/plain, */*",
            "Origin": "https://hanime.tv",
            "Referer": "https://hanime.tv/",
        }
        last_error = None
        async with aiohttp.ClientSession(timeout=Http.timeout, headers=browser) as session:
            # Warm up the site session for providers that require browser cookies.
            try:
                async with session.get("https://hanime.tv/videos/hentai/" + quote(slug, safe="")) as warm:
                    await warm.read()
            except Exception:
                pass
            endpoints = [
                ("https://hanime.tv/api/v8/video?id=" + quote(slug, safe=""), {}),
            ]
            import secrets, time
            endpoints.append((
                "https://hanime.tv/rapi/v7/videos_manifests/" + quote(slug, safe=""),
                {"x-signature": secrets.token_hex(16), "x-time": str(int(time.time())), "x-signature-version": "web2"},
            ))
            for url, extra in endpoints:
                try:
                    async with session.get(url, headers=extra) as response:
                        if response.status >= 400:
                            last_error = ProviderError(f"HTTP {response.status} from hanime.tv")
                            continue
                        payload = await response.json(content_type=None)
                    manifest = payload.get("videos_manifest") or payload.get("data", {}).get("videos_manifest") or {}
                    servers = manifest.get("servers") or []
                    out = []
                    for server in servers:
                        for item in server.get("streams") or []:
                            if item.get("url") and item.get("kind") not in ("premium_alert", "promotion"):
                                out.append({"url": item["url"], "label": str(item.get("label") or item.get("height") or "Hanime stream"), "height": item.get("height")})
                    if out:
                        return sorted(out, key=lambda x: int(x.get("height") or 0), reverse=True)
                    last_error = ProviderError("Hanime returned no downloadable streams for this video.")
                except Exception as exc:
                    last_error = exc
        raise ProviderError(f"Hanime stream lookup failed: {last_error}")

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
        try:
            rows=self._rows(await self.get("/search?q="+quote(q)))
            if rows:return rows[:10]
        except Exception as search_error:
            first_error=search_error
        else: first_error=None
        rows=self._rows(await self.get("/series"))
        norm=q.casefold()
        matched=[x for x in rows if norm in x["title"].casefold() or norm in x["slug"].casefold()]
        if matched:return matched[:10]
        if first_error: raise first_error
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
    async def watch(self, slug: str) -> dict[str,Any]:
        if not re.fullmatch(r"[A-Za-z0-9-]+",slug): raise ProviderError("Invalid episode slug")
        data=await self.get("/watch/"+quote(slug,safe=""))
        sources=[]
        def scan(obj: Any, depth: int = 0):
            if depth>7:return
            if isinstance(obj,dict):
                mime=str(obj.get("type") or obj.get("mimeType") or obj.get("mime") or "")
                for key in ("src","file","url","downloadUrl","originalSrc","alternateSrc"):
                    val=obj.get(key)
                    if isinstance(val,str) and val.startswith("https://"):
                        path=urlparse(val).path.lower()
                        if re.search(r"\.(mp4|m3u8|mpd|webm|mkv|mov|ts)$",path) or mime.startswith("video/") or "mpegurl" in mime:
                            sources.append({"url":val,"label":str(obj.get("label") or obj.get("quality") or key),"type":mime})
                for val in obj.values():scan(val,depth+1)
            elif isinstance(obj,list):
                for val in obj:scan(val,depth+1)
        scan(data)
        unique={x["url"]:x for x in sources}
        if not unique: raise ProviderError("No direct downloadable video source was found for this episode.")
        return {"title":str(data.get("seriesTitle") or data.get("title") or slug),"synopsis":str(data.get("synopsis") or data.get("description") or ""),"poster":str(data.get("seriesPoster") or data.get("thumbnail") or ""),"sources":list(unique.values())}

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
