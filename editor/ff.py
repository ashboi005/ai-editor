"""Thin helpers around ffmpeg / ffprobe."""

from __future__ import annotations

import json
import re
import subprocess
import threading
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from typing import Callable

from editor.config import settings


class FFmpegError(RuntimeError):
    pass


_heavy = threading.RLock()


@contextmanager
def heavy(waiting: Callable[[], object] | None = None, go: Callable[[], object] | None = None):
    """One at a time across all videos: a render alone takes most cores and ~3 GB of memory."""
    if not _heavy.acquire(blocking=False):
        if waiting:
            waiting()
        _heavy.acquire()
        if go:
            go()
    try:
        yield
    finally:
        _heavy.release()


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
