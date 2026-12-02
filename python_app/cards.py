from __future__ import annotations
import asyncio, io, textwrap
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont, ImageOps
import aiohttp

async def _image(url:str|None):
    if not url:return None
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as s:
            async with s.get(url,headers={"User-Agent":"Mozilla/5.0"}) as r:
                r.raise_for_status(); data=await r.read()
        return Image.open(io.BytesIO(data)).convert("RGB")
    except Exception:return None

async def make_episode_card(title:str,episode:str,poster_url:str|None,output:Path,synopsis:str="",genres:list[str]|None=None,rating:str|None=None)->Path:
    poster=await _image(poster_url)
    canvas=Image.new("RGB",(1280,720),(16,18,32)); draw=ImageDraw.Draw(canvas)
    if poster:
        poster=ImageOps.fit(poster,(480,720)); canvas.paste(poster,(0,0))
        overlay=Image.new("RGBA",(800,720),(20,20,35,245)); canvas.paste(overlay,(480,0),overlay)
    else:
        draw.rectangle((0,0,480,720),fill=(35,25,65))
        draw.rectangle((480,0,1280,720),fill=(20,20,35))
    try:
        title_font=ImageFont.truetype("DejaVuSans-Bold.ttf",52)
        sub_font=ImageFont.truetype("DejaVuSans.ttf",32)
        body_font=ImageFont.truetype("DejaVuSans.ttf",24)
    except OSError:
        title_font=sub_font=body_font=ImageFont.load_default()
    x=530;y=95
    for line in textwrap.wrap(title,25)[:3]:
        draw.text((x,y),line,font=title_font,fill=(245,242,255));y+=65
    draw.text((x,y+20),f"EPISODE {episode}",font=sub_font,fill=(180,150,255));y+=95
    if rating: draw.text((x,y),f"Rating: {rating}",font=body_font,fill=(245,205,110));y+=45
    if genres: draw.text((x,y)," • ".join(genres[:5]),font=body_font,fill=(180,190,215));y+=48
    if synopsis:
        for line in textwrap.wrap(synopsis,48)[:7]:
            draw.text((x,y),line,font=body_font,fill=(215,218,230));y+=35
    output.parent.mkdir(parents=True,exist_ok=True)
    canvas.save(output,"JPEG",quality=88,optimize=True)
    return output

async def make_video_thumb(video:Path,output:Path,ffmpeg: str="ffmpeg")->Path|None:
    proc=await asyncio.create_subprocess_exec(ffmpeg,"-hide_banner","-loglevel","error","-y","-ss","1","-i",str(video),"-frames:v","1","-vf","scale=320:180:force_original_aspect_ratio=decrease,pad=320:180:(ow-iw)/2:(oh-ih)/2","-q:v","5",str(output),stdout=asyncio.subprocess.DEVNULL,stderr=asyncio.subprocess.PIPE)
    try:
        _,err=await proc.communicate()
    except FileNotFoundError:
        output.unlink(missing_ok=True)
        return None
    if proc.returncode or not output.exists() or output.stat().st_size>=200*1024:
        output.unlink(missing_ok=True);return None
    return output
