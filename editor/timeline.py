"""Map source-clip times onto the output timeline built from kept ranges.

All layout math is done in whole frames, so pieces always line up exactly and audio and
video segments have identical lengths.
"""

from __future__ import annotations

from dataclasses import dataclass

from editor.models import Overlay, Range, Segment, Word


@dataclass
class Placed:
    word: Word
    start: float  # output timeline
    end: float


@dataclass
class Piece:
    """A stretch of output where one talk range and one layout apply."""

    clip: str            # talk clip supplying audio (and video for face/split/bubble)
    src_start: float     # talk source time
    src_end: float
    out_start: float     # output time
    out_end: float
    seg: Segment | None  # None = default face layout
    seg_out_start: float = 0.0  # output time the segment starts (for unsynced b-roll offsets)
    view: object | None = None  # people.View: the part of the talk clip shown (None = all of it)

    @property
    def duration(self) -> float:
        return self.out_end - self.out_start


def offsets(ranges: list[Range]) -> list[float]:
    out, t = [], 0.0
    for r in ranges:
        out.append(t)
        t += r.duration
    return out


def total(ranges: list[Range]) -> float:
    return sum(r.duration for r in ranges)


def place_words(words: list[Word], ranges: list[Range]) -> list[Placed]:
    """Output-time position of every kept word: in the kept range it overlaps most, or the
    closest one if its timing falls in a pause that was cut (within a second)."""
    offs = offsets(ranges)
    placed: list[Placed] = []
    for w in words:
        if w.cut:
            continue
        best, best_score = None, -1.0
        for r, off in zip(ranges, offs):
            if r.clip != w.clip:
                continue
            score = min(w.end, r.end) - max(w.start, r.start)   # overlap; negative = distance
            if score > best_score:
                best, best_score = (r, off), score
        if best is None:
            continue
        r, off = best
        dur = r.end - r.start
        s = min(max(w.start - r.start, 0.0), max(0.0, dur - 0.05))
        e = min(max(w.end - r.start, s + 0.05), max(dur, s + 0.05))
        placed.append(Placed(w, off + s, off + e))
    placed.sort(key=lambda p: (p.start, p.word.id))
    return placed


def _bounds(placed: list[Placed], length: float) -> dict[int, tuple[float, float]]:
    """For each placed word, the span it 'owns': from the midpoint of the pause before it
    to the midpoint of the pause after it. Layout changes happen inside pauses this way."""
    out = {}
    for i, p in enumerate(placed):
        lo = 0.0 if i == 0 else (placed[i - 1].end + p.start) / 2
        hi = length if i == len(placed) - 1 else (p.end + placed[i + 1].start) / 2
        out[p.word.id] = (lo, hi)
    return out


def word_span(placed: list[Placed], length: float, first: int, last: int) -> tuple[float, float] | None:
    """Output span covering kept words with ids in [first, last], or None if all are cut."""
    b = _bounds(placed, length)
    ids = [p.word.id for p in placed if first <= p.word.id <= last]
    if not ids:
        return None
    return b[ids[0]][0], b[ids[-1]][1]


def segment_spans(segments: list[Segment], placed: list[Placed], length: float,
                  fps: int) -> list[tuple[Segment, int, int]]:
    """(segment, start_frame, end_frame) for active, non-overlapping segments, in time order."""
    spans = []
    for s in segments:
        span = word_span(placed, length, s.from_word, s.to_word)
        if span is None:
            continue
        a, b = round(span[0] * fps), round(span[1] * fps)
        if b > a:
            spans.append((s, a, b))
    spans.sort(key=lambda x: x[1])
    out, last_end = [], 0
    for s, a, b in spans:
        if a < last_end:          # overlaps the previous one: trim, or drop if nothing is left
            a = last_end
        if b > a:
            out.append((s, a, b))
            last_end = b
    return out


def pieces(ranges: list[Range], segments: list[Segment], placed: list[Placed],
           fps: int, shots: list = ()) -> list[Piece]:
    """Split the timeline wherever a range or a segment starts or ends, or the view changes
    (shots: people.views())."""
    frames = [round(r.duration * fps) for r in ranges]
    length_f = sum(frames)
    spans = segment_spans(segments, placed, length_f / fps, fps)

    # Every frame index where something changes.
    cuts = {0, length_f}
    acc = 0
    for f in frames:
        acc += f
        cuts.add(acc)
    for _, a, b in spans:
        cuts.update((a, b))
    for s in shots:
        cuts.update((s.start, s.end))
    cuts = sorted(c for c in cuts if 0 <= c <= length_f)

    starts, acc = [], 0
    for f in frames:
        starts.append(acc)
        acc += f

    out: list[Piece] = []
    for a, b in zip(cuts, cuts[1:]):
        if b <= a:
            continue
        ri = max(i for i, s in enumerate(starts) if s <= a and frames[i] > 0)
        r = ranges[ri]
        seg, seg_start = None, 0
        for s, sa, sb in spans:
            if sa <= a < sb:
                seg, seg_start = s, sa
                break
        out.append(Piece(
            clip=r.clip,
            src_start=r.start + (a - starts[ri]) / fps,
            src_end=r.start + (b - starts[ri]) / fps,
            out_start=a / fps,
            out_end=b / fps,
            seg=seg,
            seg_out_start=seg_start / fps,
            view=next((s.view for s in shots if s.start <= a < s.end), None),
        ))
    return out


def overlay_window(ov: Overlay, placed: list[Placed], length: float,
                   min_s: float = 1.2) -> tuple[float, float] | None:
    """When an overlay is on screen (output seconds)."""
    kept = [p for p in placed if ov.at_word <= p.word.id <= ov.until_word]
    if not kept:
        return None
    a, b = kept[0].start, kept[-1].end
    if b - a < min_s:
        b = min(length, a + min_s)
    if b - a > ov.max_s:
        b = a + ov.max_s
    return (a, b) if b > a else None
