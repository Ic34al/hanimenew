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
                found[src] = {
                    "url": src,
                    "label": f"{stream.get('height') or ''}p".strip("p") or str(kind or "Hanime stream"),
                    "height": stream.get("height"),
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
        # The upstream API nests the player payload under data.player. Its
        # primary URL can be extensionless, so parse documented player fields
        # explicitly before recursively scanning alternate source objects.
        player=data.get("player") if isinstance(data.get("player"),dict) else {}
        documented=[]
        documented.extend(player.get("sources") or [])
        if player.get("src"):
            documented.append({"src":player.get("src"),"type":"video/"+str(player.get("type") or "mp4"),
                               "label":"WatchHentai direct"})
        for item in documented:
            if not isinstance(item,dict): continue
            val=item.get("src") or item.get("url") or item.get("file")
            if isinstance(val,str) and urlparse(val).scheme in ("https","http") and urlparse(val).netloc:
                sources.append({"url":val,"label":str(item.get("label") or item.get("quality") or "WatchHentai"),
                                "type":str(item.get("type") or item.get("mimeType") or "video/mp4")})
        def scan(obj: Any, depth: int = 0):
            if depth>8:return
            if isinstance(obj,dict):
                mime=str(obj.get("type") or obj.get("mimeType") or obj.get("mime") or "")
                for key in ("src","file","url","downloadUrl","originalSrc","alternateSrc"):
                    val=obj.get(key)
                    if isinstance(val,str) and urlparse(val).scheme in ("https","http") and urlparse(val).netloc:
                        path=urlparse(val).path.lower()
                        if (re.search(r"\.(mp4|m3u8|mpd|webm|mkv|mov|ts)$",path)
                            or mime.startswith("video/") or "mpegurl" in mime):
                            sources.append({"url":val,"label":str(obj.get("label") or obj.get("quality") or key),"type":mime})
                for val in obj.values():scan(val,depth+1)
            elif isinstance(obj,list):
                for val in obj:scan(val,depth+1)
        scan(data)
        unique={x["url"]:x for x in sources}
        if not unique: raise ProviderError(
            f"WatchHentai API returned episode metadata but no playable player source for '{slug}'."
        )
        return {"title":str(data.get("seriesTitle") or data.get("title") or slug),
                "synopsis":str(data.get("synopsis") or data.get("description") or ""),
                "poster":str(data.get("seriesPoster") or data.get("thumbnail") or player.get("thumbnail") or ""),
                "sources":list(unique.values())}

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
