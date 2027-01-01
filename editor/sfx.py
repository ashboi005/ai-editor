"""Sound effects library: sounds/ folder + sounds/manifest.json, and where the ones in a video play.

A sound belongs to a moment of a clip, not of the finished video, so it stays on that moment when
something before it is cut. What lands there is the sound's loudest point (the click of a snap, the
end of a riser), not the start of the file.
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel

from editor import ROOT
from editor.models import EditPlan, Range, Sound
from editor.music import AUDIO_EXT, _decode
from editor.timeline import offsets, total

MAX_S = 20.0          # longer files are songs: they belong in the music library
RATE = 11025
NEAR_CUT = 0.35       # a moment this close to a cut still counts as the edge of what stayed
UNDER_VOICE = -3.0    # dB: how loud an effect is next to the voice if nothing else is set


class Effect(BaseModel):
    file: str
    title: str = ""
    about: str = ""           # when to use it, for the AI ("when I snap my fingers")
    duration: float = 0.0
    hit: float = 0.0          # second of its loudest point
    level: float = -14.0      # dB of its loudest moment


@dataclass
class Placed:
    sound: Sound
    effect: Effect
    path: Path
    at: float           # second of the video its loudest point falls on
    start: float        # second of the video it starts at
    skip: float         # seconds left out of its beginning, when the video starts later than it would
    length: float       # how long it is heard


def folder() -> Path:
    import os
    d = Path(os.environ.get("EDITOR_SOUNDS_DIR") or (ROOT / "sounds"))
    d.mkdir(parents=True, exist_ok=True)
    return d


def _manifest() -> Path:
    return folder() / "manifest.json"


def load() -> list[Effect]:
    try:
        return [Effect(**e) for e in json.loads(_manifest().read_text(encoding="utf-8"))]
    except (OSError, ValueError):
        return []


_lock = threading.Lock()


def _save(items: list[Effect]) -> None:
    tmp = _manifest().with_suffix(".tmp")
    tmp.write_text(json.dumps([e.model_dump() for e in items], indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(_manifest())


def measure(path: Path) -> tuple[float, float, float]:
    """(seconds, second of the loudest point, its level in dB). Raises ValueError if it's no short sound."""
    import numpy as np
    x, rate = _decode(path, RATE, MAX_S + 1)
    if len(x) < rate * 0.01 or not np.abs(x).max() > 1e-4:
        raise ValueError("there is nothing to hear in it")
    if len(x) > rate * (MAX_S + 0.5):
        raise ValueError(f"it's longer than {MAX_S:.0f} seconds. Songs go on the Music page")
    hop = rate // 100
    x = np.pad(x, (0, -len(x) % hop))
    power = (x.reshape(-1, hop) ** 2).mean(axis=1)
    loud = np.convolve(power, np.ones(5) / 5, "same")      # 50 ms, about what an ear adds up
    peak = power >= power.max() * 0.5
    return len(x) / rate, float(np.argmax(peak)) / 100, round(float(10 * np.log10(loud.max() + 1e-10)), 1)


def refresh() -> tuple[list[Effect], list[str]]:
    """The library after picking up files put into (or deleted from) the folder, and what couldn't be used."""
    with _lock:
        root, old, out, bad = folder(), {e.file: e for e in load()}, [], []
        for p in sorted((p for p in root.iterdir() if p.is_file() and p.suffix.lower() in AUDIO_EXT), key=lambda p: p.name.lower()):
            if p.name in old:
                out.append(old[p.name])
                continue
            try:
                length, hit, level = measure(p)
            except ValueError as e:
                bad.append(f"{p.name}: {e}.")
                continue
            except Exception:  # noqa: BLE001 - one broken file shouldn't stop the rest
                bad.append(f"{p.name}: this file can't be read as sound.")
                continue
            title = p.stem.replace("_", " ").replace("-", " ").strip()
            out.append(Effect(file=p.name, title=title, duration=round(length, 2), hit=hit, level=level))
        if [e.model_dump() for e in out] != [e.model_dump() for e in old.values()]:
            _save(out)
        return out, bad


def replaced(file: str) -> None:
    """Another file was put in its place: measure it again, its name and note stay."""
    with _lock:
        items = load()
        if e := next((e for e in items if e.file == file), None):
            e.duration, e.hit, e.level = measure(folder() / file)
            _save(items)


def update(file: str, title: str | None = None, about: str | None = None) -> Effect:
    with _lock:
        items = load()
        e = next((e for e in items if e.file == file), None)
        if e is None:
            raise KeyError(file)
        if title is not None:
            e.title = title.strip()[:80] or Path(file).stem
        if about is not None:
            e.about = about.strip()[:200]
        _save(items)
        return e


def find(name: str) -> Effect | None:
    """By file name, file name without ending, or title."""
    t = name.strip().lower()
    return next((e for e in load() if t and t in (e.file.lower(), Path(e.file).stem.lower(), e.title.lower())), None)


def listing() -> str:
    """The library for an AI to choose from."""
    return "\n".join(f"- {e.file}: {e.title}" + (f" ({e.about})" if e.about else "") + f", {e.duration:.1f}s" for e in load())


