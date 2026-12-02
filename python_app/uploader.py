from __future__ import annotations
import asyncio, os
from pathlib import Path
from pyrogram import Client
from pyrogram.types import InputMediaVideo
from .cards import make_video_thumb

class TelegramPublisher:
    def __init__(self,bot:Client,user:Client|None=None): self.bot=bot;self.user=user
    async def create_dedicated_channel(self,title:str,about:str,bot_username:str)->dict:
        if not self.user: raise RuntimeError("A separately authorized Pyrogram user session is required for channel creation")
        chat=await self.user.create_channel(title[:128],about[:255])
        await self.user.add_chat_members(chat.id,bot_username)
        member=await self.user.get_chat_member(chat.id,bot_username)
        if member.status not in ("administrator","owner"):
            await self.user.promote_chat_member(chat.id,bot_username,can_post_messages=True,can_edit_messages=True,can_delete_messages=True,can_invite_users=True)
        invite=await self.user.export_chat_invite_link(chat.id)
        return {"channel_id":str(chat.id),"invite_link":invite}
    async def send_card(self,chat_id:int|str,photo:Path,caption:str):
        return await self.bot.send_photo(chat_id,str(photo),caption=caption,parse_mode="html")
    async def send_video(self,chat_id:int|str,video:Path,caption:str,thumb:Path|None=None,as_document:bool=False):
        if video.stat().st_size>2_000_000_000: raise RuntimeError("Video exceeds Telegram upload safety ceiling")
        if as_document:return await self.bot.send_document(chat_id,str(video),caption=caption,thumb=str(thumb) if thumb else None,parse_mode="html")
        return await self.bot.send_video(chat_id,str(video),caption=caption,thumb=str(thumb) if thumb else None,supports_streaming=True,parse_mode="html")
    async def share_via_bot(self,share_bot_username:str,video:Path,caption:str):
        # A bot cannot initiate a private conversation with another bot. The storage
        # bot must first be started/authorized in the same account or replaced by a
        # configured storage channel where this worker has posting rights.
        if not share_bot_username: raise RuntimeError("No file-share bot configured")
        raise RuntimeError("Bot-to-bot private file sharing is not supported by Telegram. Configure a storage channel or a user-authorized sharing flow.")
