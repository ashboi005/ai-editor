"""Camera moves: zooming the finished picture of a piece towards a point.

The point (fx, fy, fractions of the picture) keeps its place on screen while everything around
it grows, so the window never leaves the picture and a face stays where it was.

Styles: smooth = glides in over about half a second, holds, glides back out; impact = fast punch-in
with a tiny overshoot, eases back at the end; slow_in / slow_out = steady push over the whole
stretch; cut = instant, held. Smooth zooms right after each other glide from one to the next.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from statistics import median

from editor.models import ZOOM_STYLES, Clip, Role, Segment

MAX_ZOOM = 4.0
SPLIT_TOP = 0.55     # share of the frame the screen gets in "split"
PUNCH_S, BACK_S = 0.24, 0.22
GLIDE_IN_S, GLIDE_OUT_S = 0.5, 0.45
OVERSHOOT = 1.3


@dataclass
class Zoom:
    z: float
    style: str
    fx: float
    fy: float
    frames: int      # length of the whole move
    first: int = 0   # frame of the move at which this piece starts (the move continues over cuts)
    begin: float = 1.0   # smooth: zoom factor it starts from (the zoom right before it)
    stay: bool = False   # smooth: don't glide out, another zoom follows directly

    def _glide(self, fps: int) -> tuple[float, float]:
        """Frames spent gliding in and out; short zooms keep some time at the top."""
        return max(1.0, min(GLIDE_IN_S * fps, 0.45 * self.frames)), max(1.0, min(GLIDE_OUT_S * fps, 0.4 * self.frames))

    def level(self, n: int, fps: int) -> float:
        """Zoom factor at frame n of the move."""
        n = max(0, min(self.frames - 1, n))
        if self.style == "smooth":
            i, o = self._glide(fps)
            a = min(1.0, (n + 1) / i)
            up = self.begin + (self.z - self.begin) * a * a * (3 - 2 * a)
            b = 0.0 if self.stay else max(0.0, (n - (self.frames - 1 - o)) / o)
            return up + (1 - up) * b * b * (3 - 2 * b)
        if self.style == "impact":
            e = min(1.0, (n + 1) / (PUNCH_S * fps)) - 1
            k = 1 + (OVERSHOOT + 1) * e ** 3 + OVERSHOOT * e ** 2
            if self.frames >= 0.9 * fps:
                b = max(0.0, (n - (self.frames - 1 - BACK_S * fps)) / (BACK_S * fps))
                k *= 1 - b * b * (3 - 2 * b)
        elif self.style in ("slow_in", "slow_out"):
            k = n / max(1, self.frames - 1)
            k = k if self.style == "slow_in" else 1 - k
        else:
            k = 1.0
        return 1 + (self.z - 1) * k

    def _expr(self, fps: int) -> str:
        """level() as an ffmpeg expression of the piece's output frame number."""
        n, last = f"min(on-1+{self.first},{self.frames - 1})", self.frames - 1   # `on` counts from 1
        if self.style == "smooth":
            i, o = self._glide(fps)
            a = f"min(1,({n}+1)/{i:.4f})"
            up = f"({self.begin:.4f}+{self.z - self.begin:.4f}*{a}*{a}*(3-2*{a}))"
            if self.stay:
                return up
            b = f"max(0,({n}-{last - o:.4f})/{o:.4f})"
            return f"({up}+(1-{up})*{b}*{b}*(3-2*{b}))"
        if self.style == "impact":
            e = f"(min(1,({n}+1)/{PUNCH_S * fps:.4f})-1)"
            k = f"(1+{OVERSHOOT + 1:.4f}*pow({e},3)+{OVERSHOOT:.4f}*pow({e},2))"
            if self.frames >= 0.9 * fps:
                b = f"max(0,({n}-{last - BACK_S * fps:.4f})/{BACK_S * fps:.4f})"
                k += f"*(1-{b}*{b}*(3-2*{b}))"
        else:
            k = f"({n}/{max(1, last)})"
            k = k if self.style == "slow_in" else f"(1-{k})"
        return f"(1+{self.z - 1:.4f}*{k})"

    def filters(self, w: int, h: int, fps: int) -> str:
        """Filter chain for a w x h picture."""
        if self.style == "cut":
            cw, ch = round(w / self.z / 2) * 2, round(h / self.z / 2) * 2
            return f"crop={cw}:{ch}:{round((w - cw) * self.fx)}:{round((h - ch) * self.fy)},scale={w}:{h}:flags=lanczos"
        # perspective interpolates between pixels, so slow moves don't jitter like crop/scale would.
        z = self._expr(fps)
        x0, y0 = f"{self.fx:.4f}*W*(1-1/{z})", f"{self.fy:.4f}*H*(1-1/{z})"
        x1, y1 = f"{x0}+W/{z}", f"{y0}+H/{z}"
        return (f"perspective=x0='{x0}':y0='{y0}':x1='{x1}':y1='{y0}':x2='{x0}':y2='{y1}':x3='{x1}':y3='{y1}'"
                ":interpolation=cubic:sense=source:eval=frame")

    def box(self, b: tuple[float, float, float, float], W: int, H: int) -> tuple[float, float, float, float]:
        """Where a box of the unzoomed picture ends up at full zoom."""
        def x(v: float) -> float:
            return self.fx * W + (v - self.fx * W) * self.z

        def y(v: float) -> float:
            return self.fy * H + (v - self.fy * H) * self.z
        return x(b[0]), y(b[1]), x(b[2]), y(b[3])


