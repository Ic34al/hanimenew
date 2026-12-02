from __future__ import annotations
import asyncio, os, re, shutil, tempfile
from pathlib import Path
from urllib.parse import urlparse
import aiohttp

VIDEO_EXTS={".mp4",".mkv",".avi",".webm",".mov",".ts"}
class MediaError(RuntimeError): pass

async def download_video(url: str, folder: str, headers: dict|None=None, referer: str|None=None) -> Path:
    parsed=urlparse(url)
    if parsed.scheme!="https" or not parsed.hostname or parsed.username or parsed.password:
        raise MediaError("Only public HTTPS media URLs are accepted")
    os.makedirs(folder,exist_ok=True)
    suffix=Path(parsed.path).suffix.lower()
    if suffix not in VIDEO_EXTS: suffix=".mp4"
    target=Path(folder)/("source"+suffix)
    request_headers={"User-Agent":"Mozilla/5.0","Accept":"*/*",**(headers or {})}
    if referer: request_headers["Referer"]=referer
    timeout=aiohttp.ClientTimeout(total=1800,connect=25,sock_read=90)
    async with aiohttp.ClientSession(timeout=timeout,headers=request_headers) as session:
        async with session.get(url,allow_redirects=True) as response:
            response.raise_for_status()
            if response.content_length and response.content_length>2_000_000_000: raise MediaError("Source exceeds configured Telegram file ceiling")
            written=0
            with target.open("wb") as out:
                async for chunk in response.content.iter_chunked(1024*1024):
                    written+=len(chunk)
                    if written>2_000_000_000: raise MediaError("Downloaded source exceeds 2GB safety ceiling")
                    out.write(chunk)
    if not target.exists() or target.stat().st_size<1024: raise MediaError("Downloaded file is empty or invalid")
    return target

class FFmpeg:
    def __init__(self, binary: str|None=None, threads: int=2):
        self.binary=binary or shutil.which("ffmpeg") or ""
        self.threads=max(1,min(4,int(threads)))
    async def run(self,args:list[str],timeout:int=7200):
        if not self.binary: raise MediaError("FFmpeg is not installed")
        proc=await asyncio.create_subprocess_exec(self.binary,"-hide_banner","-nostdin","-y","-loglevel","error",*args,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE)
        try: stdout,stderr=await asyncio.wait_for(proc.communicate(),timeout)
        except asyncio.TimeoutError:
            proc.kill(); await proc.wait(); raise MediaError("FFmpeg timed out")
        if proc.returncode: raise MediaError("FFmpeg failed: "+stderr.decode("utf-8","replace")[-1600:])
    async def probe(self,path:Path)->dict:
        binary=shutil.which("ffprobe")
        if not binary: return {}
        p=await asyncio.create_subprocess_exec(binary,"-v","quiet","-print_format","json","-show_format","-show_streams",str(path),stdout=asyncio.subprocess.PIPE)
        out,_=await p.communicate()
        import json
        try:return json.loads(out)
        except Exception:return {}
    async def remux_or_encode(self,source:Path,folder:Path,quality:str="720",force_encode:bool=False)->Path:
        quality=str(quality)
        sizes={"1080":"1920:-2","720":"1280:-2","480":"854:-2","360":"640:-2","240":"426:-2","144":"256:-2"}
        if quality not in sizes: raise MediaError("Unsupported quality")
        output=folder/("episode_"+quality+"p.mkv")
        if not force_encode and source.suffix.lower()==".mkv":
            await self.run(["-i",str(source),"-map","0","-c","copy",str(output)])
        else:
            crf={"1080":"23","720":"25","480":"27","360":"29","240":"31","144":"33"}[quality]
            audio={"1080":"128k","720":"96k","480":"72k","360":"56k","240":"40k","144":"32k"}[quality]
            await self.run(["-i",str(source),"-map","0:v:0","-map","0:a?","-map","0:s?","-vf",f"scale={sizes[quality]}","-c:v","libx264","-preset","veryfast","-threads",str(self.threads),"-crf",crf,"-pix_fmt","yuv420p","-c:a","aac","-b:a",audio,"-c:s","copy","-max_muxing_queue_size","1024",str(output)])
        if not output.exists() or output.stat().st_size<1024: raise MediaError("FFmpeg produced no valid output")
        return output
