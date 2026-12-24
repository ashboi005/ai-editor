"""Background music library: music/ folder + music/manifest.json (filled in by `editor music scan`)."""

from __future__ import annotations

import json
import threading
import time
from functools import lru_cache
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


_usage_lock = threading.Lock()


def mark_used(track: str) -> None:
    with _usage_lock:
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
    return Music(enabled=True, mood=t.mood, energy=t.energy, track=t.file, offset=start_for(t, length, rng))


def start_for(t: Track, length: float, rng=None) -> float:
    """Where to start a track under a video of `length` seconds: on a bar line, where the music
    stays strong the whole time (soundtracks often open with a long, nearly silent intro)."""
    import random

    import numpy as np
    if t.duration <= length + 4:
        return 0.0
    bar = 4 * 60 / t.bpm if t.bpm > 0 else 2.0
    try:
        usable = min(t.duration, max(LISTEN_S, length + 60))
        x, rate = _decode(music_dir() / t.file, seconds=usable + 1)
        n = len(x) // rate
        db = 20 * np.log10(np.sqrt((x[:n * rate].reshape(n, rate) ** 2).mean(axis=1)) + 1e-5)
    except Exception:  # noqa: BLE001 - unreadable file: rendering reports it, the start doesn't matter
        return 0.0
    scored = []
    for k in range(int((usable - length - 2) / bar) + 1):
        part = db[int(k * bar):int(k * bar + length)]
        if len(part):
            # The weak moments decide (that's where music "disappears"), then the overall level.
            scored.append((float(np.percentile(part, 15) + 0.5 * part.mean()), round(k * bar, 3)))
    if not scored:
        return 0.0
    top = max(s for s, _ in scored)
    return (rng or random.Random()).choice([o for s, o in scored if s >= top - 1.5])


@lru_cache(maxsize=64)
def _section(path: str, mtime: float, offset: float, length: float) -> float:
    return measure_lufs(Path(path), offset, length)


def section_lufs(path: Path, offset: float, length: float) -> float:
    """Loudness of the part that is actually used, not of the whole song."""
    return _section(str(path), path.stat().st_mtime, round(offset, 2), round(length, 1))


def resolve(music: Music | None) -> tuple[Path, float] | None:
    """(file path, measured loudness) for the plan's chosen track, if it exists."""
    if not music or not music.enabled or not music.track:
        return None
    path = music_dir() / music.track
    if not path.exists():
        return None
    track = next((t for t in load_manifest() if t.file == music.track), None)
    return path, (track.lufs if track else -14.0)


# ---- library scan --------------------------------------------------------------------------
MOODS = ["hype", "chill", "tech", "dramatic", "happy", "dark", "lofi", "epic"]


def _decode(path: Path, rate: int = 11025, seconds: float = 90.0):
    """Mono float32 samples of the first `seconds` of a track."""
    import subprocess

    import numpy as np
    out = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-t", str(seconds),
                          "-i", str(path), "-ac", "1", "-ar", str(rate), "-f", "f32le", "-"],
                         capture_output=True, check=True)
    return np.frombuffer(out.stdout, dtype=np.float32), rate


def estimate_bpm(samples, rate: int) -> float:
    """Tempo from the autocorrelation of a spectral-flux onset envelope (60-180 BPM)."""
    import numpy as np
    n, hop = 1024, 256
    if len(samples) < rate * 5:
        return 0.0
    frames = np.lib.stride_tricks.sliding_window_view(samples, n)[::hop] * np.hanning(n)
    mag = np.abs(np.fft.rfft(frames, axis=1))
    flux = np.maximum(0.0, np.diff(np.log1p(mag), axis=0)).sum(axis=1)
    flux = flux - flux.mean()
    if not flux.any():
        return 0.0
    ac = np.correlate(flux, flux, mode="full")[len(flux) - 1:]
    fps = rate / hop
    lo, hi = int(fps * 60 / 180), int(fps * 60 / 60)
    lags = np.arange(lo, hi)
    # Periodic music correlates at every multiple of the beat; a log-normal prior centred on
    # 120 BPM (one octave wide) picks the musically likely one.
    prior = np.exp(-0.5 * np.log2((60 * fps / lags) / 120.0) ** 2)
    lag = int(lags[np.argmax(ac[lo:hi] * prior)])
    bpm = 60 * fps / lag
    # Prefer the usual 80-160 range when a half/double tempo fits.
    while bpm < 80:
        bpm *= 2
    while bpm > 160:
        bpm /= 2
    return round(bpm, 1)


