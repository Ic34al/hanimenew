from __future__ import annotations
import logging
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from .providers import WatchHentaiProvider
LOG=logging.getLogger("hanimenew.scheduler")
class UploadScheduler:
    def __init__(self,worker):
        self.worker=worker
        self.scheduler=AsyncIOScheduler(timezone="UTC")
    def start(self):
        # Polls only explicitly configured RSS feed URLs. No auto-posting until
        # provider-to-episode mapping and duplicate rules have been confirmed.
        from .config import Settings
        import os
        raw=os.getenv("RSS_FEED_URLS","").strip()
        if raw:
            self.scheduler.add_job(self.worker.poll_rss,"interval",minutes=5,id="rss-poll",max_instances=1,coalesce=True,replace_existing=True)
        self.scheduler.start()
    def stop(self):
        if self.scheduler.running:self.scheduler.shutdown(wait=False)
