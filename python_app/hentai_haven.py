from __future__ import annotations

import base64
import json
import re
from urllib.parse import urljoin, urlparse
import aiohttp
from bs4 import BeautifulSoup
from .providers import ProviderError


def _rot13(value: str) -> str:
    return value.translate(str.maketrans(
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz",
        "NOPQRSTUVWXYZABCDEFGHIJKLMnopqrstuvwxyzabcdefghijklm",
    ))


def _b64_text(value: str) -> str:
    try:
        return base64.b64decode(value + "=" * (-len(value) % 4)).decode("utf-8")
    except Exception as exc:
        raise ProviderError("HentaiHaven returned an invalid encoded player token.") from exc


class HentaiHavenProvider:
    def __init__(self, base_url: str = "https://hentaihaven.xxx"):
        self.base = base_url.rstrip("/")

    async def _get_text(self, url: str, referer: str | None = None) -> str:
        headers = {"User-Agent": "Mozilla/5.0", "Accept": "text/html,application/xhtml+xml"}
        if referer:
            headers["Referer"] = referer
        timeout = aiohttp.ClientTimeout(total=25, connect=10)
        async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
            async with session.get(url, allow_redirects=True) as response:
                if response.status >= 400:
                    raise ProviderError(f"HentaiHaven HTTP {response.status} from {urlparse(url).hostname}")
                return await response.text()

    async def search(self, query: str) -> list[dict]:
        from urllib.parse import quote
        html = await self._get_text(self.base + "/?s=" + quote(query) + "&post_type=wp-manga")
        soup = BeautifulSoup(html, "html.parser")
        rows = []
        for item in soup.select(".c-tabs-item__content"):
            link = item.select_one(".c-image-hover a")
            title = item.select_one(".post-title h3")
            image = item.select_one(".c-image-hover img")
            if not link or not title:
                continue
            slug = (urlparse(link.get("href", "")).path.strip("/").split("/")[-1])
            if slug:
                rows.append({"title": title.get_text(" ", strip=True), "slug": slug,
                             "poster": (image.get("data-src") or image.get("src") or "") if image else ""})
        return rows[:10]

    async def series(self, slug: str) -> dict:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", slug):
            raise ProviderError("Invalid HentaiHaven series slug.")
        page_url = self.base + "/watch/" + slug
        soup = BeautifulSoup(await self._get_text(page_url), "html.parser")
        title = soup.select_one(".post-title h1")
        cover = soup.select_one(".summary_image img")
        summary = soup.select_one(".description-summary")
        episodes = []
        chapter_nodes = soup.select("li.wp-manga-chapter")
        total = len(chapter_nodes)
        for index, node in enumerate(chapter_nodes):
            link = node.select_one("a")
            if not link or not link.get("href"):
                continue
            path = [x for x in urlparse(link["href"]).path.split("/") if x]
            encoded_path = "/".join(path[-2:])
            encoded = base64.b64encode(encoded_path.encode()).decode()
            episodes.append({"number": total-index, "title": link.get_text(" ", strip=True),
                             "slug": encoded, "id": encoded})
        episodes.sort(key=lambda x: x["number"])
        return {"title": title.get_text(" ", strip=True) if title else slug,
                "poster": (cover.get("data-src") or cover.get("src") or "") if cover else "",
                "synopsis": summary.get_text(" ", strip=True) if summary else "",
                "episodes": episodes}

    async def sources(self, encoded_episode_id: str) -> dict:
        episode_path = _b64_text(encoded_episode_id)
        if not episode_path or ".." in episode_path.split("/"):
            raise ProviderError("Invalid HentaiHaven episode identifier.")
        page_url = urljoin(self.base + "/", "watch/" + episode_path)
        page = BeautifulSoup(await self._get_text(page_url), "html.parser")
        iframe = page.select_one(".player_logic_item iframe, #player iframe, .video-player iframe, iframe[src], iframe[data-src], iframe[data-lazy-src]")
        iframe_src = (iframe.get("src") or iframe.get("data-src") or iframe.get("data-lazy-src") or iframe.get("data-url")) if iframe else None
        if not iframe_src:
            raise ProviderError("HentaiHaven episode page has no playable iframe.")
        iframe_url = urljoin(page_url, iframe_src)
        iframe_html = BeautifulSoup(await self._get_text(iframe_url, page_url), "html.parser")
        token_node = iframe_html.select_one('meta[name="x-secure-token"]')
        token = (token_node.get("content") or "").replace("sha512-", "") if token_node else ""
        if not token:
            raise ProviderError("HentaiHaven player did not provide its secure token.")
        try:
            step1 = _rot13(token)
            step2 = _rot13(_b64_text(step1))
            step3 = _rot13(_b64_text(step2))
            payload = json.loads(_b64_text(step3))
        except Exception as exc:
            raise ProviderError("Could not decode HentaiHaven player metadata.") from exc
        data = aiohttp.FormData()
        data.add_field("action", "zarat_get_data_player_ajax")
        data.add_field("a", str(payload["en"]))
        data.add_field("b", str(payload["iv"]))
        api_url = (payload.get("uri") or "https://hentaihaven.xxx/wp-content/plugins/player-logic/").rstrip("/") + "/api.php"
        timeout = aiohttp.ClientTimeout(total=25, connect=10)
        async with aiohttp.ClientSession(timeout=timeout, headers={"User-Agent": "Mozilla/5.0", "Referer": iframe_url}) as session:
            async with session.post(api_url, data=data) as response:
                if response.status >= 400:
                    raise ProviderError(f"HentaiHaven player API HTTP {response.status}.")
                result = await response.json(content_type=None)
        sources = (result.get("data") or {}).get("sources") or []
        usable = [{"url": x.get("src"), "label": x.get("label") or x.get("type") or "HentaiHaven",
                   "headers": {"Referer": iframe_url}} for x in sources if isinstance(x, dict) and x.get("src")]
        if not usable:
            raise ProviderError("HentaiHaven player returned no downloadable video streams.")
        return {"title": episode_path.split("/")[-1], "poster": (result.get("data") or {}).get("image") or "",
                "sources": usable}
