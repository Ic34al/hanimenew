from __future__ import annotations
import asyncio, base64, io
from pathlib import Path
import aiohttp
from PIL import Image, ImageDraw, ImageFont, ImageOps
from .brand_asset import LOGO_JPEG_B64

W,H,LEFT=1280,720,500
PURPLE=(103,31,177)
def font(size,bold=False):
    for p in (["/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf","DejaVuSans-Bold.ttf"] if bold else ["/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf","DejaVuSans.ttf"]):
        try:return ImageFont.truetype(p,size)
        except OSError:pass
    return ImageFont.load_default()
def lines(draw,text,f,maxw,count):
    words=str(text or "").replace("\\n"," ").split(); out=[]; cur=""
    for word in words:
        nxt=(cur+" "+word).strip()
        if draw.textbbox((0,0),nxt,font=f)[2]<=maxw:cur=nxt
        else:
            if cur:out.append(cur)
            cur=word
        if len(out)>=count:break
    if cur and len(out)<count:out.append(cur)
    if len(out)==count and " ".join(out).replace("…","")!=" ".join(words):out[-1]=out[-1].rstrip(" .")+"…"
    return out
async def _image(url):
    if not url or not str(url).startswith(("https://","http://")):return None
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15,connect=6)) as s:
            async with s.get(str(url),headers={"User-Agent":"Mozilla/5.0"}) as r:
                r.raise_for_status(); data=await r.read()
        if not data or len(data)>15*1024*1024:return None
        return Image.open(io.BytesIO(data)).convert("RGB")
    except Exception:return None
def _logo():
    try:
        im=Image.open(io.BytesIO(base64.b64decode(LOGO_JPEG_B64))).convert("RGBA").resize((104,104),Image.Resampling.LANCZOS)
        mask=Image.new("L",im.size,0); ImageDraw.Draw(mask).ellipse((1,1,102,102),fill=255); im.putalpha(mask); return im
    except Exception:return None
async def make_episode_card(title,episode,poster_url,output,synopsis="",genres=None,rating=None,season=None,year=None,studio=None,total_episodes=None,status=None):
    poster=await _image(poster_url)
    canvas=Image.new("RGB",(W,H),(250,248,255)); d=ImageDraw.Draw(canvas)
    if poster:canvas.paste(ImageOps.fit(poster,(LEFT,H),method=Image.Resampling.LANCZOS),(0,0))
    else:
        for y in range(H):
            t=y/H; d.line((0,y,LEFT,y),fill=(int(90-35*t),int(45-20*t),int(135-40*t)))
    d.rectangle((0,500,LEFT,H),fill=(10,7,18,155))
    logo=_logo()
    if logo:canvas.paste(logo,(LEFT-122,18),logo)
    left=lines(d,title,font(29,True),420,2); y=585 if len(left)==1 else 560
    for s in left:d.text((250,y),s,font=font(29,True),fill="white",anchor="mm",stroke_width=2,stroke_fill=(20,10,30)); y+=38
    digits="".join(c for c in str(episode) if c.isdigit()) or str(episode)
    ep="EPISODE "+digits.zfill(2); season_text=str(season or "SEASON 1").upper()[:18]
    d.rounded_rectangle((42,654,458,704),8,fill=(15,10,24))
    d.text((250,679),f"{season_text}  •  {ep}",font=font(20,True),fill="white",anchor="mm")
    d.rectangle((LEFT,0,W,H),fill=(250,248,255)); d.rectangle((LEFT,0,W,9),fill=PURPLE)
    d.text((552,44),"H-ANIME",font=font(24,True),fill=(20,14,35)); d.text((674,44),"/ STREAM",font=font(21,True),fill=(218,57,144))
    d.text((1060,45),"HOME     LIBRARY",font=font(15,True),fill=(30,22,43))
    title_lines=lines(d,title,font(36,True),650,2); ty=112 if len(title_lines)>1 else 145
    for s in title_lines:d.text((552,ty),s,font=font(36,True),fill=(31,16,55)); ty+=42
    d.rounded_rectangle((552,190,1220,196),3,fill=PURPLE)
    d.rounded_rectangle((552,210,740,258),24,fill=PURPLE); d.text((646,234),season_text,font=font(17,True),fill="white",anchor="mm")
    d.rounded_rectangle((754,210,982,258),24,fill="white",outline=PURPLE,width=2); d.text((868,234),ep,font=font(17,True),fill=(34,17,61),anchor="mm")
    d.rounded_rectangle((1090,210,1220,258),24,fill="white",outline=PURPLE,width=2); d.text((1155,234),"HD",font=font(19,True),fill=PURPLE,anchor="mm")
    d.text((552,292),"Synopsis",font=font(20,True),fill=PURPLE)
    for i,s in enumerate(lines(d,synopsis or "Episode details unavailable.",font(18),650,3)):d.text((552,325+i*31),s,font=font(18),fill=(45,39,60))
    d.rounded_rectangle((552,420,812,468),24,fill=PURPLE); d.text((682,444),"▶  WATCH NOW",font=font(18,True),fill="white",anchor="mm")
    d.ellipse((850,420,904,474),fill="white",outline=PURPLE,width=2); d.text((877,447),"☆",font=font(28),fill=PURPLE,anchor="mm")
    d.rounded_rectangle((535,495,1225,574),14,fill=(239,232,250),outline=(220,207,238))
    cols=[("YEAR",str(year or "—")[:8]),("STUDIO",str(studio or "—")[:16]),("EPISODES",str(total_episodes or "—")[:8]),("STATUS",str(status or "—")[:16])]
    starts=[558,728,900,1080]
    for i,(label,value) in enumerate(cols):
        if i:d.line((starts[i]-14,507,starts[i]-14,562),fill=(202,185,222))
        d.text((starts[i],515),label,font=font(13,True),fill=(95,80,112))
        d.text((starts[i],544),value,font=font(16,True),fill=(28,22,40))
    if rating:d.text((552,598),f"RATING {rating}",font=font(15,True),fill=(90,62,125))
    d.text((552,622),"◆  Genres",font=font(17,True),fill=PURPLE); x=552
    for genre in (genres or [])[:4]:
        label=str(genre)[:18]; f=font(14,True); pw=min(190,max(92,d.textbbox((0,0),label,font=f)[2]+34))
        d.rounded_rectangle((x,660,x+pw,698),19,fill=PURPLE); d.text((x+pw/2,679),label,font=f,fill="white",anchor="mm"); x+=pw+12
        if x>1190:break
    output.parent.mkdir(parents=True,exist_ok=True); canvas.save(output,"JPEG",quality=95,optimize=True,progressive=True); return output
async def make_video_thumb(video,output,ffmpeg="ffmpeg"):
    """Telegram thumbnail intentionally reuses the info-card artwork, not a random frame."""
    card=video.parent/"episode-card.jpg"
    if not card.is_file():return None
    try:
        with Image.open(card) as source:thumb=ImageOps.fit(source.convert("RGB"),(320,180),method=Image.Resampling.LANCZOS)
        output.parent.mkdir(parents=True,exist_ok=True); thumb.save(output,"JPEG",quality=82,optimize=True)
        if output.stat().st_size>=200*1024:output.unlink(missing_ok=True); return None
        return output
    except Exception:output.unlink(missing_ok=True); return None
