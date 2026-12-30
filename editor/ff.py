"""Thin helpers around ffmpeg / ffprobe."""

from __future__ import annotations

import ctypes
import json
import os
import re
import subprocess
import threading
import time
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from typing import Callable

from editor.config import settings


class FFmpegError(RuntimeError):
    pass


SETTLE_S = 6.0          # a render needs this long to take the memory it will use
_turn = threading.Condition()
_running: list[tuple[float, bool]] = []      # (start, light) of every render and conversion in progress


def free_memory_mb() -> float:
    """Memory that programs can still take. Unknown (not Windows) counts as plenty."""
    if os.name != "nt":
        return float("inf")

    class Status(ctypes.Structure):
        _fields_ = [("size", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [
            (n, ctypes.c_ulonglong) for n in ("total", "free", "page_total", "page_free", "v_total", "v_free", "v_ext")]
    st = Status()
    st.size = ctypes.sizeof(st)
    return st.free / 2**20 if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)) else float("inf")


def _room(light: bool) -> bool:
    """The first one always goes. Another joins it only if the memory is there: a PC that starts
    swapping renders both slower than one after the other."""
    if not _running:
        return True
    web = settings().web
    settling = any(not lt and time.monotonic() - at < SETTLE_S for at, lt in _running)
    need = float(web.get("render_free_mb", 2500)) * (0.5 if light else 1)
    return len(_running) < int(web.get("parallel_renders", 2)) and not settling and free_memory_mb() >= need


@contextmanager
def heavy(waiting: Callable[[], object] | None = None, go: Callable[[], object] | None = None, light: bool = False):
    """Renders and conversions (light: they need less memory) over all videos: up to `parallel_renders`
    at once."""
    with _turn:
        ready = _room(light)
        if ready:
            me = (time.monotonic(), light)
            _running.append(me)
    if not ready:
        if waiting:
            waiting()
        with _turn:
            while not _room(light):
                _turn.wait(1.0)     # memory frees up without anyone telling us
            me = (time.monotonic(), light)
            _running.append(me)
        if go:
            go()
    try:
        yield
    finally:
        with _turn:
            _running.remove(me)
            _turn.notify_all()


def run(args: list[str], cwd: Path | None = None) -> str:
    """Run ffmpeg with args (without the leading 'ffmpeg'); return stderr text."""
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-y", *args]
    proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        tail = "\n".join(proc.stderr.strip().splitlines()[-25:])
        raise FFmpegError(f"ffmpeg failed ({proc.returncode}):\n{tail}")
    return proc.stderr


def probe(path: Path) -> dict:
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if proc.returncode != 0:
        raise FFmpegError(f"ffprobe failed on {path}: {proc.stderr.strip()}")
    return json.loads(proc.stdout)


def rotation(stream: dict) -> int:
    """Rotation of a video stream in degrees (phone footage stores this as metadata)."""
    for sd in stream.get("side_data_list", []) or []:
        if "rotation" in sd:
            return int(round(float(sd["rotation"])))
    tag = (stream.get("tags") or {}).get("rotate")
    return int(tag) if tag else 0


def mean_volume_db(path: Path) -> float | None:
    """Mean audio level in dB, or None if there is no audio."""
    try:
        err = run(["-i", str(path), "-map", "0:a:0", "-af", "volumedetect", "-f", "null", "-"])
    except FFmpegError:
        return None
    m = re.search(r"mean_volume:\s*(-?[\d.]+) dB", err)
    return float(m.group(1)) if m else None


@lru_cache(maxsize=1)
def nvenc_available() -> bool:
    try:
        run(["-f", "lavfi", "-i", "color=c=black:s=256x256:d=0.1", "-c:v", "h264_nvenc", "-f", "null", "-"])
        return True
    except FFmpegError:
        return False


def video_encoder_args(quality: str) -> list[str]:
    """quality: 'final' | 'preview' | 'proxy'."""
    v = settings().video
    use_nvenc = v.encoder == "h264_nvenc" and nvenc_available()
    if use_nvenc:
        preset = {"final": v.final_preset, "preview": v.preview_preset, "proxy": "p4"}[quality]
        cq = {"final": v.final_cq, "preview": 28, "proxy": 18}[quality]
        return ["-c:v", "h264_nvenc", "-preset", preset, "-rc", "vbr", "-cq", str(cq), "-b:v", "0",
                "-pix_fmt", "yuv420p"]
    preset = {"final": "medium", "preview": "veryfast", "proxy": "veryfast"}[quality]
    crf = {"final": 19, "preview": 28, "proxy": 18}[quality]
    return ["-c:v", "libx264", "-preset", preset, "-crf", str(crf), "-pix_fmt", "yuv420p"]


def run_bytes(args: list[str]) -> bytes:
    """Run ffmpeg with args that write to "-"; return what it wrote."""
    proc = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", *args], capture_output=True)
    if proc.returncode != 0 or not proc.stdout:
        raise FFmpegError(f"ffmpeg failed ({proc.returncode}): {proc.stderr.decode('utf-8', 'replace')[-500:]}")
    return proc.stdout
