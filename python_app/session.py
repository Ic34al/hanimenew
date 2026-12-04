from __future__ import annotations

import asyncio
import os
import sys

from pyrogram import Client


def _required_api_credentials() -> tuple[int, str]:
    raw_api_id = (
        os.getenv("TELEGRAM_USER_API_ID", "").strip()
        or os.getenv("API_ID", "").strip()
    )
    api_hash = (
        os.getenv("TELEGRAM_USER_API_HASH", "").strip()
        or os.getenv("API_HASH", "").strip()
    )
    if not raw_api_id or not api_hash:
        raise RuntimeError(
            "Set TELEGRAM_USER_API_ID and TELEGRAM_USER_API_HASH "
            "(or API_ID and API_HASH) before generating a session."
        )
    try:
        api_id = int(raw_api_id)
    except ValueError as exc:
        raise RuntimeError("TELEGRAM_USER_API_ID / API_ID must be an integer.") from exc
    if api_id <= 0:
        raise RuntimeError("Telegram API ID must be a positive integer.")
    return api_id, api_hash


async def main() -> None:
    api_id, api_hash = _required_api_credentials()
    client = Client(
        "hanimenew-user-session-generator",
        api_id=api_id,
        api_hash=api_hash,
        in_memory=True,
        no_updates=True,
    )
    started = False
    try:
        await client.start()
        started = True
        account = await client.get_me()
        if account.is_bot:
            raise RuntimeError(
                "This generator requires a personal Telegram user account, not a bot."
            )
        session_string = await client.export_session_string()
        print("\nPyrogram user session generated successfully.")
        print(f"Telegram account: {account.id} (@{account.username or 'no username'})")
        print("\nCopy this value into TELEGRAM_USER_SESSION in your hosting config:\n")
        print(session_string)
        print("\nKeep this value private. Anyone who has it can access the account.")
    finally:
        if started:
            await client.stop()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nSession generation cancelled.", file=sys.stderr)
        raise SystemExit(130)
