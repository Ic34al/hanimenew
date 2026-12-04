from __future__ import annotations
import logging
from difflib import SequenceMatcher
import aiohttp
LOG=logging.getLogger("hanimenew.metadata")
FIELDS="id,title,main_picture,synopsis,mean,genres,studios,year,num_episodes,status"
def _clean(v):return " ".join(str(v or "").replace("\\n"," ").split()).strip()
def _score(title,node):
    q=_clean(title).casefold(); vals=[node.get("title","")]
    alts=node.get("alternative_titles") or {}
    vals.extend(alts.get("en") or []); vals.extend(alts.get("ja") or [])
    return max((SequenceMatcher(None,q,_clean(v).casefold()).ratio() for v in vals if v),default=0.0)
def merge_mal_metadata(current,candidate):
    result=dict(current or {}); node=candidate.get("node") if isinstance(candidate.get("node"),dict) else candidate
    pic=node.get("main_picture") or {}
    if not result.get("poster"):result["poster"]=pic.get("large") or pic.get("medium") or ""
    if not result.get("synopsis"):result["synopsis"]=_clean(node.get("synopsis"))
    if not result.get("rating") and node.get("mean") is not None:result["rating"]=node["mean"]
    if not result.get("year") and node.get("year") is not None:result["year"]=node["year"]
    if not result.get("total_episodes") and node.get("num_episodes") is not None:result["total_episodes"]=node["num_episodes"]
    if not result.get("status") and node.get("status"):result["status"]=str(node["status"]).replace("_"," ").title()
    if not result.get("studio"):
        studios=node.get("studios") or []
        if studios:result["studio"]=", ".join(x.get("name","") for x in studios if x.get("name"))
    if not result.get("genres"):
        result["genres"]=[x.get("name","") for x in (node.get("genres") or []) if x.get("name")]
    result["mal_id"]=node.get("id"); return result
async def enrich_metadata(current,client_id=""):
    """Use official MAL v2 only when configured; HentaiHaven fields always win."""
    result=dict(current or {})
    if not client_id or not _clean(result.get("title")):return result
    title=_clean(result["title"])
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12,connect=5)) as s:
            async with s.get("https://api.myanimelist.net/v2/anime",params={"q":title,"limit":"5","fields":FIELDS},headers={"X-MAL-CLIENT-ID":client_id}) as r:
                r.raise_for_status(); payload=await r.json(content_type=None)
        rows=payload.get("data") or []
        if not rows:return result
        best=max(rows,key=lambda row:_score(title,row.get("node") or {}))
        if _score(title,best.get("node") or {})<0.78:return result
        return merge_mal_metadata(result,best)
    except Exception as exc:
        LOG.warning("MAL metadata enrichment skipped for %s: %s",title,type(exc).__name__); return result
