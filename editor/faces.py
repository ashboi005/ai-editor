"""Where the speaker's head is, so pop-up cards never cover it.

Each talk clip is sampled twice a second with OpenCV's bundled frontal-face detector (about 2 s
per minute of video) and cached in faces.json. Boxes are fractions of the clip's own frame.
"""

from __future__ import annotations

import logging
import subprocess
import threading
from statistics import median

from editor.job import Job
from editor.models import Clip
from editor.zoom import for_segment

log = logging.getLogger(__name__)

FPS = 2
LONG_SIDE = 480
NEAR_S = 2.0          # a face seen this close in time still counts (turned head, motion blur)
STILL_S = 45.0        # how far to look for the usual place of a head that isn't found
HAIR = 0.2            # the detector's box starts at the forehead: extend it up by this much
MIN_SCALE = 0.5       # never shrink a card below this

Box = tuple[float, float, float, float]          # x0, y0, x1, y1


def detect(path, width: int, height: int) -> list[tuple[float, Box]]:
    """[(time, box as fractions of the frame)], biggest face per sampled frame."""
    import cv2
    import numpy as np
    k = LONG_SIDE / max(width, height)
    w, h = max(2, round(width * k)), max(2, round(height * k))
    raw = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-i", str(path), "-map", "0:v:0",
                          "-vf", f"fps={FPS},scale={w}:{h},format=gray", "-f", "rawvideo", "-"],
                         capture_output=True, check=True).stdout
    n = len(raw) // (w * h)
    frames = np.frombuffer(raw[:n * w * h], np.uint8).reshape(n, h, w)
    cascade = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
    side = max(24, min(w, h) // 6)
    hits = []
    for i, f in enumerate(frames):
        found = cascade.detectMultiScale(f, 1.1, 6, minSize=(side, side))
        if len(found):
            x, y, fw, fh = max(found, key=lambda b: b[2] * b[3])
            hits.append((i / FPS, (float(x / w), float(y / h), float((x + fw) / w), float((y + fh) / h))))
    # A lone hit with no other face around it in time is a false alarm.
    return [a for a in hits if any(a is not b and abs(a[0] - b[0]) <= NEAR_S for b in hits)]


_locks: dict[str, threading.Lock] = {}


def prepare(job: Job, clips: list[Clip]) -> None:
    """Look for faces in the background while the AI works, so the render finds them ready."""
    def work() -> None:
        try:
            for c in clips:
                track(job, c)
        except Exception as e:  # noqa: BLE001 - e.g. the video was deleted; a render looks again
            log.info("Faces not prepared: %s", e)
    threading.Thread(target=work, name="faces", daemon=True).start()


def track(job: Job, clip: Clip) -> list[tuple[float, Box]]:
    with _locks.setdefault(str(job.dir), threading.Lock()):     # whoever comes second gets the result
        return _track(job, clip)


def _track(job: Job, clip: Clip) -> list[tuple[float, Box]]:
    cache = job.load("faces.json", dict) if job.has("faces.json") else {}
    if clip.id not in cache:
        try:
            cache[clip.id] = detect(job.dir / clip.media, clip.width, clip.height)
        except Exception as e:  # noqa: BLE001 - only affects where cards sit, never fail a render
            log.warning("Face detection skipped for %s: %s", clip.id, e)
            return []
        job.save("faces.json", cache)
    return [(t, tuple(b)) for t, b in cache[clip.id]]


def to_output(box: Box, clip: Clip, zoom: float, W: int, H: int, view=None) -> Box:
    """Clip fractions -> output pixels, following render.frame() (centred crop or letterbox).
    view: the part of the clip that is shown (people.View), if it isn't all of it."""
    if view is not None:
        (x, y, w, h), mode = view.crop(clip, W, H, W)
        k = (max if mode == "fill" else min)(W / w, H / h) * zoom
        dx, dy = (W - w * k) / 2 - x * k, (H - h * k) / 2 - y * k
        return tuple(v * s * k + d for v, s, d in zip(box, (clip.width, clip.height) * 2, (dx, dy) * 2))
    fit = max if clip.frame == "fill" else min
    k = fit(W * zoom / clip.width, H * zoom / clip.height)
    dx, dy = (W - clip.width * k) / 2, (H - clip.height * k) / 2
    return (box[0] * clip.width * k + dx, box[1] * clip.height * k + dy,
            box[2] * clip.width * k + dx, box[3] * clip.height * k + dy)


def usual(near: list[tuple[float, Box]]) -> list[Box]:
    """The detector loses a bowed or turned head for many seconds. If the speaker hardly moved in
    the detections around that time, they are still there."""
    around = [x for d, x in sorted(near, key=lambda h: h[0])[:9] if d <= STILL_S]
    if len(around) < 5:
        return []
    for a, b in ((0, 2), (1, 3)):
        mid = [(x[a] + x[b]) / 2 for x in around]
        if max(mid) - min(mid) > 0.2:
            return []
    return [tuple(median(x[i] for x in around) for i in range(4))]


def head(job: Job, clips: dict[str, Clip], pieces, start: float, end: float, W: int, H: int) -> Box | None:
    """The area the head covers (output pixels, hair included) while a card is up; None = no face."""
    boxes = []
    for p in pieces:
        a, b = max(start, p.out_start), min(end, p.out_end)
        if b <= a or (p.seg and p.seg.layout != "face"):
            continue
        clip = clips[p.clip]
        move = for_segment(job, p.seg, pieces, clips, W, H, 30)
        if p.view is not None:
            f = p.view.face
            here = [to_output((f[0] - f[2] / 2, f[1] - f[3] / 2, f[0] + f[2] / 2, f[1] + f[3] / 2), clip, 1.0, W, H, p.view)] if f else []
            boxes += here + [move.box(b, W, H) for b in here] if move else here
            continue
        s0, s1 = p.src_start + a - p.out_start, p.src_start + b - p.out_start
        seen = track(job, clip)
        hits = [x for t, x in seen if s0 - 0.5 <= t <= s1 + 0.5]
        if not hits:
            near = [(min(abs(t - s0), abs(t - s1)), x) for t, x in seen]
            hits = [x for d, x in near if d <= NEAR_S] or usual(near)
        here = [to_output(x, clip, 1.0, W, H) for x in hits]
        # Zoomed: stay clear of the head at full zoom, and before the move gets there.
        boxes += here + [move.box(b, W, H) for b in here] if move and move.style != "cut" else \
            [move.box(b, W, H) for b in here] if move else here
    if not boxes:
        return None
    x0, y0 = min(b[0] for b in boxes), min(b[1] for b in boxes)
    x1, y1 = max(b[2] for b in boxes), max(b[3] for b in boxes)
    tall = max(b[3] - b[1] for b in boxes)
    return x0, y0 - HAIR * tall, x1, y1


def place(card_h: float, want_y: float, face: Box | None, safe_top: float, captions_top: float,
          gap: float) -> tuple[float, float]:
    """(y, scale) for a centred card: as wanted if that's clear of the face, else just above the
    head (shrunk if needed), else between chin and captions, whichever leaves it bigger."""
    if face is None or want_y + card_h <= face[1] - gap or want_y >= face[3] + gap:
        return want_y, 1.0
    above = face[1] - gap - safe_top
    below = captions_top - gap - (face[3] + gap)
    ka, kb = min(1.0, above / card_h), min(1.0, below / card_h)
    if ka >= 0.75 or ka >= kb:
        k = max(MIN_SCALE, ka)
        return max(safe_top, face[1] - gap - card_h * k), k
    k = max(MIN_SCALE, kb)
    return face[3] + gap, k
