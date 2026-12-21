"""A job is one Short being edited: a folder under jobs/ holding media and JSON state."""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import TypeVar

from pydantic import BaseModel, TypeAdapter

from editor.config import path, settings

T = TypeVar("T")


class Job:
    def __init__(self, directory: Path):
        self.dir = directory
        self.media_dir.mkdir(parents=True, exist_ok=True)

    @classmethod
    def create(cls, name: str | None = None) -> "Job":
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", name).strip("-") if name else ""
        jid = f"{stamp}-{slug}" if slug else stamp
        return cls(path(settings().paths.jobs_dir) / jid)

    @classmethod
    def open(cls, ref: str) -> "Job":
        p = Path(ref)
        if not p.is_dir():
            p = path(settings().paths.jobs_dir) / ref
        if not p.is_dir():
            raise FileNotFoundError(f"No job folder: {ref}")
        return cls(p)

    @property
    def id(self) -> str:
        return self.dir.name

    @property
    def media_dir(self) -> Path:
        return self.dir / "media"

    def file(self, name: str) -> Path:
        return self.dir / name

    def save(self, name: str, data: BaseModel | list | dict) -> Path:
        p = self.file(name)
        if isinstance(data, BaseModel):
            text = data.model_dump_json(indent=2)
        else:
            text = json.dumps(_dump(data), indent=2, ensure_ascii=False)
        p.write_text(text, encoding="utf-8")
        return p

    def load(self, name: str, kind: type[T]) -> T:
        raw = self.file(name).read_text(encoding="utf-8")
        return TypeAdapter(kind).validate_json(raw)

    def has(self, name: str) -> bool:
        return self.file(name).exists()


def _dump(obj):
    if isinstance(obj, BaseModel):
        return obj.model_dump(mode="json")
    if isinstance(obj, list):
        return [_dump(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _dump(v) for k, v in obj.items()}
    return obj
