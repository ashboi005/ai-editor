"""What the audio itself says about pauses. Transcribers often stretch a word's end over the
silence after it, or start the next word late, so cut points are checked against loudness.

Levels are dB per 10 ms, cached per clip in loudness.json.
"""

from __future__ import annotations

import logging
import subprocess
from dataclasses import dataclass

import numpy as np

from editor.job import Job
from editor.models import Clip, Role, Word

log = logging.getLogger(__name__)

RATE, HOP = 16000, 160
FPS = RATE // HOP
MIN_SILENCE = 0.3
BLIP = 4               # frames: a click this short doesn't end a silence
MIN_CONTRAST = 12.0    # dB between room and speech; below it (constant noise) don't guess


@dataclass
class Loudness:
    db: np.ndarray
    silences: list[tuple[float, float]]

    def quietest(self, lo: float, hi: float, near: float) -> float:
        """The quietest instant in [lo, hi], preferring points close to `near`."""
        a, b = max(0, round(lo * FPS)), min(len(self.db), round(hi * FPS) + 1)
        if b - a < 2:
            return near
        smooth = np.convolve(np.pad(self.db, 1, mode="edge"), np.ones(3) / 3, "valid")[a:b]
        t = np.arange(a, b) / FPS
        return float(t[int(np.argmin(smooth + 40 * np.abs(t - near)))])


def analyse(db: np.ndarray) -> Loudness:
    if len(db) < FPS:
        return Loudness(db, [])
    floor, speech = np.percentile(db, 5), np.percentile(db, 80)
    if speech - floor < MIN_CONTRAST:
        return Loudness(db, [])
    quiet = db < floor + 0.4 * (speech - floor)
    runs: list[list[int]] = []
    edges = np.flatnonzero(np.diff(np.concatenate([[0], quiet.astype(np.int8), [0]])))
    for a, b in zip(edges[::2], edges[1::2]):
        if runs and a - runs[-1][1] <= BLIP:
            runs[-1][1] = int(b)
        else:
            runs.append([int(a), int(b)])
    return Loudness(db, [(a / FPS, b / FPS) for a, b in runs if b - a >= MIN_SILENCE * FPS])


def measure(path) -> list[int]:
    raw = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-i", str(path), "-map", "0:a:0",
                          "-ac", "1", "-ar", str(RATE), "-f", "f32le", "-"], capture_output=True, check=True).stdout
    x = np.frombuffer(raw, np.float32)
    n = len(x) // HOP
    rms = np.sqrt((x[:n * HOP].reshape(n, HOP) ** 2).mean(axis=1)) if n else np.zeros(0)
    return [int(v) for v in np.round(20 * np.log10(rms + 1e-5))]


def load(job: Job, clips: list[Clip]) -> dict[str, Loudness]:
    """Loudness of every talk clip (measured once per job)."""
    cache = job.load("loudness.json", dict) if job.has("loudness.json") else {}
    out, new = {}, False
    for c in clips:
        if c.role != Role.talk or not c.media:
            continue
        if c.id not in cache:
            try:
                cache[c.id] = measure(job.dir / (c.audio or c.media))
                new = True
            except (OSError, subprocess.CalledProcessError) as e:
                log.warning("Couldn't measure loudness of %s: %s", c.id, e)
                continue
        out[c.id] = analyse(np.array(cache[c.id], dtype=float))
    if new:
        job.save("loudness.json", cache)
    return out


def voice_level(job: Job, clips: list[Clip], ranges: list) -> float | None:
    """Loudness (about LUFS) of the kept speech, pauses not counted. None if it can't be measured."""
    loud = load(job, clips)
    parts = [loud[r.clip].db[round(r.start * FPS):round(r.end * FPS)] for r in ranges if r.clip in loud]
    db = np.concatenate(parts) if parts else np.zeros(0)
    db = db[db > -70]
    if len(db) < FPS:
        return None

    def mean(x: np.ndarray) -> float:
        return float(10 * np.log10((10 ** (x / 10)).mean()))
    return mean(db[db > mean(db) - 10])


def tighten_words(words: list[Word], loud: dict[str, Loudness]) -> None:
    """Pull word edges out of silences and overlaps, in place. Speech is never trimmed."""
    for w, nxt in zip(words, words[1:] + [None]):
        if nxt is not None and nxt.clip == w.clip and w.start < nxt.start < w.end:
            w.end = nxt.start
        for a, b in (loud[w.clip].silences if w.clip in loud else []):
            if b <= w.start or a >= w.end:
                continue
            if a > w.start + 0.05 and b >= w.end - 0.1:
                w.end = max(w.start + 0.05, a)
            elif a <= w.start + 0.05 and b < w.end - 0.05:
                w.start = b
