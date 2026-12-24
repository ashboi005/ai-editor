"""Free disk space: delete the media of jobs nobody has touched for a while.

Only media goes (proxies, renders, uploads, images, export zips); the small JSON files stay,
so old edits remain listed with their history. Runs at server start and every few hours.
"""

from __future__ import annotations

import logging
import shutil
import time

from editor.config import settings
from editor.job import Job

log = logging.getLogger(__name__)

MEDIA_DIRS = ("media", "live", "out", "uploads", "fonts", "assets", "cards", "review")
BUSY = ("queued", "processing", "rendering")


def folder_bytes(job: Job) -> int:
    return sum(f.stat().st_size for d in MEDIA_DIRS for f in (job.dir / d).rglob("*") if f.is_file())


def clear_media(job: Job, message: str) -> int:
    """Delete a job's media; returns bytes freed."""
    freed = folder_bytes(job)
    with job.lock:
        for d in MEDIA_DIRS:
            shutil.rmtree(job.dir / d, ignore_errors=True)
        for g in job.dir.glob("graph_*.txt"):
            g.unlink(missing_ok=True)
        job.set_status("archived", message=message)
    return freed


def last_touched(job: Job) -> float:
    files = [p for p in job.dir.glob("*.json")]
    return max((p.stat().st_mtime for p in files), default=job.dir.stat().st_mtime)


def purge_old(days: float | None = None, now: float | None = None) -> list[tuple[str, int]]:
    days = settings().web.get("purge_after_days", 7) if days is None else days
    if not days or days <= 0:
        return []
    now = now or time.time()
    out = []
    for job in Job.all():
        st = job.status().get("state")
        if st in BUSY or st == "archived":
            continue
        if now - last_touched(job) > days * 86400:
            freed = clear_media(job, f"Media auto-deleted after {days:g} days without changes")
            log.info("Purged %s (%.0f MB)", job.id, freed / 1e6)
            out.append((job.id, freed))
    return out
