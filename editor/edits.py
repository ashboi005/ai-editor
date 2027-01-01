"""Edits to a job's state, shared by the web UI, the AI edit box and the CLI.

Every edit: take an undo snapshot -> change words/clips/plan -> rebuild the plan.
Nothing here renders: the user makes as many changes as they like, then asks for a new preview.
"""

from __future__ import annotations

import re
from pathlib import Path

from typing import Callable

from rapidfuzz import fuzz

from editor import assets, cuts, dereverb, fonts, history, people, picker, reframe, sfx, transcribe
from editor import brief as briefs
from editor import music as music_mod
from editor.clean import norm
from editor.config import settings
from editor.job import Job
from editor.models import CAPTION_OUTLINES, CAPTION_PLACES, CAPTION_SIZES, CAPTION_STYLES, LAYOUTS, PACES, ZOOM_STYLES, Asset, Clip, EditPlan, Music, Overlay, Range, Role, Segment, Sound, Split, Word
from editor.pipeline import latest_output, load_assets, looks, plan_from_words, ranges_from_words
from editor.timeline import place_words, total
from editor import zoom as zooming
from editor.zoom import MAX_ZOOM, parse_focus

FRAMES = {"fill", "fitblur", "speaker"}
OVERLAY_KINDS = {"logo", "photo", "image"}
POSITIONS = {"top", "center"}


class EditError(ValueError):
    pass


def _load(job: Job) -> tuple[list[Clip], list[Word]]:
    if not job.has("words.json"):
        raise EditError("This job hasn't finished processing yet.")
    return job.load("clips.json", list[Clip]), job.load("words.json", list[Word])


def forget_trims(job: Job, words: list[Word], cut: set[int], restored: set[int]) -> None:
    """Words were just cut or restored: older hand-made trims on them no longer count."""
    plan = job.load("plan.json", EditPlan) if job.has("plan.json") else None
    if plan is not None and plan.trims and (cut or restored):
        plan.trims = cuts.forget(plan.trims, words, cut, restored, settings().video.fps)
        job.save("plan.json", plan)


def edit_words(job: Job, *, cut: list[int] = (), restore: list[int] = (),
               display: dict[int, str] | None = None, label: str = "Edit words") -> EditPlan:
    with job.lock:
        clips, words = _load(job)
        by_id = {w.id: w for w in words}
        history.snapshot(job, label)
        for wid in cut:
            if wid in by_id:
                by_id[wid].cut, by_id[wid].reason = True, "manual"
        for wid in restore:
            if wid in by_id:
                by_id[wid].cut, by_id[wid].reason = False, None
        for wid, text in (display or {}).items():
            w = by_id.get(int(wid))
            if w is not None:
                text = str(text).strip()
                # Empty text resets the caption to what was transcribed.
                w.display = text or None
        forget_trims(job, words, set(cut), set(restore))
        job.save("words.json", words)
        return plan_from_words(job, clips, words)


SHAKY = 0.6          # the transcriber was guessing when it was less sure than this


def shaky(ws: list[Word]) -> bool:
    """A line whose words were mostly guessed, or at least too many of them."""
    return len(ws) > 2 and sum(w.conf < SHAKY for w in ws) >= max(2, 0.2 * len(ws))


def lines_of(words: list[Word], ids) -> list[list[Word]]:
    """These words as stretches of one person talking without a longer break."""
    out: list[list[Word]] = []
    for w in sorted((w for w in words if w.id in set(ids)), key=lambda w: w.id):
        last = out[-1][-1] if out else None
        if last and last.clip == w.clip and last.who == w.who and w.start - last.end < 1.0 and w.end - out[-1][0].start < 12:
            out[-1].append(w)
        else:
            out.append([w])
    return out


def listen(job: Job, ids: list[int]) -> list[dict]:
    """Hear these words again, line by line: [{"ids", "text", "guesses"}], for recaption()."""
    clips, words = _load(job)
    by_id = {c.id: c for c in clips}
    out = []
    for line in lines_of(words, ids)[:6]:
        around = [w for w in words if w.clip == line[0].clip]
        before = " ".join(w.shown for w in around if w.id < line[0].id)[-300:]
        after = " ".join(w.shown for w in around if w.id > line[-1].id)[:200]
        try:
            said, guesses = transcribe.listen_closely(job, by_id[line[0].clip], line[0].start, line[-1].end, before, after)
        except (transcribe.TranscribeError, RuntimeError) as e:
            raise EditError(str(e))
        out.append({"ids": [w.id for w in line], "text": said, "guesses": guesses})
    if not out:
        raise EditError("Select the words first.")
    return out


