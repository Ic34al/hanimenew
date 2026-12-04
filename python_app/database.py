from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from motor.motor_asyncio import AsyncIOMotorClient
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError


def _utc_datetime(value: datetime) -> datetime:
    """Normalize Mongo/Python datetimes to aware UTC before comparisons.

    PyMongo may decode legacy BSON dates as naive UTC depending on client
    timezone settings. Treat naive values as UTC; convert aware values to UTC.
    """
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


class Database:
    """Uses HanimeNew's existing Mongo collections and document keys."""

    def __init__(self, uri: str):
        self.client = AsyncIOMotorClient(
            uri, serverSelectionTimeoutMS=15000, connectTimeoutMS=10000, maxPoolSize=5
        )
        # PyMongo raises when the URI has no database path; the TypeScript
        # worker's client.db() defaults to MongoDB's "test" database. Match
        # that behavior instead of crashing during worker construction.
        self.db = self.client.get_default_database("test")
        # These names intentionally match the current TypeScript HanimeNew worker.
        self.mappings = self.db["telegram_channel_mappings"]
        self.jobs = self.db["telegram_upload_jobs"]
        self.logs = self.db["telegram_upload_logs"]
        self.settings = self.db["telegram_bot_settings"]

    async def connect(self) -> None:
        await self.client.admin.command("ping")
        await self.mappings.create_index("slug", unique=True)
        await self.jobs.create_index("slug", unique=True)
        await self.logs.create_index([("slug", 1), ("at", -1)])

    async def get_mapping(self, slug: str) -> dict[str, Any] | None:
        return await self.mappings.find_one({"slug": slug})

    async def save_mapping(
        self,
        slug: str,
        channel_id: str,
        invite_link: str | None = None,
        access_hash: int | str | None = None,
    ) -> None:
        now = datetime.now(timezone.utc)
        fields = {"slug": slug, "channelId": str(channel_id), "updatedAt": now}
        if invite_link:
            fields["inviteLink"] = str(invite_link)
        if access_hash is not None:
            fields["accessHash"] = int(access_hash)
        await self.mappings.update_one(
            {"slug": slug},
            {"$set": fields},
            upsert=True,
        )

    async def claim_job(self, key: str, requested_by: int, force: bool = False) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        # A dyno restart/kill can leave a Mongo job marked "processing"
        # forever. Reclaim only after a long lease; never steal a live job.
        stale_before = now - timedelta(minutes=10)
        prior = await self.jobs.find_one({"slug": key})
        if prior is None:
            try:
                await self.jobs.insert_one({
                    "slug": key, "status": "processing", "requestedBy": requested_by,
                    "createdAt": now, "updatedAt": now, "attempts": 1,
                })
                return await self.jobs.find_one({"slug": key}) or {"slug": key, "status": "processing"}
            except DuplicateKeyError:
                prior = await self.jobs.find_one({"slug": key})
        if prior is None:
            raise RuntimeError("Could not claim the episode job.")

        status = prior.get("status")
        query = {"_id": prior["_id"], "status": status}
        if status == "processing":
            last_update = prior.get("updatedAt") or prior.get("createdAt")
            if not isinstance(last_update, datetime) or _utc_datetime(last_update) > stale_before:
                raise RuntimeError("This episode is already being processed.")
            # Atomic stale-lease recovery: another worker may have refreshed
            # the job after our read, so the timestamp is checked again.
            query["updatedAt"] = {"$lte": stale_before}
        elif status == "completed" and not force:
            raise RuntimeError("Already uploaded; duplicate prevented. Use /resend to intentionally post again.")
        elif status not in {"failed", "completed"}:
            raise RuntimeError("This episode job cannot be claimed from its current state.")

        result = await self.jobs.find_one_and_update(
            query,
            {"$set": {"status": "processing", "requestedBy": requested_by,
                      "updatedAt": now, "startedAt": now},
             "$inc": {"attempts": 1}},
            return_document=ReturnDocument.AFTER,
        )
        if result is None:
            raise RuntimeError("This episode is already being processed.")
        return result

    async def touch_job(self, key: str) -> None:
        """Refresh the processing lease while a live download/upload is running."""
        await self.jobs.update_one(
            {"slug": key, "status": "processing"},
            {"$set": {"updatedAt": datetime.now(timezone.utc)}},
        )

    async def finish_job(self, key: str, status: str, **fields: Any) -> None:
        if status not in {"completed", "failed"}:
            raise ValueError("Invalid terminal job status")
        await self.jobs.update_one(
            {"slug": key, "status": "processing"},
            {"$set": {"status": status, "updatedAt": datetime.now(timezone.utc), **fields}},
        )

    async def log(self, key: str, event: str, details: dict[str, Any] | None = None) -> None:
        await self.logs.insert_one({
            "slug": key, "event": event, "details": details or {},
            "at": datetime.now(timezone.utc),
        })

    async def close(self) -> None:
        self.client.close()
