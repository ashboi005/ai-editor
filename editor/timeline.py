"""Map source-clip times onto the output timeline built from kept ranges."""

from __future__ import annotations

from dataclasses import dataclass

from editor.models import Range, Word


@dataclass
class Placed:
    word: Word
    start: float  # output timeline
    end: float


def offsets(ranges: list[Range]) -> list[float]:
    out, t = [], 0.0
    for r in ranges:
        out.append(t)
        t += r.duration
    return out


def total(ranges: list[Range]) -> float:
    return sum(r.duration for r in ranges)


def place_words(words: list[Word], ranges: list[Range]) -> list[Placed]:
    """Output-time position of every kept word that falls inside a kept range."""
    offs = offsets(ranges)
    placed: list[Placed] = []
    for w in words:
        if w.cut:
            continue
        mid = (w.start + w.end) / 2
        for r, off in zip(ranges, offs):
            if r.clip == w.clip and r.start <= mid <= r.end:
                s = off + max(w.start, r.start) - r.start
                e = off + min(w.end, r.end) - r.start
                placed.append(Placed(w, s, max(e, s + 0.05)))
                break
    placed.sort(key=lambda p: p.start)
    return placed