def recaption(job: Job, heard: list[dict], label: str = "Listen again") -> list[str]:
    """Captions as they were heard this time, on the words that are there. What stayed unclear gets
    no caption, and is reported, rather than a wrong one."""
    notes = []
    with job.lock:
        clips, words = _load(job)
        by_id = {w.id: w for w in words}
        history.snapshot(job, label)
        for h in heard:
            line = [by_id[i] for i in h["ids"] if i in by_id]
            new = h["text"]
            if not line or not any(new):
                notes.append("I couldn't make out what's said there" + (f": maybe “{'” or “'.join(dict.fromkeys(h['guesses']))}”." if h["guesses"] else "."))
                continue
            slots: list[list[str]] = [[] for _ in line]
            # Words that are the same stay in their place, the ones between spread out evenly.
            marks = [(-1, -1), *((i, j) for i, j in transcribe.pairs([w.text for w in line], new, lambda x, y: fuzz.ratio(norm(x), norm(y)) if y else 0, 85)
                                 if i is not None and j is not None), (len(line), len(new))]
            for (i0, j0), (i1, j1) in zip(marks, marks[1:]):
                room, extra = i1 - i0 - 1, new[j0 + 1:j1]
                for k, t in enumerate(extra):
                    at = i0 + 1 + (k * room // max(room, len(extra)) if room else -1)
                    slots[max(0, min(len(line) - 1, at))].append(t)
                if i1 < len(line):
                    slots[i1].append(new[j1])
            for w, ts in zip(line, slots):
                text = " ".join(t for k, t in enumerate(ts) if t and (k == 0 or t != ts[k - 1]))
                w.display = None if text == w.text else text
            if h["guesses"]:
                notes.append(f"Part of that line is too unclear, so it has no caption. It sounds like “{'” or “'.join(dict.fromkeys(h['guesses']))}”: type in what's right.")
        job.save("words.json", words)
        plan_from_words(job, clips, words)
    return notes


def set_frame(job: Job, clip_id: str, frame: str, label: str | None = None) -> EditPlan:
    if frame not in FRAMES:
        raise EditError(f"Unknown frame '{frame}' (use fill, fitblur or speaker)")
    with job.lock:
        clips, words = _load(job)
        clip = next((c for c in clips if c.id == clip_id), None)
        if clip is None:
            raise EditError(f"No clip {clip_id}")
        if frame == "speaker" and not job.has("people.json"):
            raise EditError("Nobody was looked for in this video yet. Press \"Find people\" first.")
        history.snapshot(job, label or f"Frame {clip_id} -> {frame}")
        clip.frame = frame
        job.save("clips.json", clips)
        return plan_from_words(job, clips, words)


def edit_plan(job: Job, label: str, fn: Callable[[EditPlan], None]) -> EditPlan:
    """Change plan.json as one undo step. fn validates and mutates the plan; if it raises,
    nothing is saved and no undo step is left behind."""
    with job.lock:
        if not job.has("plan.json"):
            raise EditError("This job hasn't finished processing yet.")
        plan = job.load("plan.json", EditPlan)
        fn(plan)
        history.snapshot(job, label)
        plan.version += 1
        job.save("plan.json", plan)
        return plan


def set_look(job: Job, *, style: str | None = None, color: str | None = None, size: str | None = None,
             place: str | None = None, font: str | None = None, weight: int | None = None, outline: str | None = None,
             caps: bool | None = None, label: str = "Caption style") -> EditPlan:
    if style is not None and style not in CAPTION_STYLES:
        raise EditError(f"Unknown caption style '{style}' (use {', '.join(CAPTION_STYLES)})")
    if color is not None and not re.fullmatch(r"#[0-9A-Fa-f]{6}", color):
        raise EditError("Caption colour must look like #FFE100.")
    if size is not None and size not in CAPTION_SIZES:
        raise EditError(f"Unknown caption size '{size}' (use {', '.join(CAPTION_SIZES)})")
    if font is not None and not fonts.faces(font):
        raise EditError(f"The font '{font}' isn't on this PC.")
    if weight is not None and not 100 <= weight <= 900:
        raise EditError("Letter thickness goes from 100 to 900.")
    if outline is not None and outline not in CAPTION_OUTLINES:
        raise EditError(f"Unknown outline '{outline}' (use {', '.join(CAPTION_OUTLINES)})")
    if place is not None and place not in CAPTION_PLACES:
        raise EditError("Captions can be at the top, middle or bottom, or in the usual place.")

    def fn(plan: EditPlan) -> None:
        new = plan.look.model_copy(update={k: v for k, v in (("style", style), ("color", color), ("size", size), ("font", font),
                                                                 ("weight", weight), ("outline", outline), ("caps", caps)) if v is not None})
        # Yellow marks the spoken word; where all the text gets the colour, white is the sensible start.
        if color is None and style and style != plan.look.style and new.color.upper() in ("#FFE100", "#FFFFFF"):
            new.color = "#FFFFFF" if style in ("plain", "single") else "#FFE100"
        if place is not None:
            if not plan.language:
                raise EditError("Only captions-only videos can move their captions.")
            new.place = place
        plan.look = new
    return edit_plan(job, label, fn)


def set_dry(job: Job, on: bool) -> EditPlan:
    """Use the voice with less echo, or the sound as recorded. The first time takes a few seconds per minute."""
    if on:
        try:
            dereverb.prepare(job, job.load("clips.json", list[Clip]))
        except (RuntimeError, OSError) as e:
            raise EditError(str(e))
    with job.lock:
        job.save("brief.json", briefs.load(job).model_copy(update={"reduce_echo": on}))     # a redo keeps it
        return edit_plan(job, "Less echo" if on else "Sound as recorded", lambda plan: setattr(plan, "dry", on))


def set_pace(job: Job, pace: str, label: str | None = None) -> EditPlan:
    """How much of the pauses between words stays."""
    if pace not in PACES:
        raise EditError(f"Unknown pace '{pace}' (use {', '.join(PACES)})")
    with job.lock:
        clips, words = _load(job)
        plan = job.load("plan.json", EditPlan)
        history.snapshot(job, label or f"Pace: {pace}")
        plan.pace = pace
        job.save("plan.json", plan)
        return plan_from_words(job, clips, words)


def set_hook(job: Job, text: str, label: str = "Hook text") -> EditPlan:
    def fn(plan: EditPlan) -> None:
        plan.hook_text = text.strip()[:80] or None
    return edit_plan(job, label, fn)


# ---- the timeline ---------------------------------------------------------------------
def set_span(job: Job, clip_id: str, start: float, end: float, keep: bool, label: str | None = None) -> EditPlan:
    """Bring start..end of a clip (its own time) back into the video, or take it out, to the frame.
    Words mostly inside follow along, so transcript and captions always match the video."""
    fps = settings().video.fps
    with job.lock:
        clips, words = _load(job)
        plan = job.load("plan.json", EditPlan)
        clip = next((c for c in clips if c.id == clip_id and c.role == Role.talk), None)
        if clip is None:
            raise EditError(f"No talking clip {clip_id}")
        a, b = max(0, round(start * fps)), min(int(clip.duration * fps), round(end * fps))
        if b <= a:
            raise EditError("There's nothing more of this clip there.")
        mine = [w for w in words if w.clip == clip_id]
        now = cuts.of_clip(plan.ranges, clip_id, fps)
        wanted = cuts.change(now, (a, b), keep, mine, fps)
        if wanted == now:
            raise EditError("That's already in the video." if keep else "That's already cut.")
        if not wanted and all(r.clip == clip_id for r in plan.ranges):
            raise EditError("That would remove the whole video.")
        history.snapshot(job, label or (f"Bring back {(b - a) / fps:.1f} s" if keep else f"Cut {(b - a) / fps:.1f} s"))
        for w in mine:
            if w.end * fps > a and w.start * fps < b:
                gone = cuts.share(w, wanted, fps) < 0.5
                if gone != w.cut:
                    w.cut, w.reason = gone, "manual" if gone else None
        auto = cuts.of_clip(ranges_from_words(job, clips, words, plan.pace), clip_id, fps)
        plan.trims = [t for t in plan.trims if t.clip != clip_id] + cuts.difference(clip_id, auto, wanted, fps)
        if keep:     # joined up again
            plan.splits = [s for s in plan.splits if s.clip != clip_id or not a <= round(s.t * fps) <= b]
        job.save("plan.json", plan)
        job.save("words.json", words)
        return plan_from_words(job, clips, words)


PAUSE_LEFT = 0.12      # seconds that stay next to each word


def long_word(w: Word) -> bool:
    """Much longer than it takes to say: the transcriber put a pause inside of it."""
    return w.end - w.start > max(0.9, 0.12 * len(w.text))


def tighten(job: Job, a: int, b: int, heard: dict[str, list[dict]] | None = None) -> EditPlan:
    """Take the pause between two neighbouring words (and around the first) out of the video.
    heard: a second hearing of that moment, to find where a drawn-out word really is."""
    with job.lock, history.batch(job, "Shorten a pause"):
        clips, words = _load(job)
        kept = [w for w in words if not w.cut]
        i = next((n for n, w in enumerate(kept) if w.id >= a), None)
        if i is None or i + 1 >= len(kept) or kept[i].id > b or kept[i].clip != kept[i + 1].clip:
            raise EditError("There's no pause between those words.")
        w, after = kept[i], kept[i + 1]
        before = kept[i - 1] if i and kept[i - 1].clip == w.clip else None
        if long_word(w):
            spots = [h for ws in (heard or {}).values() for h in ws if fuzz.ratio(norm(h["text"]), norm(w.text)) >= 75
                     and w.start - 0.3 <= h["start"] and h["end"] <= after.start + 0.4 and h["end"] - h["start"] < (w.end - w.start) * 0.6]
            if not spots:
                raise EditError(f"\"{w.shown}\" takes up the whole pause, and it isn't clear where in it the word is said. Trim it on the timeline.")
            at = max(spots, key=lambda h: h["start"])
            history.snapshot(job, "Shorten a pause")
            w.start, w.end = max(w.start, at["start"]), min(after.start, max(at["end"], at["start"] + 0.1))
            job.save("words.json", words)
        gaps = [(p.end + PAUSE_LEFT, q.start - PAUSE_LEFT) for p, q in ((before, w), (w, after)) if p is not None and q.start - p.end < 6]
        done = None
        for s, e in gaps:
            if e - s > 0.12:
                try:
                    done = set_span(job, w.clip, s, e, False, "Shorten a pause")
                except EditError:      # that part is already cut
                    pass
        if done is None:
            raise EditError("There's no pause to shorten there.")
        return done


def set_split(job: Job, clip_id: str, t: float, on: bool = True) -> EditPlan:
    """Split the piece playing at t (the clip's own time) in two, or join it again."""
    fps = settings().video.fps
    at = round(t * fps)

    def fn(plan: EditPlan) -> None:
        there = [s for s in plan.splits if s.clip == clip_id and round(s.t * fps) == at]
        if on:
            if there or not any(s + 2 < at < e - 2 for s, e in cuts.of_clip(plan.ranges, clip_id, fps)):
                raise EditError("There's already a cut here.")
            plan.splits = sorted([*plan.splits, Split(clip=clip_id, t=at / fps)], key=lambda s: (s.clip, s.t))
        elif not there:
            raise EditError("There's no split here.")
        else:
            plan.splits = [s for s in plan.splits if s not in there]
    return edit_plan(job, "Split" if on else "Join", fn)


def _said(words: list[Word], a: int, b: int) -> None:
    if not any(a <= w.id <= b and not w.cut for w in words):
        raise EditError("Those words aren't in the video.")


def place_segment(job: Job, seg_id: str, from_word: int, to_word: int) -> EditPlan:
    """Move or stretch a zoom or layout; it keeps its settings. What it covers now makes room."""
    a, b = sorted((int(from_word), int(to_word)))
    _said(_load(job)[1], a, b)

    def fn(plan: EditPlan) -> None:
        seg = next((s for s in plan.segments if s.id == seg_id), None)
        if seg is None:
            raise EditError(f"No layout {seg_id}")
        others = _clear_range([s for s in plan.segments if s.id != seg_id], a, b)
        for s in others:     # a neighbour that was split in two may have taken this one's id
            if s.id == seg_id:
                s.id = _next_id("s", [seg_id, *(x.id for x in others)])
        plan.segments = sorted([*others, seg.model_copy(update={"from_word": a, "to_word": b})], key=lambda s: s.from_word)
    return edit_plan(job, f"Move {seg_id}", fn)


def place_overlay(job: Job, ov_id: str, at_word: int, until_word: int) -> EditPlan:
    """Move or stretch an image card by hand: it stays up as long as asked."""
    a, b = sorted((int(at_word), int(until_word)))
    words = _load(job)[1]
    _said(words, a, b)
    here = [w.id for w in words if a <= w.id <= b and not w.cut]

    def fn(plan: EditPlan) -> None:
        ov = _overlay(plan, ov_id)
        if any(o.id != ov_id and any(o.at_word <= i <= o.until_word for i in here) for o in plan.overlays):
            raise EditError("Another image is already there. Move or remove that one first.")
        ov.at_word, ov.until_word, ov.max_s = a, b, 600.0
        plan.overlays.sort(key=lambda o: o.at_word)
    return edit_plan(job, f"Move image {ov_id}", fn)


# ---- layouts -------------------------------------------------------------------------
def _next_id(prefix: str, ids: list[str]) -> str:
    n = max((int(i[len(prefix):]) for i in ids if i[len(prefix):].isdigit()), default=0) + 1
    return f"{prefix}{n}"


def _clear_range(segs: list[Segment], a: int, b: int) -> list[Segment]:
    """Remove words a..b from existing segments (trimming or splitting them)."""
    out: list[Segment] = []
    for s in segs:
        if s.to_word < a or s.from_word > b:
            out.append(s)
            continue
        if s.from_word < a:
            out.append(s.model_copy(update={"to_word": a - 1}))
        if s.to_word > b:
            ids = [x.id for x in segs + out]
            out.append(s.model_copy(update={"from_word": b + 1, "id": _next_id("s", ids)}))
    return out


def span_of(plan: EditPlan, words: list[Word], a: int, b: int) -> float:
    """How long words a..b take in the edit."""
    said = [p for p in place_words(words, plan.ranges) if a <= p.word.id <= b]
    return said[-1].end - said[0].start if said else 0.0


def long_enough(plan: EditPlan, words: list[Word], a: int, b: int, want: float = 2.6, but: str = "") -> int:
    """The last word to show something on so that there's time to read it: b, or a later one if nothing else is there."""
    taken = [(s.from_word, s.to_word) for s in plan.segments if s.media] + [(o.at_word, o.until_word) for o in plan.overlays if o.id != but]
    said = [p for p in place_words(words, plan.ranges) if p.word.id >= a]
    for p in said:
        if p.word.id > b:
            if any(x <= p.word.id <= y for x, y in taken):
                break
            b = p.word.id
        if p.word.id >= b and p.end - said[0].start >= want:
            break
    return b


def set_layout(job: Job, from_word: int, to_word: int, layout: str, media: str | None = None,
               zoom: float = 1.0, media_start: float = 0.0, synced: bool | None = None,
               label: str | None = None, closeup: bool = False) -> EditPlan:
    """Apply a layout to words from_word..to_word. layout "face" with zoom 1.0 resets that span."""
    if layout not in LAYOUTS:
        raise EditError(f"Unknown layout '{layout}' (use {', '.join(LAYOUTS)})")
    a, b = sorted((int(from_word), int(to_word)))
    clips, words = _load(job)
    if not any(a <= w.id <= b for w in words):
        raise EditError("Those words don't exist.")
    if layout != "face":
        clip = next((c for c in clips if c.id == media), None)
        if clip is None or clip.role == Role.talk:
            raise EditError("Pick a screenshot or screen recording to show for this layout.")
        if synced is None:
            synced = clip.sync_to is not None  # recorded together: follow the talking clip
    zoom = max(1.0, min(1.4, float(zoom or 1.0)))

    def fn(plan: EditPlan) -> None:
        nonlocal media_start
        if layout != "face":
            media_start = clip.start_for(media_start, span_of(plan, words, a, b))
        segs = _clear_range(plan.segments, a, b)
        if layout != "face" or zoom > 1.0:
            segs.append(Segment(id=_next_id("s", [s.id for s in segs]), from_word=a, to_word=b,
                                layout=layout, media=media if layout != "face" else None, zoom=zoom,
                                media_start=max(0.0, float(media_start or 0)), synced=bool(synced)))
            v = settings().video
            if closeup and layout != "face" and zoom == 1.0 and (near := zooming.closeup(clip, layout, v.width, v.height)):
                segs[-1].zoom, segs[-1].zoom_at = near
        plan.segments = sorted(segs, key=lambda s: s.from_word)
    what = layout if layout != "face" or zoom == 1.0 else f"zoom {zoom:.2f}"
    return edit_plan(job, label or f"Layout {what} on words {a}-{b}", fn)


def change_range(plan: EditPlan, words: list[Word], a: int, b: int, change: dict) -> None:
    """Change only these properties of what's on screen during words a..b; everything else there,
    and everything around it, stays as it is."""
    start = {p.word.id: p.start for p in place_words(words, plan.ranges)}

    def began(first: int, last: int) -> float | None:
        return next((start[i] for i in range(first, last + 1) if i in start), None)

    out: list[Segment] = []

    def add(first: int, last: int, base: Segment | None, new_id: bool, update: dict) -> None:
        if first > last:
            return
        s = (base or Segment(id="", from_word=first, to_word=last)).model_copy(update={**update, "from_word": first, "to_word": last})
        if new_id:
            s.id = _next_id("s", [x.id for x in plan.segments + out])
        if base is not None and base.media and first > base.from_word:
            # Recordings must go on where they were, not start over.
            t0, t1 = began(base.from_word, base.to_word), began(first, last)
            s.media_start = base.media_start + (t1 - t0 if t0 is not None and t1 is not None else 0.0)
        if s.layout == "face" and s.zoom <= 1.001 and not s.show:
            return                                           # nothing special any more
        q = out[-1] if out else None
        if (q and q.layout == s.layout == "face" and q.to_word == first - 1 and a <= first <= b
                and all(getattr(q, k) == getattr(s, k) for k in ("zoom", "zoom_style", "zoom_at", "show"))):
            q.to_word = last                                 # one zoom, not two in a row
            return
        out.append(s)
    free = a
    for s in sorted(plan.segments, key=lambda s: s.from_word):
        if s.to_word < a or s.from_word > b:
            continue
        first, last = max(a, s.from_word), min(b, s.to_word)
        add(s.from_word, a - 1, s, False, {})
        add(free, first - 1, None, True, change)
        add(first, last, s, True, change)
        free = last + 1
        if free > b:
            break
    add(free, b, None, True, change)
    tail = next((s for s in plan.segments if s.from_word <= b < s.to_word), None)
    if tail:
        add(b + 1, tail.to_word, tail, True, {})
    outside = [s for s in plan.segments if s.to_word < a or s.from_word > b]
    plan.segments = sorted(outside + out, key=lambda s: s.from_word)


def set_zoom(job: Job, from_word: int, to_word: int, zoom: float, style: str = "smooth", at: str = "",
             label: str | None = None) -> EditPlan:
    """Zoom while words from_word..to_word are spoken; zoom 1.0 removes zooms there. Screenshots
    and recordings shown on those words stay and are zoomed too."""
    if style not in ZOOM_STYLES:
        raise EditError(f"Unknown zoom style '{style}' (use {', '.join(ZOOM_STYLES)})")
    try:
        point = parse_focus(at)
    except ValueError as e:
        raise EditError(str(e))
    a, b = sorted((int(from_word), int(to_word)))
    _, words = _load(job)
    if not any(a <= w.id <= b and not w.cut for w in words):
        raise EditError("Those words aren't in the video.")
    zoom = max(1.0, min(MAX_ZOOM, float(zoom or 1.0)))
    look = {"zoom": zoom, "zoom_style": style if zoom > 1 else "smooth", "zoom_at": point if zoom > 1 else None}

    def fn(plan: EditPlan) -> None:
        if zoom == 1.0 and not any(s.zoom > 1 and s.from_word <= b and s.to_word >= a for s in plan.segments):
            raise EditError("There's no zoom on those words.")
        change_range(plan, words, a, b, look)
    what = f"Zoom {zoom:g}x ({style})" if zoom > 1 else "Remove zoom"
    return edit_plan(job, label or f"{what} on words {a}-{b}", fn)


def remove_segment(job: Job, seg_id: str) -> EditPlan:
    def fn(plan: EditPlan) -> None:
        if not any(s.id == seg_id for s in plan.segments):
            raise EditError(f"No layout {seg_id}")
        plan.segments = [s for s in plan.segments if s.id != seg_id]
    return edit_plan(job, f"Remove layout {seg_id}", fn)


# ---- image overlays ------------------------------------------------------------------
def _overlay(plan: EditPlan, ov_id: str) -> Overlay:
    ov = next((o for o in plan.overlays if o.id == ov_id), None)
    if ov is None:
        raise EditError(f"No overlay {ov_id}")
    return ov


FOLLOW_WORDS = 60   # how far after a cut line its card looks for the new take


def follow_retake(plan: EditPlan, words: list[Word], cut: set[int]) -> list[str]:
    """Cards whose whole line was just cut move to where the same thing is named again soon
    after (the kept take), unless another card is already there. Returns the moved card ids."""
    kept = [w for w in words if not w.cut]
    kept_ids = {w.id for w in kept}
    moved = []
    for ov in plan.overlays:
        span = [w for w in words if ov.at_word <= w.id <= ov.until_word]
        if not any(w.id in cut for w in span) or any(w.id in kept_ids for w in span):
            continue
        asked = set(norm(ov.query).split())
        names = {t for w in span for t in norm(w.shown).split() if len(t) > 1 and t in asked}
        later = [w for w in kept if w.id > ov.until_word][:FOLLOW_WORDS]
        others = [o for o in plan.overlays if o.id != ov.id and any(o.at_word <= i <= o.until_word for i in kept_ids)]
        for n, w in enumerate(later):
            here = later[n:n + max(3, min(len(span), 8))]
            said = {t for x in here for t in norm(x.shown).split()}
            if not names or not names <= said or not names & set(norm(w.shown).split()):
                continue
            stop = min((o.at_word for o in others if o.until_word >= w.id), default=None)
            here = [x for x in here if stop is None or x.id < stop]
            if here:
                ov.at_word, ov.until_word = here[0].id, here[-1].id
                moved.append(ov.id)
            break
    return moved


def _with_overlay(overlays: list[Overlay], ov: Overlay) -> list[Overlay]:
    """Add ov; a card already on any of the same words is replaced (cards never stack)."""
    keep = [o for o in overlays if o.until_word < ov.at_word or o.at_word > ov.until_word]
    return sorted(keep + [ov], key=lambda o: o.at_word)


def add_overlay(job: Job, at_word: int, until_word: int, kind: str, query: str = "",
                media: str | None = None, position: str = "top", label: str | None = None) -> EditPlan:
    """Add an image card. Searches the web for logo/photo (network, a few seconds)."""
    if kind not in OVERLAY_KINDS:
        raise EditError(f"Unknown overlay kind '{kind}'")
    a, b = sorted((int(at_word), int(until_word)))
    clips, words = _load(job)
    if not any(a <= w.id <= b for w in words):
        raise EditError("Those words don't exist.")
    with job.lock:
        plan = job.load("plan.json", EditPlan)
        ov = Overlay(id=_next_id("o", [o.id for o in plan.overlays]), at_word=a, until_word=b,
                     kind=kind, query=query.strip()[:100],
                     position=position if position in POSITIONS else "top")
        if kind == "image":
            clip = next((c for c in clips if c.id == media and c.role == Role.still), None)
            if clip is None:
                raise EditError("Pick one of your screenshots for an image card.")
            found = [assets.from_clip(job, ov, clip)]
        else:
            if not ov.query:
                raise EditError("Say what to search for (e.g. 'PlayStation' or 'RTX 5090 card').")
            found = assets.fetch(job, ov, keep=picker.pool())
            if not found:
                raise EditError(f"No usable images found for '{ov.query}'. "
                                "Try another search, or upload one.")
            found = picker.ranked(job, ov, found, " ".join(w.shown for w in words if a - 8 <= w.id <= b + 4))
        ov.candidates = [x.id for x in found]
        ov.asset = found[0].id

        def fn(p: EditPlan) -> None:
            p.overlays = _with_overlay(p.overlays, ov)
        return edit_plan(job, label or f"Add {kind} '{ov.query or media}'", fn)


def add_overlay_upload(job: Job, at_word: int, until_word: int, data: bytes, filename: str,
                       position: str = "top") -> EditPlan:
    """Add an image card from a file the user found themselves (upload or paste)."""
    a, b = sorted((int(at_word), int(until_word)))
    _, words = _load(job)
    if not any(a <= w.id <= b for w in words):
        raise EditError("Those words don't exist.")
    with job.lock:
        plan = job.load("plan.json", EditPlan)
        ov = Overlay(id=_next_id("o", [o.id for o in plan.overlays]), at_word=a, until_word=b,
                     kind="photo", query="", position=position if position in POSITIONS else "top")
        try:
            asset = assets.add_upload(job, ov, data, filename)
        except OSError:
            raise EditError("That file isn't an image I can read.")
        ov.candidates, ov.asset = [asset.id], asset.id

        def fn(p: EditPlan) -> None:
            p.overlays = _with_overlay(p.overlays, ov)
        return edit_plan(job, f"Add your image '{filename[:40]}'", fn)


def choose_asset(job: Job, ov_id: str, asset_id: str) -> EditPlan:
    def fn(plan: EditPlan) -> None:
        ov = _overlay(plan, ov_id)
        if asset_id not in ov.candidates:
            raise EditError("That image isn't one of this overlay's options.")
        ov.asset = asset_id
    return edit_plan(job, f"Swap image on {ov_id}", fn)


def next_asset(job: Job, ov_id: str) -> EditPlan:
    def fn(plan: EditPlan) -> None:
        ov = _overlay(plan, ov_id)
        if len(ov.candidates) < 2:
            raise EditError("No other images for this overlay - search again instead.")
        i = ov.candidates.index(ov.asset) if ov.asset in ov.candidates else -1
        ov.asset = ov.candidates[(i + 1) % len(ov.candidates)]
    return edit_plan(job, f"Next image on {ov_id}", fn)


def use_media(job: Job, ov_id: str, media: str) -> EditPlan:
    """Put one of the user's own images on a card that's already there."""
    with job.lock:
        clip = next((c for c in _load(job)[0] if c.id == media and c.role == Role.still), None)
        if clip is None:
            raise EditError("That image isn't there any more.")
        a = assets.from_clip(job, _overlay(job.load("plan.json", EditPlan), ov_id), clip)

        def fn(plan: EditPlan) -> None:
            o = _overlay(plan, ov_id)
            o.candidates, o.asset = [a.id] + [c for c in o.candidates if c != a.id], a.id
            o.kind, o.query = "image", ""
        return edit_plan(job, f"Use {Path(clip.src).name[:40]} on {ov_id}", fn)


def requery(job: Job, ov_id: str, query: str) -> EditPlan:
    query = query.strip()
    if not query:
        raise EditError("Type what to search for.")
    with job.lock:
        ov = _overlay(job.load("plan.json", EditPlan), ov_id)
        kind_ov = ov.model_copy(update={"kind": "photo" if ov.kind == "image" else ov.kind})
        found = assets.fetch(job, kind_ov, query, keep=picker.pool())
        if not found:
            raise EditError(f"No new usable images found for '{query}'.")
        found = picker.ranked(job, kind_ov.model_copy(update={"query": query[:100]}), found)

        def fn(plan: EditPlan) -> None:
            o = _overlay(plan, ov_id)
            o.query, o.kind = query[:100], kind_ov.kind
            o.candidates = [x.id for x in found] + [c for c in o.candidates if c not in {x.id for x in found}]
            o.asset = found[0].id
        return edit_plan(job, f"Search '{query}' for {ov_id}", fn)


def upload_asset(job: Job, ov_id: str, data: bytes, filename: str) -> EditPlan:
    with job.lock:
        ov = _overlay(job.load("plan.json", EditPlan), ov_id)
        try:
            a = assets.add_upload(job, ov, data, filename)
        except OSError:
            raise EditError("That file isn't an image I can read.")

        def fn(plan: EditPlan) -> None:
            o = _overlay(plan, ov_id)
            o.candidates = [a.id] + o.candidates
            o.asset = a.id
            if o.kind == "logo" and a.kind != "logo":
                o.kind = "photo"
        return edit_plan(job, f"Upload image for {ov_id}", fn)


def update_overlay(job: Job, ov_id: str, position: str | None = None, at_word: int | None = None,
                   until_word: int | None = None) -> EditPlan:
    def fn(plan: EditPlan) -> None:
        ov = _overlay(plan, ov_id)
        if position is not None:
            if position not in POSITIONS:
                raise EditError("position must be top or center")
            ov.position = position
        if at_word is not None and until_word is not None:
            ov.at_word, ov.until_word = sorted((int(at_word), int(until_word)))
    return edit_plan(job, f"Move overlay {ov_id}", fn)


def remove_overlay(job: Job, ov_id: str) -> EditPlan:
    def fn(plan: EditPlan) -> None:
        _overlay(plan, ov_id)
        plan.overlays = [o for o in plan.overlays if o.id != ov_id]
    return edit_plan(job, f"Remove overlay {ov_id}", fn)


# ---- music -----------------------------------------------------------------------------
def set_music(job: Job, *, enabled: bool | None = None, mood: str | None = None,
              track: str | None = None, volume_db: float | None = None, next_track: bool = False,
              label: str = "Music") -> EditPlan:
    library = {t.file: t for t in music_mod.refresh() if (music_mod.music_dir() / t.file).exists()}

    def fn(plan: EditPlan) -> None:
        m = plan.music or Music(enabled=False)
        length = total(plan.ranges)
        if track is not None:
            if track not in library:
                raise EditError(f"'{track}' isn't in the music library.")
            t = library[track]
            m = Music(enabled=True, mood=t.mood, energy=t.energy, track=t.file, volume_db=m.volume_db,
                      offset=music_mod.start_for(t, length))
        elif mood is not None or next_track:
            if not library:
                raise EditError("The music library is empty - add tracks to the music folder "
                                "or on the Music page.")
            picked = music_mod.pick(mood if mood is not None else m.mood, m.energy, length,
                                    exclude=m.track if next_track else None)
            if picked is None:
                raise EditError("No other track fits.")
            picked.volume_db = m.volume_db
            m = picked
        if enabled is not None:
            m.enabled = bool(enabled)
            if m.enabled and not m.track:
                picked = music_mod.pick(m.mood, m.energy, length)
                if picked is None:
                    raise EditError("The music library is empty.")
                picked.volume_db = m.volume_db
                m = picked
        if volume_db is not None:
            m.volume_db = max(-40.0, min(-6.0, float(volume_db)))
        plan.music = m
    plan = edit_plan(job, label, fn)
    if plan.music and plan.music.enabled and plan.music.track:
        music_mod.mark_used(plan.music.track)
    return plan


# ---- sound effects ---------------------------------------------------------------------
def _sound(plan: EditPlan, sid: str) -> Sound:
    s = next((s for s in plan.sounds if s.id == sid), None)
    if s is None:
        raise EditError(f"No sound effect {sid}")
    return s


def _effect(file: str) -> sfx.Effect:
    e = sfx.find(file)
    if e is None:
        raise EditError(f"'{file}' isn't in your sound effects.")
    return e


def add_sound(job: Job, file: str, *, at: float | None = None, word: int | None = None, volume_db: float = 0.0) -> EditPlan:
    """Play a sound effect at this second of the video, or as this word begins."""
    e = _effect(file)
    w = None
    if word is not None:
        w = next((w for w in job.load("words.json", list[Word]) if w.id == word and not w.cut), None)
        if w is None:
            raise EditError("That word isn't in the video.")

    def fn(plan: EditPlan) -> None:
        where = (w.clip, w.start) if w else sfx.source_time(plan.ranges, at or 0.0)
        if where is None:
            raise EditError("There is nothing in the video yet.")
        if any(s.file == e.file and s.clip == where[0] and abs(s.t - where[1]) < 0.3 for s in plan.sounds):
            raise EditError(f"{e.title} already plays there.")
        n = max((int(s.id[1:]) for s in plan.sounds if s.id[1:].isdigit()), default=0) + 1
        plan.sounds.append(Sound(id=f"e{n}", file=e.file, clip=where[0], t=where[1], volume_db=max(-24.0, min(12.0, volume_db))))
    return edit_plan(job, f"Sound effect: {e.title}", fn)


def update_sound(job: Job, sid: str, *, file: str | None = None, at: float | None = None, volume_db: float | None = None) -> EditPlan:
    e = _effect(file) if file is not None else None

    def fn(plan: EditPlan) -> None:
        s = _sound(plan, sid)
        if e:
            s.file = e.file
        if at is not None and (where := sfx.source_time(plan.ranges, at)):
            s.clip, s.t = where
        if volume_db is not None:
            s.volume_db = max(-24.0, min(12.0, float(volume_db)))
    return edit_plan(job, "Move sound effect" if at is not None else "Change sound effect", fn)


def remove_sound(job: Job, sid: str) -> EditPlan:
    def fn(plan: EditPlan) -> None:
        _sound(plan, sid)
        plan.sounds = [s for s in plan.sounds if s.id != sid]
    return edit_plan(job, "Remove sound effect", fn)


# ---- one framing for a whole clip ------------------------------------------------------
def set_framing(job: Job, kind: str, *, clip_id: str = "", at: float | None = None, box: list[float] | None = None) -> EditPlan:
    """Crop a clip (all talking clips without clip_id) so that the speaker stays equally big and in
    the same place. kind: see reframe.KINDS, or "off". "frame" = like the picture at second `at` of
    the video, "box" = like this box (fractions of the clip) drawn there."""
    if kind != "off" and kind not in reframe.KINDS:
        raise EditError(f"Unknown framing '{kind}' (use off, {', '.join(reframe.KINDS)})")
    clips = job.load("clips.json", list[Clip])
    talk = [c for c in clips if c.role == Role.talk and c.media]
    chosen = [c for c in talk if c.id == clip_id] if clip_id else talk
    if not chosen:
        raise EditError(f"No talking clip {clip_id}".strip())
    made: dict = {}
    if kind != "off":
        target = None
        try:
            if kind in ("frame", "box"):
                plan = job.load("plan.json", EditPlan)
                where = sfx.source_time(plan.ranges, at or 0.0)
                seen = next((c for c in talk if where and c.id == where[0]), None)
                if seen is None or (kind == "box" and (not box or len(box) != 4)):
                    raise EditError("Go to a moment of the video that shows you first.")
                target = reframe.target_of(job, seen, where[1], tuple(box) if kind == "box" else
                                           reframe.shown_at(seen, plan.framing.get(seen.id), where[1]))
        except reframe.NoFace as e:
            raise EditError(str(e))
        for c in chosen:
            try:
                made[c.id] = reframe.work_out(job, c, kind, target)
            except reframe.NoFace as e:
                if clip_id:
                    raise EditError(str(e))
        if not made:
            raise EditError("I can't find a face in your clips, so there is nothing to go by.")

    def fn(plan: EditPlan) -> None:
        plan.framing = {k: v for k, v in plan.framing.items() if k not in {c.id for c in chosen}} | made
    return edit_plan(job, "Framing as recorded" if kind == "off" else "Even framing", fn)


def undo(job: Job) -> str | None:
    with job.lock:
        current = job.load("plan.json", EditPlan).version if job.has("plan.json") else 0
        label = history.undo(job)
        if label is not None and job.has("plan.json"):
            # Versions only ever go up, so a preview rendered for an undone edit
            # can never be mistaken for the restored state.
            plan = job.load("plan.json", EditPlan)
            plan.version = current + 1
            job.save("plan.json", plan)
        return label


def _in_preview(job: Job, version: int | None) -> dict:
    """What the current preview was rendered from: {"ranges", "looks"}, or {} if that isn't known."""
    if job.has("preview.json"):
        seen = job.load("preview.json", dict)
        if seen.get("version") == version:
            return {**seen, "ranges": [Range(**r) for r in seen["ranges"]]}
    return {"ranges": plan.ranges} if (plan := history.plan_of(job, version)) else {}


def ui_state(job: Job) -> dict:
    """Everything the editor page needs in one response."""
    status = job.status()
    out: dict = {"id": job.id, "status": status, "history": len(history.entries(job))}
    out["brief"] = briefs.load(job).model_dump()
    if job.has("clips.json"):
        clips = job.load("clips.json", list[Clip])
        out["clips"] = [{"id": c.id, "name": Path(c.src).name, "role": c.role.value,
                         "frame": c.frame, "landscape": c.landscape, "w": c.width, "h": c.height, "duration": round(c.duration, 2),
                         "note": c.note, "pool": c.pool, "sync_to": c.sync_to, "sync_offset": c.sync_offset} for c in clips]
    if job.has("words.json") and job.has("plan.json"):
        words = job.load("words.json", list[Word])
        plan = job.load("plan.json", EditPlan)
        placed = {p.word.id: p for p in place_words(words, plan.ranges)}
        out["words"] = [{"id": w.id, "clip": w.clip, "text": w.letters(w.text),
                         "display": w.letters(w.display) if w.display else w.display,
                         "cut": w.cut, "reason": w.reason, "why": w.why, "who": w.who,
                         "t": round(placed[w.id].start, 3) if w.id in placed else None,
                         "te": round(placed[w.id].end, 3) if w.id in placed else None}
                        for w in words]
        out["plan"] = {"version": plan.version, "duration": round(total(plan.ranges), 2),
                       "cuts": len(plan.ranges), "hook_text": plan.hook_text,
                       "hook_options": plan.hook_options, "look": plan.look.model_dump(), "dry": plan.dry, "pace": plan.pace,
                       "language": plan.language}
        if (found := people.load(job)) is not None:
            out["people"] = people.ui(job, found, words)
        out["segments"] = [s.model_dump() for s in plan.segments]
        amap = load_assets(job)

        def asset_info(aid: str) -> dict | None:
            a: Asset | None = amap.get(aid)
            if a is None:
                return None
            return {"id": a.id, "url": f"/jobs/{job.id}/{a.path}", "source": a.source,
                    "title": a.title, "credit": a.credit, "w": a.width, "h": a.height}
        out["overlays"] = [{**o.model_dump(exclude={"candidates"}),
                            "candidates": [x for x in map(asset_info, o.candidates) if x]}
                           for o in plan.overlays]
        out["music"] = plan.music.model_dump() if plan.music else None
        heard = {p.sound.id: p for p in sfx.placed(plan)}
        out["sounds"] = [{**s.model_dump(), "at": round(heard[s.id].at, 3) if s.id in heard else None} for s in plan.sounds]
        out["framing"] = {k: {"kind": f.kind, "closest": f.closest, "steps": len(f.steps), "soft": f.closest > reframe.SOFT} for k, f in plan.framing.items()}
    for q in ("preview", "final"):
        f = latest_output(job, q)
        if f is not None:
            out[q] = {"url": f"/jobs/{job.id}/out/{f.name}?v={int(f.stat().st_mtime)}",
                      "version": status.get(f"{q}_version"), "mb": round(f.stat().st_size / 1e6, 1)}
    if "preview" in out and "plan" in out and out["preview"]["version"] not in (None, plan.version):
        seen = _in_preview(job, out["preview"]["version"])
        out["preview"]["stale"] = seen.get("looks") != looks(job, clips, words, plan)
        if out["preview"]["stale"] and seen:        # where each word is in the preview that is still playing
            there = {p.word.id: p for p in place_words(
                [w.model_copy(update={"cut": False}) for w in words
                 if any(r.clip == w.clip and min(w.end, r.end) - max(w.start, r.start) > (w.end - w.start) / 2 for r in seen["ranges"])],
                seen["ranges"])}
            for w in out["words"]:
                p = there.get(w["id"])
                w["pt"], w["pte"] = (round(p.start, 3), round(p.end, 3)) if p else (None, None)
    if job.has("stats.json"):
        out["stats"] = job.load("stats.json", dict)
    zp = job.dir / "out" / f"{job.id}_export.zip"
    if zp.exists():
        out["export"] = {"mb": round(zp.stat().st_size / 1e6, 1)}
    if job.has("chat.json"):
        out["chat"] = job.load("chat.json", list)
    if job.has("review.json"):
        rv = job.load("review.json", dict)
        rv["frames"] = [f"/jobs/{job.id}/{f}" for f in rv.get("frames", [])]
        out["review"] = rv
    out["effects"] = [{"file": e.file, "title": e.title, "about": e.about, "duration": e.duration} for e in sfx.load()]
    out["library"] = [{"file": t.file, "title": t.title or Path(t.file).stem, "mood": t.mood,
                       "energy": t.energy, "duration": round(t.duration)}
                      for t in music_mod.load_manifest()]
    return out
