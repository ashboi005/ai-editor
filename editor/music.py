"""Background music library: music/ folder + music/manifest.json (filled in by `editor music scan`)."""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel

from editor import ROOT
from editor.models import Music

AUDIO_EXT = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".opus"}


class Track(BaseModel):
    file: str
    title: str = ""
    mood: str = "unsorted"
    energy: str = "medium"     # low | medium | high
    bpm: float = 0.0
    lufs: float = -14.0
    duration: float = 0.0
    source: str = ""
    license: str = ""


def music_dir() -> Path:
    import os
    d = Path(os.environ.get("EDITOR_MUSIC_DIR") or (ROOT / "music"))
    d.mkdir(parents=True, exist_ok=True)
    return d


def manifest_path() -> Path:
    return music_dir() / "manifest.json"


def load_manifest() -> list[Track]:
    p = manifest_path()
    if not p.exists():
        return []
    return [Track(**t) for t in json.loads(p.read_text(encoding="utf-8"))]


def save_manifest(tracks: list[Track]) -> None:
    manifest_path().write_text(json.dumps([t.model_dump() for t in tracks], indent=2,
                                          ensure_ascii=False), encoding="utf-8")


def resolve(music: Music | None) -> tuple[Path, float] | None:
    """(file path, measured loudness) for the plan's chosen track, if it exists."""
    if not music or not music.enabled or not music.track:
        return None
    path = music_dir() / music.track
    if not path.exists():
        return None
    track = next((t for t in load_manifest() if t.file == music.track), None)
    return path, (track.lufs if track else -14.0)