LISTEN_S = 600.0   # long mixes: only the first 10 minutes are measured and used


def measure_lufs(path: Path, start: float = 0.0, length: float | None = None) -> float:
    import re
    import subprocess
    r = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-ss", f"{start:.3f}",
                        "-t", f"{min(length or LISTEN_S, LISTEN_S):.3f}", "-i", str(path), "-map", "0:a:0",
                        "-af", "ebur128", "-f", "null", "-"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    found = re.findall(r"I:\s+(-?[\d.]+|-inf|nan) LUFS", r.stderr)
    level = float(found[-1]) if found else float("-inf")
    return level if level > -69 else -14.0


def guess_mood(rel: Path) -> str:
    """Mood from the sub-folder (music/hype/track.mp3) or a mood word in the file name."""
    if len(rel.parts) > 1:
        return rel.parts[0].lower()
    stem = rel.stem.lower()
    return next((m for m in MOODS if m in stem), "unsorted")


def scan(progress=print) -> list[Track]:
    """Add new files to the manifest (measured), drop entries whose file is gone.
    Moods/energy you edited are kept."""
    from editor import ff
    root = music_dir()
    old = {t.file: t for t in load_manifest()}
    files = sorted(p for p in root.rglob("*") if p.suffix.lower() in AUDIO_EXT and p.is_file())
    out: list[Track] = []
    for p in files:
        rel = p.relative_to(root)
        key = rel.as_posix()
        if key in old and old[key].duration > 0:
            out.append(old[key])
            continue
        progress(f"Measuring {key} ...")
        try:
            dur = float(ff.probe(p)["format"]["duration"])
            samples, rate = _decode(p)
            bpm = estimate_bpm(samples, rate)
            lufs = measure_lufs(p)
        except Exception as e:  # noqa: BLE001 - one bad file shouldn't stop the scan
            progress(f"  skipped: {e}")
            continue
        energy = "high" if bpm >= 125 else "low" if 0 < bpm < 90 else "medium"
        out.append(Track(file=key, title=rel.stem.replace("_", " "), mood=guess_mood(rel),
                         energy=energy, bpm=bpm, lufs=round(lufs, 1), duration=round(dur, 2)))
    save_manifest(out)
    return out


_refresh_lock = threading.Lock()
_unreadable: set[tuple[str, float]] = set()   # (file, mtime) that failed to measure: don't retry each time


def refresh() -> list[Track]:
    """The library, after picking up files dropped into (or deleted from) the music folder."""
    root = music_dir()
    with _refresh_lock:
        known = {t.file for t in load_manifest()}
        there, new = set(), []
        for p in root.rglob("*"):
            if p.suffix.lower() not in AUDIO_EXT or not p.is_file():
                continue
            key, mtime = p.relative_to(root).as_posix(), p.stat().st_mtime
            there.add(key)
            # A file touched just now may still be copying; the next look picks it up.
            if key not in known and (key, mtime) not in _unreadable and time.time() - mtime > 2:
                new.append((key, mtime))
        if not new and known <= there:
            return load_manifest()
        tracks = scan(progress=lambda m: None)
        have = {t.file for t in tracks}
        _unreadable.update(k for k in new if k[0] not in have)
        return tracks


def find(name: str) -> Track | None:
    """A track by file name or title, tolerating partial names ("desert chant")."""
    from rapidfuzz import fuzz
    want = name.strip().lower()
    tracks = [t for t in load_manifest() if (music_dir() / t.file).exists()]
    exact = next((t for t in tracks if want in (t.file.lower(), t.title.lower())), None)
    if exact or len(want) < 4:
        return exact

    def score(t: Track) -> float:
        return max(fuzz.partial_ratio(want, s.lower()) for s in (t.title, Path(t.file).stem))
    best = max(tracks, key=score, default=None)
    return best if best and score(best) >= 85 else None


def update_track(file: str, **fields) -> Track:
    tracks = load_manifest()
    t = next((t for t in tracks if t.file == file), None)
    if t is None:
        raise KeyError(file)
    for k, v in fields.items():
        if v is not None and k in ("title", "mood", "energy", "source", "license"):
            setattr(t, k, str(v).strip().lower() if k == "mood" else str(v).strip())
    save_manifest(tracks)
    return t
