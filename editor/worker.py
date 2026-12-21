"""Single background worker: processing and renders run one at a time (one GPU, no contention).

Preview renders are coalesced: if one is already waiting for a job, another request is a no-op,
so clicking through ten word edits produces one render, not ten.
"""

from __future__ import annotations

import logging
import queue
import threading
from typing import Callable

from editor.job import Job

log = logging.getLogger(__name__)


class Worker:
    def __init__(self, sync: bool = False):
        self.sync = sync  # run tasks inline (tests)
        self._q: queue.Queue = queue.Queue()
        self._pending: set[tuple[str, str]] = set()
        self._guard = threading.Lock()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self.sync or self._thread:
            return
        self._thread = threading.Thread(target=self._loop, name="editor-worker", daemon=True)
        self._thread.start()

    def submit(self, job: Job, kind: str, fn: Callable[[], object], *, coalesce: bool = False,
               queued_message: str = "Waiting in queue") -> bool:
        """Queue fn for job. Returns False if coalesced into an already-pending task."""
        key = (job.id, kind)
        with self._guard:
            if coalesce and key in self._pending:
                return False
            self._pending.add(key)
        if job.status().get("state") not in ("processing", "rendering"):
            job.set_status("queued", kind, queued_message)
        if self.sync:
            self._run(job, kind, fn)
        else:
            self._q.put((job, kind, fn))
        return True

    def _loop(self) -> None:
        while True:
            job, kind, fn = self._q.get()
            self._run(job, kind, fn)

    def _run(self, job: Job, kind: str, fn: Callable[[], object]) -> None:
        with self._guard:
            self._pending.discard((job.id, kind))
        try:
            fn()
        except Exception as e:  # noqa: BLE001 - surface every failure in the UI
            log.exception("Task %s failed for %s", kind, job.id)
            job.set_status("error", kind, str(e))
