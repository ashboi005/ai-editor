"""Free disk space: delete the media of jobs nobody has touched for a while.

Only media goes (proxies, renders, uploads, images, export zips); the small JSON files stay,
so old edits remain listed with their history. Runs at server start and every few hours.
"""

from __future__ import annotations

import logging
import shutil
import time
from pathlib import Path

from editor.config import settings
from editor.job import Job
from editor.worker import Worker

log = logging.getLogger(__name__)

MEDIA_DIRS = ("media", "box", "live", "out", "uploads", "fonts", "assets", "cards", "review")
BUSY = ("queued", "processing", "rendering")


class InUse(Exception):
    pass


def folder_bytes(job: Job) -> int:
    return sum(f.stat().st_size for d in MEDIA_DIRS for f in (job.dir / d).rglob("*") if f.is_file())


def remove(folders: list[Path], wait: float = 3.0) -> bool:
    """Delete folders. Windows refuses while a file is open (a page still playing the video), so
    try for a moment; False if something is still there."""
    end = time.monotonic() + wait
    while True:
        for f in folders:
            shutil.rmtree(f, ignore_errors=True)
        if not any(f.exists() for f in folders):
            return True
        if time.monotonic() > end:
            return False
        time.sleep(0.2)


def delete(job: Job, worker: Worker) -> int:
    """Delete a video completely: media, renders, edit history. Returns bytes freed."""
    if not worker.drop(job):
        raise InUse("It's being worked on right now. Delete it when that's done.")
    try:
        with job.lock:
            size = sum(f.stat().st_size for f in job.dir.rglob("*") if f.is_file())
            # The big files first, so a video that can't go completely is still listed and can be deleted again.
            if not remove([job.dir / d for d in MEDIA_DIRS]):
                job.set_status("archived", message="Partly deleted: a file was still open")
                raise InUse("One of its files is still open. Close the video in other tabs or players, then delete it again.")
            if not remove([job.dir]):
                raise InUse("One of its files is still open. Try again in a moment.")
        return size
    finally:
        worker.allow(job)


def clear_media(job: Job, message: str) -> int:
    """Delete a job's media; returns bytes freed."""
    before = folder_bytes(job)
    with job.lock:
        remove([job.dir / d for d in MEDIA_DIRS])
        for g in job.dir.glob("graph_*.txt"):
            g.unlink(missing_ok=True)
        job.set_status("archived", message=message)
    return before - folder_bytes(job)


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
