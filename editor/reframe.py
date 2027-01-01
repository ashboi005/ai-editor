"""Keep the speaker equally big and in the same place through a whole clip.

A phone that gets touched, or a chair that moves, changes the framing between takes. Here every
stretch of a clip between two pauses gets a crop of its own that puts the face where the chosen
framing has it. Only crops, so no new picture is made up, and nothing moves while someone talks
(unless the camera itself did).
The crops are kept in the plan (Framing) in the clip's own time; people.pieces() turns them into
what is shown, for the page, the render and the export alike.
"""

from __future__ import annotations

import logging
import subprocess
from statistics import median

import numpy as np

from editor import faces, loudness
from editor.job import Job
from editor.models import Clip, Framing, FrameStep

# Width of the face, and where its middle is, as fractions of the vertical picture.
PRESETS = {"body": (0.32, 0.5, 0.27), "waist": (0.42, 0.5, 0.30), "head": (0.56, 0.5, 0.36)}
KINDS = ("even", *PRESETS, "frame", "box")
MAX_ZOOM = 2.75        # closer than this and a full HD recording looks blurry
SOFT = 1.9             # from here on it is worth a warning
PAUSE_S = 0.7          # the framing only changes in pauses at least this long
LONG_S = 25.0          # without such a pause for this long, a shorter one will do
FEW = 6                # faces a stretch needs to be measured by itself
NEAR_S = 60.0
GAP_S = 12.0           # faces further apart than this say nothing about a sudden change
KNOCK = 1.25           # the face getting this much bigger or smaller at once is the camera, not the speaker
RARE = 0.05            # a framing seen for less of the clip than this doesn't hold the rest back
ASPECT = 9 / 16

log = logging.getLogger("editor")

Box = tuple[float, float, float, float]


class NoFace(ValueError):
    pass


def _whole(clip: Clip) -> tuple[float, float]:
    """The biggest vertical cut-out of the clip (pixels)."""
    w = min(clip.width, clip.height * ASPECT)
    return w, w / ASPECT


def _faces(job: Job, clip: Clip) -> list[tuple[float, float, float, float]]:
    """(time, middle x, middle y, width) in pixels, without things taken for a face by mistake."""
    seen = [(t, (b[0] + b[2]) / 2 * clip.width, (b[1] + b[3]) / 2 * clip.height, (b[2] - b[0]) * clip.width)
            for t, b in faces.track(job, clip)]
    out = []
    for i, f in enumerate(seen):
        sides = [[g[3] for g in part if abs(g[0] - f[0]) <= NEAR_S] for part in (seen[max(0, i - 7):i + 1], seen[i:i + 8])]
        if any(len(s) > 1 and 0.6 < f[3] / median(s) < 1.6 for s in sides):
            out.append(f)
    return out


def _knocks(job: Job, clip: Clip, seen: list[tuple[float, float, float, float]]) -> list[float]:
    """Moments at which the face suddenly has another size: the camera zoomed or was moved."""
    jumps = []
    for i in range(3, len(seen) - 2):
        a = [f for f in seen[max(0, i - 6):i] if seen[i][0] - f[0] <= GAP_S]
        b = [f for f in seen[i:i + 6] if f[0] - seen[i - 1][0] <= GAP_S]
        if len(a) >= 3 and len(b) >= 3:
            before, after = median(f[3] for f in a), median(f[3] for f in b)
            k, mid = before / after, (before * after) ** 0.5
            if max(k, 1 / k) > KNOCK:
                # How cleanly this splits them: faces on the wrong side count against it.
                wrong = sum((f[3] > mid) != (k > 1) for f in a) + sum((f[3] > mid) != (k < 1) for f in b)
                jumps.append((wrong, -max(k, 1 / k), i))
    found: list[float] = []
    for _, _, i in sorted(jumps):
        if all(abs(seen[i][0] - t) > 3.0 and abs(seen[i - 1][0] - t) > 3.0 for t in found):
            found.append(_changeover(job, clip, seen[i - 1][0], seen[i][0]))
    return sorted(found)


