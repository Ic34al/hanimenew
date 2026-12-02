from __future__ import annotations
from motor.motor_asyncio import AsyncIOMotorClient
from pymongo import ReturnDocument
from datetime import datetime, timezone
from typing import Any

class Database:
    def __init__(self, uri: str):
        self.client = AsyncIOMotorClient(uri, serverSelectionTimeoutMS=15000, connectTimeoutMS=10000, maxPoolSize=5)
        self.db = self.client.get_default_database() or self.client["hanimenew"]
        self.mappings = self.db["telegram_channel_mappings"]
        self.jobs = self.db["telegram_upload_jobs"]
        self.logs = self.db["telegram_upload_logs"]
        self.settings = self.db["telegram_bot_settings"]

    async def connect(self) -> None:
        await self.client.admin.command("ping")

    async def claim_job(self, key: str, requested_by: int, force: bool = False) -> dict[str, Any] | None:
        now = datetime.now(timezone.utc)
        query: dict[str, Any] = {"_id": key}
        if force:
            query["status"] = {"$ne": "processing"}
        else:
            query["status"] = {"$nin": ["completed", "processing"]}
        return await self.jobs.find_one_and_update(
            query,
            {"$set": {"status": "processing", "requestedBy": requested_by, "updatedAt": now},
             "$setOnInsert": {"createdAt": now, "attempts": 0},
             "$inc": {"attempts": 1}},
            upsert=not force,
            return_document=ReturnDocument.AFTER,
        )

    async def log(self, key: str, event: str, details: dict[str, Any] | None = None) -> None:
        await self.logs.insert_one({"slug": key, "event": event, "details": details or {},
                                    "at": datetime.now(timezone.utc)})

    async def close(self) -> None:
        self.client.close()