def parse_focus(text: str) -> list[float] | None:
    """"face"/"" -> None (follow the face), "center", "top left", "0.7,0.3" -> [x, y]. Raises ValueError."""
    t = (text or "").strip().lower().replace("-", " ").replace("_", " ")
    if t in ("", "face", "auto", "me", "speaker"):
        return None
    if "," in t:
        x, y = (float(v.strip().rstrip("%")) for v in t.split(",", 1))
        if max(x, y) > 1:
            x, y = x / 100, y / 100
        return [round(max(0.0, min(1.0, v)), 3) for v in (x, y)]
    words = set(t.split())
    if not words or not words <= {"top", "bottom", "left", "right", "center", "centre", "middle", "corner"}:
        raise ValueError(f"unknown zoom target '{text}'")
    return [0.0 if "left" in words else 1.0 if "right" in words else 0.5,
            0.0 if "top" in words else 1.0 if "bottom" in words else 0.5]


def aim(at: list[float], z: float, pic: tuple[int, int] | None, W: int, H: int) -> tuple[float, float]:
    """The fixed point that puts `at` in the middle at zoom z (or as close as the edges allow).
    `at` is measured on the picture itself: `pic` is its size when it's letterboxed over blur."""
    out = []
    k = min(W / pic[0], H / pic[1]) if pic else 0
    for v, size, side in ((at[0], pic[0] if pic else 0, W), (at[1], pic[1] if pic else 0, H)):
        if pic:
            v = 0.5 + (v - 0.5) * size * k / side
        out.append(max(0.0, min(1.0, (v - 0.5 / z) / (1 - 1 / z))))
    return out[0], out[1]


