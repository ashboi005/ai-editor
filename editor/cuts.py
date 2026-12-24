"""Hand-made cuts on the timeline.

Which words are cut decides the video (clean.kept_ranges). Dragging an edge, splitting off a bit or
bringing a pause back can't be said in words, so those are kept as `Trim`s: the difference between
what the words alone would give and what the user made. Later edits elsewhere leave them alone.

Everything here is in whole frames of the source clip: sorted, non-overlapping (start, end) pairs.
"""

from __future__ import annotations

from editor.models import Range, Trim, Word

Spans = list[tuple[int, int]]

SLIVER = 8      # frames: a leftover this short next to a hand cut, without a word in it, goes too
CRACK = 2       # frames: a gap this short next to something brought back is closed


def union(a: Spans, b: Spans) -> Spans:
    out: list[list[int]] = []
    for s, e in sorted([*a, *b]):
        if e <= s:
            continue
        if out and s <= out[-1][1]:
            out[-1][1] = max(out[-1][1], e)
        else:
            out.append([s, e])
    return [(s, e) for s, e in out]


def subtract(a: Spans, b: Spans) -> Spans:
    out = union(a, [])
    for s, e in b:
        if e > s:
            out = [p for x, y in out for p in ((x, min(y, s)), (max(x, e), y)) if p[1] > p[0]]
    return out


def of_clip(items: list, clip: str, fps: int) -> Spans:
    return union([(round(r.start * fps), round(r.end * fps)) for r in items if r.clip == clip], [])


def _tidy(spans: Spans, keep: Spans, drop: Spans, words: list[Word], fps: int) -> Spans:
    edges = {x for d in drop for x in d}
    mids = [(w.start + w.end) / 2 * fps for w in words if not w.cut]
    spans = [(s, e) for s, e in spans if e - s >= SLIVER or not (s in edges or e in edges)
             or any(s <= m < e for m in mids)]
    near = {x for k in keep for x in k}
    cracks = [(a[1], b[0]) for a, b in zip(spans, spans[1:]) if b[0] - a[1] <= CRACK and (a[1] in near or b[0] in near)]
    return union(spans, cracks)


def change(now: Spans, span: tuple[int, int], keep: bool, words: list[Word], fps: int) -> Spans:
    """The clip's kept spans after bringing `span` back or taking it out."""
    if keep:
        return _tidy(union(now, [span]), [span], [], words, fps)
    # Slivers are judged with the words as they will be: one mostly gone doesn't hold a leftover.
    left = subtract(now, [span])
    stay = [w for w in words if not w.cut and share(w, left, fps) >= 0.5]
    return _tidy(left, [], [span], stay, fps)


def share(w: Word, spans: Spans, fps: int) -> float:
    """How much of a word is inside the spans (0-1)."""
    a, b = w.start * fps, max(w.end * fps, w.start * fps + 1)
    return sum(max(0.0, min(b, e) - max(a, s)) for s, e in spans) / (b - a)


def difference(clip: str, auto: Spans, wanted: Spans, fps: int) -> list[Trim]:
    """The trims that turn `auto` into `wanted`."""
    return [Trim(clip=clip, start=s / fps, end=e / fps, keep=keep)
            for keep, spans in ((True, subtract(wanted, auto)), (False, subtract(auto, wanted))) for s, e in spans]


def apply(ranges: list[Range], trims: list[Trim], words: list[Word], fps: int) -> list[Range]:
    """Kept ranges with the hand-made trims on top."""
    if not trims:
        return ranges
    out = []
    for clip in dict.fromkeys(w.clip for w in words):
        mine = [w for w in words if w.clip == clip]
        keep = of_clip([t for t in trims if t.keep], clip, fps)
        drop = of_clip([t for t in trims if not t.keep], clip, fps)
        spans = subtract(union(of_clip(ranges, clip, fps), keep), drop)
        out += [Range(clip=clip, start=s / fps, end=e / fps) for s, e in _tidy(spans, keep, drop, mine, fps)]
    return out


def forget(trims: list[Trim], words: list[Word], cut: set[int], restored: set[int], fps: int) -> list[Trim]:
    """The user (or the AI) just decided about these words, which overrules older trims on them.
    `words` already have their new state."""
    out = list(trims)
    for clip in {w.clip for w in words if w.id in cut or w.id in restored}:
        mine = [w for w in words if w.clip == clip]
        keep = of_clip([t for t in out if t.keep], clip, fps)
        drop = of_clip([t for t in out if not t.keep], clip, fps)
        for i, w in enumerate(mine):
            before = next((x.end for x in reversed(mine[:i]) if not x.cut), 0.0)
            after = next((x.start for x in mine[i + 1:] if not x.cut), 1e6)
            if w.id in cut:           # with the pauses around it
                keep = subtract(keep, [(round(before * fps), round(after * fps))])
            elif w.id in restored:
                drop = subtract(drop, [(round(max(before, w.start - 0.2) * fps), round(min(after, w.end + 0.2) * fps))])
        out = [t for t in out if t.clip != clip] + [
            Trim(clip=clip, start=s / fps, end=e / fps, keep=k) for k, spans in ((True, keep), (False, drop)) for s, e in spans]
    return out
