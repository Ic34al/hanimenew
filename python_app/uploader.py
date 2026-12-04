from __future__ import annotations

from pathlib import Path
from pyrogram import Client
from pyrogram.enums import ParseMode
from pyrogram.types import ChatPrivileges


class TelegramPublisher:
    def __init__(self, bot: Client, user: Client | None = None):
        self.bot = bot
        self.user = user

    async def create_dedicated_channel(self, title: str, about: str, bot_username: str) -> dict:
        if not self.user:
            raise RuntimeError("A separately authorized Pyrogram user session is required for channel creation.")
        channel = await self.user.create_channel(title[:128], about[:255])
        try:
            if not bot_username:
                bot_info = await self.bot.get_me()
                bot_username = bot_info.username or ""
            if not bot_username:
                raise RuntimeError("Bot username could not be resolved.")
            # Telegram rejects inviting bots as ordinary channel members
            # (channels.InviteToChannel raises 400 USER_BOT). Promote the bot
            # directly; channels.EditAdmin adds it as an administrator in one step.
            # Pyrofork's promote_chat_member API accepts a ChatPrivileges
            # object; passing can_post_messages as a direct keyword raises
            # TypeError and leaves a newly-created channel unusable.
            privileges = ChatPrivileges(
                can_post_messages=True,
                can_edit_messages=True,
                can_delete_messages=True,
                can_invite_users=True,
            )
            promoted = await self.user.promote_chat_member(
                channel.id, bot_username, privileges=privileges
            )
            # Pyrofork returns True after Telegram accepts channels.EditAdmin.
            # Do not call get_chat_member() here: on freshly-created channels
            # Pyrogram may issue channels.GetParticipant from the user session,
            # which can return USER_NOT_PARTICIPANT even after promotion succeeds.
            # That read-back is unnecessary and can falsely abort a valid setup.
            if promoted is not True:
                raise RuntimeError("Telegram did not confirm bot administrator promotion.")
            invite = await self.user.export_chat_invite_link(channel.id)
            # create_channel() invokes Telegram and Pyrofork initially caches the
            # raw Channel access hash. Capture it before returning; session-string
            # MemoryStorage is otherwise empty again after a Heroku restart.
            peer = await self.user.storage.get_peer_by_id(channel.id)
            access_hash = int(peer.access_hash)
            return {
                "channel_id": str(channel.id),
                "invite_link": invite,
                "access_hash": access_hash,
            }
        except Exception as exc:
            raise RuntimeError(f"Channel {channel.id} was created but bot setup failed: {exc}") from exc

    async def send_card(self, chat_id: int | str, photo: Path, caption: str,
                        sender: Client | None = None):
        client = sender or self.bot
        return await client.send_photo(
            chat_id, str(photo), caption=caption, parse_mode=ParseMode.HTML,
        )

    async def send_video(self, chat_id: int | str, video: Path, caption: str,
                         thumb: Path | None = None, as_document: bool = False,
                         sender: Client | None = None):
        size = video.stat().st_size
        if size >= 2_000_000_000:
            raise RuntimeError("Video is at or above Telegram's 2 GB per-file limit.")
        sender = sender or self.bot
        # Telegram's hosted Bot API upload limit is much lower than MTProto.
        # Use the separately authorized Pyrogram user session for large media.
        cloud_limit = 48 * 1024 * 1024
        import os
        try:
            cloud_limit = int(os.getenv("TELEGRAM_CLOUD_UPLOAD_LIMIT_BYTES", str(cloud_limit)))
        except ValueError:
            pass
        if size > cloud_limit:
            if not self.user:
                raise RuntimeError(
                    f"File is {size // (1024*1024)} MB, above the configured Bot API limit. "
                    "Set TELEGRAM_USER_SESSION with an authorized user session to upload large files."
                )
            sender = self.user
        common = {
            "chat_id": chat_id, "video": str(video), "caption": caption,
            "parse_mode": ParseMode.HTML,
            "thumb": str(thumb) if thumb and thumb.exists() else None,
        }
        if as_document:
            common.pop("video")
            common["document"] = str(video)
            return await sender.send_document(**common)
        return await sender.send_video(**common, supports_streaming=True)