def _changeover(job: Job, clip: Clip, a: float, b: float) -> float:
    """When between a and b the picture stops looking like it does at a and starts looking like b."""
    w, h, fps = 64, 112, 30
    try:
        raw = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-ss", f"{a:.3f}", "-t", f"{b - a + 0.1:.3f}", "-i", str(job.dir / clip.media), "-an", "-vf",
                      f"fps={fps},scale={w}:{h},format=gray", "-f", "rawvideo", "-"], capture_output=True, check=True).stdout
        f = np.frombuffer(raw, np.uint8).reshape(-1, h * w).astype(float)
        nearer = np.abs(f - f[-1]).mean(1) < np.abs(f - f[0]).mean(1)
        # The split with the fewest frames on the wrong side of it.
        wrong = [nearer[:i].sum() + (~nearer[i:]).sum() for i in range(1, len(f))]
        return min(b, a + (int(np.argmin(wrong)) + 1) / fps)
    except Exception as e:  # noqa: BLE001 - then it changes halfway
        log.warning("Couldn't look up when the framing of %s changes: %s", clip.id, e)
        return (a + b) / 2


def _stretches(job: Job, clip: Clip, knocks: list[float]) -> list[tuple[float, float]]:
    """The clip cut up in the middle of its pauses, and where the camera was knocked."""
    loud = loudness.load(job, [clip]).get(clip.id)
    pauses = loud.silences if loud else []
    marks, last = [], 0.0
    for i, (a, b) in enumerate(pauses):
        following = next((q for q in pauses[i + 1:] if q[1] - q[0] >= PAUSE_S), (clip.duration, clip.duration))
        if (b - a >= PAUSE_S or following[0] - last > LONG_S) and (a + b) / 2 - last >= 1.0:
            last = (a + b) / 2
            marks.append(last)
    knocks = [next((m for m in marks if abs(m - k) <= 0.4), k) for k in knocks]      # a pause right there is nicer
    marks = sorted({*(m for m in marks if all(abs(m - k) >= 1.0 for k in knocks)), *knocks})
    edges = [0.0, *marks, clip.duration]
    return [(a, b) for a, b in zip(edges, edges[1:]) if b > a]


def _weighted(rows: list[tuple[float, float]]) -> float:
    rows, half, acc = sorted(rows), sum(w for _, w in rows) / 2, 0.0
    for v, w in rows:
        acc += w
        if acc >= half:
            return v
    return rows[-1][0]


def face_at(job: Job, clip: Clip, t: float) -> tuple[float, float, float]:
    """Middle and width (pixels) of the face around a moment."""
    near = sorted((abs(f[0] - t), f[1:]) for f in _faces(job, clip) if abs(f[0] - t) <= 4.0)[:5]
    if not near:
        raise NoFace("I can't see your face at that moment. Go to one where you look at the camera.")
    return tuple(median(f[i] for _, f in near) for i in range(3))


def target_of(job: Job, clip: Clip, t: float, box: Box) -> tuple[float, float, float]:
    """The framing a cut-out of the picture (fractions of the clip) has at a moment: face width, x, y."""
    x, y, w, h = box[0] * clip.width, box[1] * clip.height, box[2] * clip.width, box[3] * clip.height
    full_w, full_h = _whole(clip)
    cw = min(full_w, max(w, h * ASPECT))
    ch = cw / ASPECT
    x, y = x + w / 2 - cw / 2, y + h / 2 - ch / 2
    x, y = min(max(0.0, x), clip.width - cw), min(max(0.0, y), clip.height - ch)
    fx, fy, fw = face_at(job, clip, t)
    if not (x <= fx <= x + cw and y <= fy <= y + ch):
        raise NoFace("Your face has to be inside of the frame.")
    return fw / cw, (fx - x) / cw, (fy - y) / ch


