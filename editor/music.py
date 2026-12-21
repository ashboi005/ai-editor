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


def moods() -> list[str]:
    return sorted({t.mood for t in load_manifest() if t.mood})


def _usage_path() -> Path:
    return music_dir() / "usage.json"


def recent(n: int = 5) -> list[str]:
    p = _usage_path()
    if not p.exists():
        return []
    try:
        return json.loads(p.read_text(encoding="utf-8"))[-n:]
    except ValueError:
        return []


def mark_used(track: str) -> None:
    hist = recent(50) + [track]
    _usage_path().write_text(json.dumps(hist[-50:]), encoding="utf-8")


def pick(mood: str, energy: str, length: float, exclude: str | None = None,
         seed: int | None = None) -> Music | None:
    """Choose a track: same mood (then same energy), not used recently, start on a bar line."""
    import random

    tracks = [t for t in load_manifest() if (music_dir() / t.file).exists()]
    if not tracks:
        return None
    rng = random.Random(seed)
    used = set(recent())
    pools = [
        [t for t in tracks if t.mood == mood and t.energy == energy],
        [t for t in tracks if t.mood == mood],
        [t for t in tracks if t.energy == energy],
        tracks,
    ]
    for pool in pools:
        pool = [t for t in pool if t.file != exclude]
        fresh = [t for t in pool if t.file not in used] or pool
        if fresh:
            t = rng.choice(fresh)
            break
    else:
        return None
    offset = 0.0
    if t.duration > length + 4:
        bar = 4 * 60 / t.bpm if t.bpm > 0 else 2.0
        bars = int((t.duration - length - 2) / bar)
        offset = round(rng.randint(0, max(0, min(bars, 16))) * bar, 3)
    return Music(enabled=True, mood=t.mood, energy=t.energy, track=t.file, offset=offset)


def resolve(music: Music | None) -> tuple[Path, float] | None:
    """(file path, measured loudness) for the plan's chosen track, if it exists."""
    if not music or not music.enabled or not music.track:
        return None
    path = music_dir() / music.track
    if not path.exists():
        return None
    track = next((t for t in load_manifest() if t.file == music.track), None)
    return path, (track.lufs if track else -14.0)
