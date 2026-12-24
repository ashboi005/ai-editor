"""Background work: several videos are edited at once, each one's own tasks strictly in order.

Most of an edit is waiting for an AI, so other videos can move on meanwhile. What is heavy for the
machine (renders, conversions) takes turns through ff.heavy(). Quick tasks (a render after an
edit, cutting out a clip) go first and have a thread of their own, so they never wait behind a
row of full edits.

Preview renders are coalesced: if one is already waiting for a job, another request is a no-op,
so clicking through ten word edits produces one render, not ten.
"""

from __future__ import annotations

import logging
import threading
from typing import Callable, NamedTuple

from editor.job import Job

log = logging.getLogger(__name__)


class Task(NamedTuple):
    job: Job
    kind: str
    fn: Callable[[], object]
    quick: bool


class Worker:
    def __init__(self, sync: bool = False, parallel: int = 1):
        self.sync = sync  # run tasks inline (tests)
        self.parallel = max(1, parallel)
        self._tasks: list[Task] = []
        self._pending: set[tuple[str, str]] = set()
        self._running: set[str] = set()      # jobs being worked on
        self._dropped: set[str] = set()      # jobs being deleted
        self._cv = threading.Condition()
        self._threads: list[threading.Thread] = []

    def start(self) -> None:
        if self.sync or self._threads:
            return
        for i in range(self.parallel + 1):
            quick = i == self.parallel
            t = threading.Thread(target=self._loop, args=(quick,), daemon=True,
                                 name="editor-quick" if quick else f"editor-worker-{i + 1}")
            self._threads.append(t)
            t.start()

    def submit(self, job: Job, kind: str, fn: Callable[[], object], *, coalesce: bool = False,
               quick: bool = False, queued_message: str = "Waiting in queue") -> bool:
        """Queue fn for job. Returns False if coalesced into an already-pending task."""
        key = (job.id, kind)
        with self._cv:
            if coalesce and key in self._pending:
                return False
            self._pending.add(key)
        if job.status().get("state") not in ("processing", "rendering"):
            job.set_status("queued", kind, queued_message)
        task = Task(job, kind, fn, quick)
        if self.sync:
            self._run(task)
        else:
            with self._cv:
                self._tasks.append(task)
                self._cv.notify_all()
        return True

    def drop(self, job: Job) -> bool:
        """Before a job is deleted: its waiting tasks won't start. False if one is running now."""
        with self._cv:
            if job.id in self._running:
                return False
            self._dropped.add(job.id)
            return True

    def allow(self, job: Job) -> None:
        with self._cv:
            self._dropped.discard(job.id)

    def _next(self, quick_only: bool) -> Task | None:
        """The oldest task that may start, quick ones first. A job's own tasks keep their order."""
        best, blocked = None, set(self._running)
        for t in self._tasks:
            if t.job.id not in blocked and (t.quick or not quick_only):
                if t.quick:
                    return t
                best = best or t
            blocked.add(t.job.id)
        return best

    def _loop(self, quick_only: bool) -> None:
        while True:
            with self._cv:
                while (task := self._next(quick_only)) is None:
                    self._cv.wait()
                self._tasks.remove(task)
                self._running.add(task.job.id)
            try:
                self._run(task)
            except Exception:  # noqa: BLE001 - one broken job must never stop the queue
                log.exception("Task %s of %s broke", task.kind, task.job.id)
            finally:
                with self._cv:
                    self._running.discard(task.job.id)
                    self._cv.notify_all()

    def _run(self, task: Task) -> None:
        job, kind, fn, _ = task
        with self._cv:
            self._pending.discard((job.id, kind))
            if job.id in self._dropped or not job.dir.is_dir():     # deleted while it was waiting
                return
            mine = job.id not in self._running
            self._running.add(job.id)
        try:
            fn()
        except Exception as e:  # noqa: BLE001 - surface every failure in the UI
            log.exception("Task %s failed for %s", kind, job.id)
            job.set_status("error", kind, str(e))
        finally:
            if mine:
                with self._cv:
                    self._running.discard(job.id)