def focus(job, seg: Segment, pieces, clips: dict[str, Clip], W: int, H: int) -> tuple[float, float]:
    """The point to zoom towards: the one asked for, else the speaker's face, else the middle."""
    if seg.zoom_at:
        first = next((p for p in pieces if p.seg is not None and p.seg.id == seg.id), None)
        shown = clips.get(seg.media) if seg.layout != "face" else clips[first.clip] if first else None
        if seg.layout == "face" and first is not None and first.view is not None:     # inside the part that's shown
            (x, y, w, h), mode = first.view.crop(shown, W, H, W)
            at = [(seg.zoom_at[0] * shown.width - x) / w, (seg.zoom_at[1] * shown.height - y) / h]
            return aim(at, min(MAX_ZOOM, seg.zoom), (w, h) if mode == "fitblur" else None, W, H)
        bars = shown is not None and shown.width > 0 and (
            shown.frame != "fill" if seg.layout == "face"
            else seg.layout != "cutaway" or shown.role == Role.still or shown.landscape)
        box_h = H * SPLIT_TOP if seg.layout == "split" else H
        return aim(seg.zoom_at, min(MAX_ZOOM, seg.zoom), (shown.width, shown.height) if bars else None, W, box_h)
    if seg.layout != "face":
        return 0.5, 0.5
    from editor import faces
    pts = []
    for p in pieces:
        if p.seg is None or p.seg.id != seg.id:
            continue
        clip = clips[p.clip]
        if p.view is not None:
            x, y = p.view.face[:2] if p.view.face else (p.view.box[0] + p.view.box[2] / 2, p.view.box[1] + p.view.box[3] / 2)
            x, y = faces.to_output((x, y, x, y), clip, 1.0, W, H, p.view)[:2]
            pts.append((x / W, y / H))
            continue
        for t, b in faces.track(job, clip):
            if p.src_start - 0.5 <= t <= p.src_end + 0.5:
                x0, y0, x1, y1 = faces.to_output(b, clip, 1.0, W, H)
                pts.append(((x0 + x1) / 2 / W, (y0 + y1) / 2 / H))
    if not pts:
        return 0.5, 0.5
    return tuple(max(0.0, min(1.0, median(v))) for v in zip(*pts))


def for_segment(job, seg: Segment | None, pieces, clips: dict[str, Clip], W: int, H: int, fps: int) -> Zoom | None:
    if seg is None or seg.zoom <= 1.001:
        return None
    mine = [p for p in pieces if p.seg is not None and p.seg.id == seg.id]
    if not mine:
        return None
    style = seg.zoom_style if seg.zoom_style in ZOOM_STYLES else "smooth"
    chain = _chain(seg, pieces) if style == "smooth" else [seg]
    at = chain.index(seg)
    # One shared target for the whole chain, or the picture would jump where one zoom hands over.
    same = [replace(p, seg=seg) if p.seg in chain else p for p in pieces] if len(chain) > 1 else pieces
    fx, fy = focus(job, seg, same, clips, W, H)
    return Zoom(z=min(MAX_ZOOM, seg.zoom), style=style, fx=fx, fy=fy,
                frames=max(1, round((mine[-1].out_end - mine[0].seg_out_start) * fps)),
                begin=min(MAX_ZOOM, chain[at - 1].zoom) if at else 1.0, stay=at < len(chain) - 1)


def _chain(seg: Segment, pieces) -> list[Segment]:
    """seg and the smooth zooms on the speaker that touch it without a gap, in order."""
    def joins(s: Segment | None) -> bool:
        return (s is not None and s.zoom > 1.001 and s.zoom_style == "smooth" and s.layout == "face"
                and s.zoom_at == seg.zoom_at)
    if not joins(seg):
        return [seg]
    runs: list[list[Segment]] = [[]]
    for p in pieces:
        if not joins(p.seg):
            runs.append([])
        elif not runs[-1] or runs[-1][-1].id != p.seg.id:
            runs[-1].append(p.seg)
    return next((r for r in runs if any(s.id == seg.id for s in r)), [seg])


def closeup(clip: Clip, layout: str, W: int, H: int) -> tuple[float, list[float]] | None:
    """How far to zoom into something to read so that its headline or number fills the width, and where."""
    if not (clip.reads and clip.key and layout in ("cutaway", "split") and clip.width and clip.height):
        return None
    x, y, w, h = clip.key
    area = H * SPLIT_TOP if layout == "split" else H
    k = min(W / clip.width, area / clip.height)
    z = min(2.2, 0.92 * W / max(1.0, w * clip.width * k), 0.6 * area / max(1.0, h * clip.height * k))
    return (round(z, 2), [round(x + w / 2, 4), round(y + h / 2, 4)]) if z >= 1.12 else None


def legible(clip: Clip, layout: str, W: int, H: int) -> str:
    """The layout, or full screen if a tall page would shrink in the half above the speaker."""
    small = layout == "split" and clip.reads and clip.width / max(1, clip.height) < W / (H * SPLIT_TOP)
    return "cutaway" if small else layout