def shown_at(clip: Clip, framing: Framing | None, t: float) -> Box:
    """The cut-out on screen at a moment (fractions of the clip)."""
    if framing and (s := next((s for s in framing.steps if s.start <= t < s.end), framing.steps[-1] if framing.steps else None)):
        return tuple(s.box)
    w, h = _whole(clip)
    return (1 - w / clip.width) / 2, (1 - h / clip.height) / 2, w / clip.width, h / clip.height


def work_out(job: Job, clip: Clip, kind: str, target: tuple[float, float, float] | None = None) -> Framing:
    """The crops that give the clip one framing. target: face width, x and y, for "frame" and "box"."""
    seen = _faces(job, clip)
    if len(seen) < 3:
        raise NoFace("I can't find a face in this clip, so there is nothing to go by.")
    knocks = _knocks(job, clip, seen)
    full_w, full_h = _whole(clip)
    rows = []         # start, end, face x, y, width, number of faces
    for a, b in _stretches(job, clip, knocks):
        mine = [f for f in seen if a <= f[0] < b]
        rows.append([a, b, *(median(f[i] for f in mine) if mine else 0.0 for i in (1, 2, 3)), len(mine)])
    sure = [r for r in rows if r[5] >= FEW] or [r for r in rows if r[5]]
    for r in rows:
        if r in sure:
            continue
        # Too few faces here: go by the ones nearest to it, seen with the camera as it is here.
        mid = (r[0] + r[1]) / 2
        side = sum(k <= mid for k in knocks)
        near = sorted((abs(f[0] - mid), f) for f in seen if sum(k <= f[0] for k in knocks) == side) or [(abs(f[0] - mid), f) for f in seen]
        near = [x for x in near if x[0] <= max(near[0][0], (r[1] - r[0]) / 2) + NEAR_S][:max(FEW * 2, r[5])]
        r[2:5] = [_weighted([(f[i], 1 / (1 + d / 12)) for d, f in near]) for i in (1, 2, 3)]

    if target is None and kind == "even":      # as little zoom as possible: everything gets as close as the closest stretch
        long = [r for r in sure if r[1] - r[0] >= 2.0] or sure
        size = max(r[4] for r in long) / full_w
        at_rest = [r for r in long if r[4] / full_w > size * 0.9]
        target = (size, 0.5, median((r[3] - (clip.height - full_h) / 2) / full_h for r in at_rest))
    size, tx, ty = target or PRESETS[kind]
    # Equally big everywhere matters more than that big: what was filmed from far away sets the limit
    # (unless it's only a moment).
    far, rare = 0.0, RARE * sum(r[1] - r[0] for r in sure)
    for r in sorted(sure, key=lambda r: r[4]):
        far += r[1] - r[0]
        if far > rare:
            size = min(size, r[4] / full_w * MAX_ZOOM)
            break

    steps: list[FrameStep] = []
    for a, b, fx, fy, fw, _ in rows:
        cw = min(full_w, max(full_w / MAX_ZOOM, fw / size))
        ch = cw / ASPECT
        x, y = min(max(0.0, fx - tx * cw), clip.width - cw), min(max(0.0, fy - ty * ch), clip.height - ch)
        box = [x / clip.width, y / clip.height, cw / clip.width, ch / clip.height]
        face = [fx / clip.width, fy / clip.height, fw / clip.width, fw / clip.height]
        if steps:
            p = steps[-1].box         # too small a difference to be worth a jump
            if abs(p[2] / box[2] - 1) < 0.05 and abs(p[0] - box[0]) < 0.03 * box[2] and abs(p[1] - box[1]) < 0.03 * box[3]:
                steps[-1].end = b
                continue
        steps.append(FrameStep(start=a, end=b, box=[round(v, 5) for v in box], face=[round(v, 5) for v in face]))
    closest = max(1.0, *(full_w / clip.width / s.box[2] for s in steps))
    return Framing(kind=kind, steps=steps, closest=round(closest, 2))
