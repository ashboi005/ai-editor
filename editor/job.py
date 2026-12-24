"""A job is one Short being edited: a folder under jobs/ holding media and JSON state."""

from __future__ import annotations

import contextlib
import json
import os
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import TypeVar

from pydantic import BaseModel, TypeAdapter

from editor.config import path, settings

T = TypeVar("T")

_locks: dict[str, threading.RLock] = {}
_io_locks: dict[str, threading.RLock] = {}
_locks_guard = threading.Lock()


def jobs_root() -> Path:
    """Where jobs live. EDITOR_JOBS_DIR overrides settings (used by tests)."""
    override = os.environ.get("EDITOR_JOBS_DIR")
    root = Path(override) if override else path(settings().paths.jobs_dir)
    root.mkdir(parents=True, exist_ok=True)
    return root


class Job:
    def __init__(self, directory: Path):
        self.dir = directory
        with contextlib.suppress(FileNotFoundError):    # being deleted: must not come back as an empty folder
            self.media_dir.mkdir(exist_ok=True)

    @classmethod
    def create(cls, name: str | None = None) -> "Job":
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", name).strip("-")[:40] if name else ""
        base = f"{stamp}-{slug}" if slug else stamp
        root = jobs_root()
        jid, n = base, 2
        while True:
            try:
                (root / jid).mkdir()
                return cls(root / jid)
            except FileExistsError:
                jid, n = f"{base}-{n}", n + 1

    @classmethod
    def open(cls, ref: str) -> "Job":
        if not re.fullmatch(r"[A-Za-z0-9_-]+", ref):
            p = Path(ref)
        else:
            p = jobs_root() / ref
        if not p.is_dir():
            raise FileNotFoundError(f"No job folder: {ref}")
        return cls(p)

    @classmethod
    def all(cls) -> list["Job"]:
        return [cls(p) for p in sorted(jobs_root().iterdir(), reverse=True) if p.is_dir()]

    @property
    def id(self) -> str:
        return self.dir.name

    @property
    def media_dir(self) -> Path:
        return self.dir / "media"

    @property
    def lock(self) -> threading.RLock:
        """Serializes edits to one job's JSON state across web requests and the worker."""
        with _locks_guard:
            return _locks.setdefault(str(self.dir), threading.RLock())

    @property
    def _io(self) -> threading.RLock:
        """Held only while one of the job's JSON files is read or written. Windows refuses to
        replace a file that another thread has open."""
        with _locks_guard:
            return _io_locks.setdefault(str(self.dir), threading.RLock())

    def file(self, name: str) -> Path:
        return self.dir / name

    def save(self, name: str, data: BaseModel | list | dict) -> Path:
        p = self.file(name)
        if isinstance(data, BaseModel):
            text = data.model_dump_json(indent=2)
        else:
            text = json.dumps(_dump(data), indent=2, ensure_ascii=False)
        tmp = p.with_suffix(p.suffix + ".tmp")
        with self._io:
            tmp.write_text(text, encoding="utf-8")
            for wait in (.02, .05, .1, .3, .5, None):
                try:
                    os.replace(tmp, p)  # atomic, so a reader never sees a half-written file
                    return p
                except PermissionError:     # another program (virus scanner, backup) has it open
                    if wait is None:
                        raise
                    time.sleep(wait)

    def load(self, name: str, kind: type[T]) -> T:
        with self._io:
            raw = self.file(name).read_text(encoding="utf-8")
        return TypeAdapter(kind).validate_json(raw)

    def has(self, name: str) -> bool:
        return self.file(name).exists()

    # ---- status (what the UI polls) -------------------------------------------------
    def status(self) -> dict:
        if self.has("status.json"):
            try:
                with self._io:
                    return json.loads(self.file("status.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
        return {"state": "ready" if self.has("plan.json") else "new", "stage": "", "message": ""}

    def set_status(self, state: str, stage: str = "", message: str = "", **extra) -> None:
        with self._io:
            data = {**self.status(), "state": state, "stage": stage, "message": message,
                    "updated": datetime.now().isoformat(timespec="seconds"), **extra}
            self.save("status.json", data)


def _dump(obj):
    if isinstance(obj, BaseModel):
        return obj.model_dump(mode="json")
    if isinstance(obj, list):
        return [_dump(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _dump(v) for k, v in obj.items()}
    return obj
