"""Ingest: classify each uploaded file, make constant-frame-rate proxies, extract speech audio."""

from __future__ import annotations

import logging

import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from editor import ff, sync
from editor.config import settings
from editor.job import Job
from editor.models import Clip, Role

IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".heic"}
# Clips quieter than this on average are treated as having no speech.
SPEECH_DB = -45.0
# Proxies are capped at this many pixels on the long edge (final output is 1080x1920).
PROXY_LONG_EDGE = 1920
PROXY_LANDSCAPE = 2560      # calls and screen recordings get cropped: keep more of what was recorded


log = logging.getLogger(__name__)


def classify(src: Path, info: dict) -> tuple[Role, bool]:
    """Return (role, has_audio) for a file."""
    if src.suffix.lower() in IMAGE_EXT:
        return Role.still, False
    streams = info.get("streams", [])
    has_video = any(s.get("codec_type") == "video" for s in streams)
    has_audio = any(s.get("codec_type") == "audio" for s in streams)
    if not has_video:
        raise ValueError(f"{src.name}: no video stream (audio-only files are not supported as clips)")
    if not has_audio:
        return Role.broll, False
    level = ff.mean_volume_db(src)
    return (Role.talk if level is not None and level > SPEECH_DB else Role.broll), True


def display_size(info: dict) -> tuple[int, int]:
    v = next(s for s in info["streams"] if s.get("codec_type") == "video")
    w, h = int(v["width"]), int(v["height"])
    if abs(ff.rotation(v)) % 180 == 90:
        w, h = h, w
    return w, h


def proxy(src: Path, dest: Path, clip: Clip, job: Job, start: float = 0.0, length: float | None = None) -> Clip:
    """Convert a video (or a stretch of it) to the constant-frame-rate file the editor works with."""
    scale = (f"scale='if(gt(iw,ih),min({PROXY_LANDSCAPE},iw),-2)'"
             f":'if(gt(iw,ih),-2,min({PROXY_LONG_EDGE},ih))'")
    args = (["-ss", f"{start:.3f}", "-t", f"{length:.3f}"] if length is not None else []) + ["-i", str(src)]
    args += ["-map", "0:v:0", "-vf", f"fps={settings().video.fps},{scale},setsar=1"]
    args += ff.video_encoder_args("proxy")
    if clip.has_audio:
        args += ["-map", "0:a:0", "-c:a", "aac", "-b:a", "256k", "-ar", "48000", "-ac", "2"]
        if length is not None:
            args += ["-af", "aresample=async=1:first_pts=0"]
    with ff.heavy(light=True):
        ff.run(args + ["-movflags", "+faststart", str(dest)])
    clip.media = dest.relative_to(job.dir).as_posix()
    # Re-probe the proxy: its duration is what all timestamps refer to.
    info = ff.probe(dest)
    clip.duration = float(info["format"]["duration"])
    clip.width, clip.height = display_size(info)
    clip.frame = "fitblur" if clip.landscape else "fill"
    return clip


def speech_audio(job: Job, clip: Clip) -> None:
    flac = job.media_dir / f"{clip.id}.flac"
    ff.run(["-i", str(job.dir / clip.media), "-map", "0:a:0", "-ac", "1", "-ar", "16000", "-c:a", "flac", str(flac)])
    clip.audio = flac.relative_to(job.dir).as_posix()


def ingest(job: Job, files: list[Path], roles: dict[str, Role] | None = None,
           notes: dict[str, str] | None = None) -> list[Clip]:
    """Process uploads in the given order. `roles` / `notes` are keyed by file name."""
    roles, notes = roles or {}, notes or {}

    def one(i: int, src: Path) -> Clip:
        src = src.resolve()
        info = ff.probe(src)
        role, has_audio = classify(src, info)
        role = roles.get(src.name, role)
        w, h = display_size(info)
        duration = float(info.get("format", {}).get("duration") or 0.0)
        cid = f"c{i}"
        clip = Clip(id=cid, src=str(src), role=role, width=w, height=h, duration=duration,
                    has_audio=has_audio, note=notes.get(src.name, ""))
        clip.frame = "fitblur" if clip.landscape else "fill"

        if role == Role.still:
            dest = job.media_dir / f"{cid}{src.suffix.lower()}"
            shutil.copy2(src, dest)
            clip.media = dest.relative_to(job.dir).as_posix()
        else:
            proxy(src, job.media_dir / f"{cid}.mp4", clip, job)
        return clip
    with ThreadPoolExecutor(4) as pool:     # the conversions themselves queue in ff.heavy()
        clips = list(pool.map(one, range(1, len(files) + 1), files))

    # Same moment recorded twice (face cam + screen recording with the mic on): keep one as
    # the talking clip and show the other as b-roll in sync with it.
    for note in sync.link_duplicates(clips, job.dir, forced=set(roles)):
        log.info(note)

    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda c: speech_audio(job, c), [c for c in clips if c.role == Role.talk]))

    if not any(c.role == Role.talk for c in clips):
        raise ValueError("No clip with speech found. Mark at least one clip as 'talk'.")
    from editor import pool  # late import: it builds on edits, which gets here through the pipeline
    return pool.save_clips(job, clips)
