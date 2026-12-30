"""Less echo in a voice recorded in a bare room, without a microphone near the mouth.

Method: weighted prediction error (WPE, Nakatani et al. 2010). In every narrow frequency band, what
a room adds later can be predicted from what was heard a moment earlier; that part is subtracted.
The first few hundredths of a second are left alone, so the voice keeps its own sound. A phone's two
microphones make the prediction better. What is left of the tail is then turned down a little.

The recording itself never changes: the cleaned voice is a file of its own (media/<clip>.dry.m4a),
used while EditPlan.dry is on. The work runs in a process of its own (python -m editor.dereverb),
which keeps its memory and its many small matrix products away from the server.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
from concurrent.futures import ProcessPoolExecutor
from contextlib import nullcontext
from pathlib import Path

import numpy as np

from editor import ROOT, ff
from editor.job import Job
from editor.models import Clip, EditPlan, Role

log = logging.getLogger("editor")

RATE = 48000
N, HOP = 1536, 384                       # 32 ms windows, 8 ms steps
DELAY = 3                                # steps that count as the voice itself
TAPS = ((1000, 24), (4000, 18), (24000, 10))     # up to this Hz: how many steps back the echo is looked for
ROUNDS = 3
BLOCK, OVER = 60.0, 1.0                  # seconds worked on at a time, and the cross-fade between them
TAIL_S, TAIL_FLOOR, TAIL_AMOUNT = 0.5, 0.4, 0.6   # leftover tail: assumed decay time, most it is turned down, how eagerly
_WINDOW = np.sin(np.pi * (np.arange(N) + 0.5) / N)


def _stft(x: np.ndarray) -> np.ndarray:
    """channels x samples -> channels x steps x bands"""
    p = np.pad(x, ((0, 0), (N, N + HOP)))
    frames = np.lib.stride_tricks.sliding_window_view(p, N, axis=1)[:, ::HOP]
    return np.fft.rfft(frames * _WINDOW, axis=-1).astype(np.complex64)


def _istft(spec: np.ndarray, length: int) -> np.ndarray:
    frames = np.fft.irfft(spec, N, axis=-1) * _WINDOW
    out, norm = np.zeros((spec.shape[0], N + (spec.shape[1] - 1) * HOP)), np.zeros(N + (spec.shape[1] - 1) * HOP)
    for k in range(spec.shape[1]):
        out[:, k * HOP:k * HOP + N] += frames[:, k]
        norm[k * HOP:k * HOP + N] += _WINDOW ** 2
    return (out / np.maximum(norm, 1e-8))[:, N:N + length]


def _band(y: np.ndarray, taps: int) -> np.ndarray:
    """One band (channels x steps) with its predictable late part taken out."""
    ch, steps = y.shape
    top = np.abs(y).max() + 1e-20
    y = y / top      # single precision is enough then
    past = np.zeros((ch * taps, steps), np.complex64)
    for k in range(taps):
        past[k * ch:(k + 1) * ch, DELAY + k:] = y[:, :steps - DELAY - k]
    late, out = past.conj().T, y
    for _ in range(ROUNDS):
        power = (np.abs(out) ** 2).mean(0)
        power = (np.r_[power[:1], power[:-1]] + power + np.r_[power[1:], power[-1:]]) / 3
        weighted = past * (1 / np.maximum(power, 1e-6 * power.max() + 1e-14)).astype(np.float32)
        r = (weighted @ late).astype(complex)
        r += (1e-6 * np.trace(r).real / len(r) + 1e-12) * np.eye(len(r))
        out = y - np.linalg.solve(r, weighted @ y.conj().T).conj().T.astype(np.complex64) @ past
    return out * top


def _soften_tail(spec: np.ndarray) -> np.ndarray:
    decay, wait = np.exp(-6.9 * 2 * HOP / RATE / TAIL_S), round(0.05 * RATE / HOP)
    power = (np.abs(spec) ** 2).mean(0)
    tail, ringing = np.zeros_like(power), np.zeros(power.shape[1])
    for t in range(wait, len(power)):
        ringing = decay * ringing + (1 - decay) * power[t - wait]
        tail[t] = ringing
    gain = np.sqrt(np.maximum(1 - TAIL_AMOUNT * decay ** wait * tail / np.maximum(power, 1e-14), TAIL_FLOOR ** 2))
    gain = (np.r_[gain[:1], gain[:-1]] + 2 * gain + np.r_[gain[1:], gain[-1:]]) / 4
    gain = (np.c_[gain[:, :1], gain[:, :-1]] + gain + np.c_[gain[:, 1:], gain[:, -1:]]) / 3
    return spec * gain[None].astype(np.float32)


def _clean_block(x: np.ndarray) -> np.ndarray:
    if x.shape[1] < RATE or not np.abs(x).max() > 1e-5:
        return x
    spec = _stft(x)
    hz = np.arange(spec.shape[2]) * RATE / N
    taps = [next(t for top, t in TAPS if f <= top) for f in hz]
    spec = np.stack([_band(spec[:, :, b], taps[b]) for b in range(spec.shape[2])], axis=-1)
    return _istft(_soften_tail(spec), x.shape[1])


def clean(x: np.ndarray, workers: int = 1) -> np.ndarray:
    """channels x samples at 48 kHz, as loud as before."""
    size, over, out = int(BLOCK * RATE), int(OVER * RATE), np.zeros(x.shape, np.float32)
    fade = np.sin(np.linspace(0, np.pi / 2, over)) ** 2
    starts = list(range(0, max(1, x.shape[1] - over), size))
    if len(starts) > 1 and x.shape[1] - starts[-1] < size // 4:      # no tiny block at the end
        starts.pop()
    ends = [min(at + size + over, x.shape[1]) for at in starts[:-1]] + [x.shape[1]]
    blocks = (x[:, a:b] for a, b in zip(starts, ends))
    with (ProcessPoolExecutor(min(workers, len(starts))) if workers > 1 and len(starts) > 1 else nullcontext()) as pool:
        for at, end, block in zip(starts, ends, pool.map(_clean_block, blocks) if pool else map(_clean_block, blocks)):
            block = np.array(block, dtype=np.float32)
            if at:
                block[:, :over] = block[:, :over] * fade + out[:, at:at + over] * (1 - fade)
            out[:, at:end] = block
    # Taking the echo out makes it quieter. The speech keeps its level, or the final loudness
    # step would turn everything up, the music too.
    before, after = _speech_level(x), _speech_level(out)
    if before > 0 and after > 0:
        out *= min(before / after, 4.0)
    over_top = np.abs(out) > 0.9         # the few peaks this pushes too high are rounded off
    out[over_top] = np.sign(out[over_top]) * (0.9 + 0.1 * np.tanh((np.abs(out[over_top]) - 0.9) / 0.1))
    return out


def _speech_level(x: np.ndarray) -> float:
    """Average level while someone speaks (the quiet 10 dB below the average don't count)."""
    k = RATE // 10
    power = (x[:, :x.shape[1] // k * k].reshape(len(x), -1, k) ** 2).mean((0, 2))
    return float(np.sqrt(power[power >= power.mean() / 10].mean())) if len(power) else 0.0


def clean_file(src: Path, dest: Path) -> None:
    raw = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-i", str(src), "-map", "0:a:0",
                          # follow the file's timestamps like a render does (a late start, a phone's small corrections)
                          "-af", "aresample=async=1000:first_pts=0", "-ac", "2", "-ar", str(RATE), "-f", "f32le", "-"], capture_output=True, check=True).stdout
    x = np.frombuffer(raw, np.float32).reshape(-1, 2).T
    if np.array_equal(x[0], x[1]):       # really one microphone: don't do the work twice
        x = x[:1]
    y = clean(x, workers=max(1, min(4, (os.cpu_count() or 2) // 2)))
    tmp = dest.with_name(f".tmp_{dest.name}")
    try:
        subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-y", "-f", "f32le", "-ar", str(RATE), "-ac", str(len(y)),
                        "-i", "-", "-ac", "2", "-c:a", "aac", "-b:a", "256k", str(tmp)], input=y.T.astype("<f4").tobytes(), check=True)
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


# ---- for the editor ------------------------------------------------------------------------
_making: dict[str, threading.Lock] = {}
_guard = threading.Lock()


def path(job: Job, clip: Clip) -> Path:
    return job.dir / "media" / f"{clip.id}.dry.m4a"


def voice(job: Job, clip: Clip, plan: EditPlan) -> str | None:
    """The cleaned voice this edit uses for a clip (relative to the job), or None for the sound as recorded."""
    p = path(job, clip)
    return p.relative_to(job.dir).as_posix() if plan.dry and clip.role == Role.talk and p.exists() else None


def prepare(job: Job, clips: list[Clip]) -> None:
    """Make the cleaned voice of every talking clip that doesn't have one yet."""
    for clip in clips:
        if clip.role != Role.talk or not clip.media or not clip.has_audio:
            continue
        with _guard:
            lock = _making.setdefault(f"{job.id}/{clip.id}", threading.Lock())
        with lock:
            if path(job, clip).exists():
                continue
            with ff.heavy(light=True):
                done = subprocess.run([sys.executable, "-m", "editor.dereverb", str(job.dir / clip.media), str(path(job, clip))],
                                      cwd=ROOT, env=os.environ | {"OPENBLAS_NUM_THREADS": "1"}, capture_output=True, text=True,
                                      encoding="utf-8", errors="replace")
            if done.returncode:
                log.warning("Echo reduction of %s failed: %s", clip.id, done.stderr[-800:])
                raise RuntimeError("Couldn't reduce the echo in this recording.")


if __name__ == "__main__":
    clean_file(Path(sys.argv[1]), Path(sys.argv[2]))
