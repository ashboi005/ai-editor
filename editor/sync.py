"""Audio sync between clips recorded at the same time (e.g. face cam + screen recording with
the mic on). Matching the loudness envelopes finds the time offset, so the second clip can be
shown as b-roll that stays in sync with whatever is cut from the talking clip, instead of being
transcribed a second time.
"""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path

import numpy as np

from editor.config import settings
from editor.models import Clip, Role

log = logging.getLogger(__name__)

RATE = 8000          # decode rate
HOP = 80             # 10 ms envelope frames
MIN_OVERLAP_S = 3.0
MIN_DYNAMICS = 0.25  # std of the log-energy envelope; speech is ~0.8-1.5


def envelope(path: Path) -> np.ndarray:
    """Log-energy envelope at 100 Hz, zero-mean / unit-variance."""
    out = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-i", str(path),
                          "-map", "0:a:0", "-ac", "1", "-ar", str(RATE), "-f", "f32le", "-"],
                         capture_output=True, check=True)
    x = np.frombuffer(out.stdout, dtype=np.float32)
    n = len(x) // HOP
    if n < 10:
        return np.zeros(0)
    e = np.log1p(1000 * np.sqrt((x[: n * HOP].reshape(n, HOP) ** 2).mean(axis=1)))
    # Ignore the first/last 0.2 s (encoder fades) and require speech-like dynamics: a steady
    # tone or music bed has a nearly flat envelope and would "match" anything.
    core = e[20:-20] if len(e) > 100 else e
    if core.std() < MIN_DYNAMICS:
        return np.zeros(0)
    return (e - core.mean()) / core.std()


def find_offset(a: np.ndarray, b: np.ndarray, fps: float = RATE / HOP) -> tuple[float, float]:
    """(offset seconds, score 0..1) such that b_time = a_time + offset."""
    if len(a) == 0 or len(b) == 0:
        return 0.0, 0.0
    n = len(a) + len(b) - 1
    size = 1 << (n - 1).bit_length()
    corr = np.fft.irfft(np.fft.rfft(a, size) * np.conj(np.fft.rfft(b, size)), size)
    # corr[k] pairs a[i] with b[i - k]; negative k wrap to the end.
    corr = np.concatenate([corr[-(len(b) - 1):], corr[:len(a)]]) if len(b) > 1 else corr[:len(a)]
    lags = np.arange(-(len(b) - 1), len(a))
    overlap = np.minimum(len(a), lags + len(b)) - np.maximum(0, lags)
    valid = overlap >= MIN_OVERLAP_S * fps
    if not valid.any():
        return 0.0, 0.0
    score = np.where(valid, corr / np.maximum(overlap, 1), -np.inf)
    k = int(np.argmax(score))
    # a[i] matches b[i - lag] -> b_time = a_time - lag
    return float(-lags[k] / fps), float(score[k])


def link_duplicates(clips: list[Clip], job_dir: Path, forced: set[str]) -> list[str]:
    """For clips with audio that repeat an earlier talking clip's audio, turn them into b-roll
    synced to it. Clips whose role the user set explicitly keep their role (but still get the
    sync offset if they match). Returns human-readable notes."""
    threshold = float(settings().get("sync", {}).get("min_score", 0.55))
    notes: list[str] = []
    talks = [c for c in clips if c.role == Role.talk]
    if not talks:
        return notes
    env: dict[str, np.ndarray] = {}

    def get(c: Clip) -> np.ndarray:
        if c.id not in env:
            try:
                env[c.id] = envelope(job_dir / c.media)
            except subprocess.CalledProcessError:
                env[c.id] = np.zeros(0)
        return env[c.id]

    primary = talks[0]
    for c in clips:
        if c is primary or not c.has_audio or c.role == Role.still or not c.media:
            continue
        best = (0.0, 0.0, None)
        for t in [x for x in talks if x is not c and x.sync_to is None]:
            off, score = find_offset(get(t), get(c))
            if score > best[1]:
                best = (off, score, t)
        off, score, ref = best
        if ref is None or score < threshold:
            continue
        c.sync_to, c.sync_offset = ref.id, round(off, 3)
        if c.role == Role.talk and Path(c.src).name not in forced:
            c.role = Role.broll
            c.audio = None
            notes.append(f"{c.id} was recorded together with {ref.id} (audio match {score:.2f}); "
                         f"using it as synced b-roll")
        log.info("Synced %s to %s: offset %.3fs (score %.2f)", c.id, ref.id, off, score)
    return notes
