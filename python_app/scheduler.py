from __future__ import annotations

import logging
import os

from apscheduler.schedulers.asyncio import AsyncIOScheduler

LOG = logging.getLogger("hanimenew.scheduler")


class UploadScheduler:
    """Optional RSS timer; it stays idle until the worker supplies a poll_rss handler."""

    def __init__(self, worker):
        self.worker = worker
        self.scheduler = AsyncIOScheduler(timezone="UTC")

    def start(self):
        raw = os.getenv("RSS_FEED_URLS", "").strip()
        poller = getattr(self.worker, "poll_rss", None)
        if raw and callable(poller):
            self.scheduler.add_job(
                poller,
                "interval",
                minutes=5,
                id="rss-poll",
                max_instances=1,
                coalesce=True,
                replace_existing=True,
            )
        elif raw:
            LOG.warning(
                "RSS_FEED_URLS is configured, but this worker has no poll_rss handler; "
                "RSS auto-upload is not enabled by this provider-only change."
            )
        self.scheduler.start()

    def stop(self):
        if self.scheduler.running:
            self.scheduler.shutdown(wait=False)