# ---- a few to start with ------------------------------------------------------------------
STARTER = {"whoosh": "a picture or screenshot comes in", "pop": "a small logo or photo pops up", "click": "a word or number appears, a list goes on",
           "ding": "an idea, a good point, something correct", "boom": "a shocking fact or a punchline", "riser": "builds up to a reveal"}


def add_starter() -> None:
    """Simple sounds made here, so nobody else holds rights to them. Ones already there stay."""
    import wave

    import numpy as np
    rate, rng = 44100, np.random.default_rng(7)

    def t(s: float):
        return np.arange(int(s * rate)) / rate

    def noise(s: float, lo, hi):
        """Noise between two frequencies, which may change while it plays."""
        n, size = int(s * rate), 2048
        out, win = np.zeros(n + size), np.hanning(size)
        f = np.fft.rfftfreq(size, 1 / rate)
        for i in range(0, n, size // 4):
            k = i / n
            a, b = (v(k) if callable(v) else v for v in (lo, hi))
            out[i:i + size] += np.fft.irfft(np.fft.rfft(rng.standard_normal(size) * win) * np.exp(-((np.log2((f + 1) / np.sqrt(a * b))) / (np.log2(b / a) / 2)) ** 2)) * win
        return out[:n]

    def tone(s: float, freq):
        return np.sin(2 * np.pi * np.cumsum(np.broadcast_to(freq, t(s).shape)) / rate)
    w, r, b, d = t(0.55), t(1.6), t(1.3), t(1.1)
    made = {
        "whoosh": noise(0.55, lambda k: 250 + 1400 * np.sin(np.pi * k), lambda k: 900 + 5200 * np.sin(np.pi * k)) * np.sin(np.pi * w / 0.55) ** 2,
        "pop": tone(0.12, 320 + 900 * np.exp(-t(0.12) * 45)) * np.exp(-t(0.12) * 42) * np.minimum(1, t(0.12) * 900),
        "click": noise(0.05, 1800, 7000) * np.exp(-t(0.05) * 190) + 0.5 * tone(0.05, 2100) * np.exp(-t(0.05) * 260),
        "ding": sum(a * tone(1.1, f) * np.exp(-d * q) for f, a, q in ((1318.5, 1, 4.5), (2637, 0.45, 7), (3955, 0.2, 11))) * np.minimum(1, d * 400),
        "boom": tone(1.3, 42 + 75 * np.exp(-b * 16)) * np.exp(-b * 3.6) * np.minimum(1, b * 500) + 0.05 * noise(1.3, 60, 900) * np.exp(-b * 14),
        "riser": noise(1.6, lambda k: 200 + 2200 * k ** 2, lambda k: 700 + 8000 * k ** 2) * (r / 1.6) ** 2.5 * np.minimum(1, (1.6 - r) * 60),
    }
    for name, x in made.items():
        path = folder() / f"{name}.wav"
        if path.exists():
            continue
        x = (x / np.abs(x).max() * 0.7 * 32767).astype(np.int16)
        with wave.open(str(path), "wb") as f:
            f.setnchannels(1)
            f.setsampwidth(2)
            f.setframerate(rate)
            f.writeframes(x.tobytes())
    new = {e.file for e in load()}
    for e in refresh()[0]:
        if e.file not in new and (about := STARTER.get(Path(e.file).stem)):
            update(e.file, title=Path(e.file).stem.capitalize(), about=about)


# ---- in a video ---------------------------------------------------------------------------
def out_time(ranges: list[Range], clip: str, t: float) -> float | None:
    """Where a moment of a clip is in the video, None if it was cut out."""
    best, far = None, NEAR_CUT
    for r, o in zip(ranges, offsets(ranges)):
        if r.clip != clip:
            continue
        if r.start <= t <= r.end:
            return o + t - r.start
        off = max(r.start - t, t - r.end)
        if off <= far:
            best, far = o + (0.0 if t < r.start else r.duration), off
    return best


def source_time(ranges: list[Range], at: float) -> tuple[str, float] | None:
    """The moment of a clip that plays at this second of the video."""
    if not ranges:
        return None
    at = max(0.0, min(total(ranges), at))
    r, o = next(((r, o) for r, o in reversed(list(zip(ranges, offsets(ranges)))) if o <= at + 1e-6))
    return r.clip, round(min(r.end, r.start + at - o), 4)


def placed(plan: EditPlan) -> list[Placed]:
    """The sounds that are heard, in order. Ones whose file or moment is gone are left out."""
    if not plan.sounds:
        return []
    library, length, out = {e.file: e for e in load()}, total(plan.ranges), []
    for s in plan.sounds:
        e = library.get(s.file)
        at = out_time(plan.ranges, s.clip, s.t)
        if e is None or at is None or not (folder() / e.file).exists():
            continue
        start = max(0.0, at - e.hit)
        skip = start - (at - e.hit)
        heard = min(e.duration - skip, length - start)
        if heard > 0.02:
            out.append(Placed(s, e, folder() / e.file, at, start, skip, heard))
    return sorted(out, key=lambda p: p.at)


def gain(p: Placed, voice: float) -> float:
    """dB to change the file by, next to a voice of this loudness."""
    return max(-50.0, min(30.0, voice - p.effect.level + UNDER_VOICE + p.sound.volume_db))
