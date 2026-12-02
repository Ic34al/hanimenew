from __future__ import annotations
import asyncio, logging, os, re, time
from pyrogram import Client, filters
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from .config import Settings
from .database import Database
from .providers import WatchHentaiProvider, HanimeProvider, MyAnimeListProvider, ProviderError

LOG=logging.getLogger("hanimenew")
class HanimeNewWorker:
    def __init__(self, settings: Settings):
        self.settings=settings
        self.bot=Client("hanimenew_bot",api_id=settings.api_id,api_hash=settings.api_hash,bot_token=settings.bot_token,workers=8)
        self.db=Database(settings.mongo_url)
        self.wh=WatchHentaiProvider(settings.watchhentai_api)
        self.hanime=HanimeProvider()
        self._register()

    def _admin(self, message) -> bool:
        return bool(message.from_user and message.from_user.id in self.settings.admins)

    def _register(self):
        @self.bot.on_message(filters.command("start"))
        async def start(_, message):
            await message.reply_text("HanimeNew Python worker is online. Existing TypeScript worker remains available until migration verification is complete.")

        @self.bot.on_message(filters.command("status"))
        async def status(_, message):
            await message.reply_text("Python migration worker: online\nDatabase: connected\nUpload pipeline: migration in progress.")

        @self.bot.on_message(filters.command("whsearch"))
        async def whsearch(_, message):
            if not self._admin(message): return await message.reply_text("Not authorized.")
            query=" ".join(message.command[1:]).strip()
            if not query:return await message.reply_text("Usage: /whsearch <series title or slug>")
            try:
                results=await self.wh.search(query)
                if not results:return await message.reply_text("No exact or relevant WatchHentai series match found. No unrelated catalogue results were substituted.")
                lines=[]
                for i,item in enumerate(results[:10],1):
                    count=item.get("episodeCount")
                    lines.append(f"{i}. {item['title']}\nSlug: {item['slug']}\nEpisodes: {count if count not in (None,'') else 'Unknown'}")
                await message.reply_text("\n\n".join(lines))
            except Exception as exc:
                LOG.exception("WatchHentai search failed")
                await message.reply_text("Search provider unavailable: "+str(exc)[:300])

        @self.bot.on_message(filters.command("whseries"))
        async def whseries(_, message):
            if not self._admin(message):return await message.reply_text("Not authorized.")
            slug=" ".join(message.command[1:]).strip()
            try:
                if not re.fullmatch(r"[A-Za-z0-9-]+",slug):raise ValueError("Usage: /whseries <slug>")
                series=await self.wh.series(slug)
                episodes=series["episodes"][:40]
                text=f"<b>{series['title']}</b>\nSlug: <code>{slug}</code>\nEpisodes: {len(series['episodes'])}\n\n"
                text+="\n".join(f"{ep['number']}. {ep['title']} — <code>{ep['slug']}</code>" for ep in episodes)
                await message.reply_text(text,parse_mode="html")
            except Exception as exc:
                await message.reply_text("Series lookup failed: "+str(exc)[:300])

        @self.bot.on_message(filters.command("whchannel"))
        async def whchannel(_, message):
            if not self._admin(message):return await message.reply_text("Not authorized.")
            slug=" ".join(message.command[1:]).strip()
            if not re.fullmatch(r"[A-Za-z0-9-]+",slug):return await message.reply_text("Usage: /whchannel <series-slug>")
            await message.reply_text("Dedicated-channel creation is intentionally disabled in this first migration stage until Pyrogram session, admin rights and mapping compatibility are validated. No channel or upload has been started.")

    async def run(self):
        await self.db.connect()
        await self.bot.start()
        LOG.info("HanimeNew Python bot started; current TypeScript worker has not been modified.")
        await asyncio.Event().wait()

    async def stop(self):
        try: await self.bot.stop()
        finally: await self.db.close()

async def main():
    logging.basicConfig(level=os.getenv("LOG_LEVEL","INFO"))
    settings=Settings();settings.validate_worker()
    worker=HanimeNewWorker(settings)
    try: await worker.run()
    finally: await worker.stop()

if __name__=="__main__":
    asyncio.run(main())
