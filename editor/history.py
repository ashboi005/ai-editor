"""Undo history: a snapshot of the editable JSON state before every change.

Only small JSON files are copied (a few KB each), never media.
"""

from __future__ import annotations

import json
import shutil
import threading
from collections.abc import Callable
from contextlib import contextmanager
from datetime import datetime

from editor.job import Job
from editor.models import Clip, EditPlan

STATE_FILES = ["words.json", "plan.json", "clips.json", "people.json"]
MAX_SNAPSHOTS = 50


def _dir(job: Job):
    d = job.dir / "history"
    d.mkdir(exist_ok=True)
    return d


def _snapshots(job: Job):
    return sorted((p for p in _dir(job).iterdir() if p.is_dir()), key=lambda p: p.name)


_local = threading.local()


@contextmanager
def batch(job: Job, label: str):
    """Group several edits into ONE undo step: the first snapshot inside the block is taken
    (with this label), later ones are skipped. Nothing is recorded if no edit happens."""
    prev = getattr(_local, "batch", None)
    if prev is not None and prev["dir"] == job.dir:     # part of a bigger step already
        yield
        return
    _local.batch = {"dir": job.dir, "label": label, "taken": False}
    try:
        yield
    finally:
        _local.batch = prev


def snapshot(job: Job, label: str) -> None:
    """Save the current state so the next change can be undone."""
    b = getattr(_local, "batch", None)
    if b is not None and b["dir"] == job.dir:
        if b["taken"]:
            return
        b["taken"], label = True, b["label"]
    with job.lock:
        snaps = _snapshots(job)
        n = int(snaps[-1].name) + 1 if snaps else 1
        d = _dir(job) / f"{n:04d}"
        d.mkdir()
        for name in STATE_FILES:
            if job.has(name):
                shutil.copy2(job.file(name), d / name)
        (d / "meta.json").write_text(json.dumps(
            {"label": label, "at": datetime.now().isoformat(timespec="seconds")}), encoding="utf-8")
        for old in snaps[: max(0, len(snaps) + 1 - MAX_SNAPSHOTS)]:
            shutil.rmtree(old, ignore_errors=True)


def undo(job: Job) -> str | None:
    """Restore the most recent snapshot. Returns its label, or None if there is nothing to undo."""
    with job.lock:
        snaps = _snapshots(job)
        if not snaps:
            return None
        last = snaps[-1]
        box = [c for c in job.load("clips.json", list[Clip]) if c.pool] if job.has("clips.json") else []
        for name in STATE_FILES:
            if (last / name).exists():
                shutil.copy2(last / name, job.file(name))
            elif name == "people.json":      # nobody had been looked for yet
                job.file(name).unlink(missing_ok=True)
        if box:         # putting images into the box isn't an undo step: those added since stay
            clips, now = job.load("clips.json", list[Clip]), {c.id: c for c in box}
            for c in clips:
                if c.id in now:
                    c.about, c.key = now[c.id].about, now.pop(c.id).key
            job.save("clips.json", clips + list(now.values()))
        label = json.loads((last / "meta.json").read_text(encoding="utf-8")).get("label", "")
        shutil.rmtree(last, ignore_errors=True)
        return label


def marks(job: Job) -> set[tuple[str, int]]:
    """The undo steps there are now, to tell later ones apart (a number is used again after an undo)."""
    return {(d.name, (d / "meta.json").stat().st_mtime_ns) for d in _snapshots(job) if (d / "meta.json").exists()}


def change_plans(job: Job, before: set[tuple[str, int]], fn: Callable[[EditPlan], EditPlan]) -> None:
    """Rewrite the plan in every undo step that was made since `before` (see marks)."""
    with job.lock:
        new = {name for name, _ in marks(job) - before}
        for d in _snapshots(job):
            f = d / "plan.json"
            if d.name in new and f.exists():
                f.write_text(fn(EditPlan.model_validate_json(f.read_text(encoding="utf-8"))).model_dump_json(indent=2), encoding="utf-8")


def plan_of(job: Job, version: int | None) -> EditPlan | None:
    """The plan as it was at this version, if a snapshot still has it."""
    for d in reversed(_snapshots(job)):
        try:
            plan = EditPlan.model_validate_json((d / "plan.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if plan.version == version:
            return plan
    return None


def entries(job: Job) -> list[str]:
    out = []
    for d in _snapshots(job):
        try:
            out.append(json.loads((d / "meta.json").read_text(encoding="utf-8")).get("label", ""))
        except (OSError, ValueError):
            out.append("")
    return out
