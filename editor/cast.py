"""Edits about who and what is on screen: naming people, saying who speaks, cropping to someone,
and zooming to anything that is named ("the red car") or marked with a box."""

from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path

from editor import agy, faces, history, llm, people, zoom
from editor.config import settings
from editor.edits import EditError, _load, _said, change_range, edit_plan
from editor.job import Job
from editor.models import Clip, EditPlan, Role, Segment, Word
from editor.people import Box, People, Person
from editor.pipeline import plan_from_words
from editor.timeline import place_words

THING_SCHEMA = {
    "type": "object",
    "properties": {"pictures": {"type": "array", "items": {
        "type": "object", "properties": {"number": {"type": "integer"}, "found": {"type": "boolean"},
                                         "box": {"type": "array", "items": {"type": "integer"}}},
        "required": ["number", "found", "box"], "additionalProperties": False}}},
    "required": ["pictures"], "additionalProperties": False,
}
THING_SYSTEM = """You see a few numbered pictures from one short moment of a video. In each of them, find the one thing the creator asks for (they may write in Hinglish).
For every picture: found = whether it is clearly visible, box = [ymin, xmin, ymax, xmax] tightly around it on a 0-1000 scale of that picture ([] if not found).
Several could match: take the one that fits the words best, and the same one in every picture. Never box something else instead."""


# ---- people --------------------------------------------------------------------------------
def _people(job: Job) -> People:
    found = people.load(job)
    if found is None:
        raise EditError("Nobody was looked for in this video yet. Press \"Find people\" first.")
    return found


def _known(found: People, pid: str) -> Person:
    p = found.person(pid)
    if p is None:
        raise EditError("That person isn't in this video.")
    return p


def find(job: Job) -> EditPlan:
    """Look for the people in the video and note who says what. Follows whoever talks from then on."""
    clips, words = _load(job)
    before = people.load(job)
    try:
        got = people.find(job, clips, words)
    except (RuntimeError, OSError) as e:
        raise EditError(f"Couldn't look for people: {e}")
    if got is None or not got[0].people:
        raise EditError("No speaking people were found in this video.")
    found, who = got
    ids = people.keep_names(found, before) if before is not None else {}
    with job.lock:
        clips, words = _load(job)
        history.snapshot(job, "Find people")
        people.apply(job, clips, words, found, who)
        plan = job.load("plan.json", EditPlan)
        if any(s.show not in (None, "all") for s in plan.segments):      # they may have another number now
            for s in plan.segments:
                s.show = s.show if s.show == "all" else ids.get(s.show)
            job.save("plan.json", plan)
        return plan_from_words(job, clips, words)


def assign(job: Job, ids: list[int], pid: str, name: str = "") -> EditPlan:
    """These words are said by this person ("new" = someone who isn't in the list yet)."""
    with job.lock:
        clips, words = _load(job)
        found = people.load(job) or People(how="voices")
        ids = {int(i) for i in ids}
        if not any(w.id in ids for w in words):
            raise EditError("Select the words first.")
        if pid == "new":
            n = max((int(p.id[1:]) for p in found.people), default=0) + 1
            pid = f"p{n}"
            found.people.append(Person(id=pid, name=name.strip()[:40]))
        label = people.names(job, found)[_known(found, pid).id]
        history.snapshot(job, f"Said by {label}")
        for w in words:
            if w.id in ids:
                w.who = pid
        job.save("people.json", found)
        job.save("words.json", words)
        return plan_from_words(job, clips, words)


def rename(job: Job, pid: str, name: str) -> EditPlan:
    """Name someone. The name of somebody else in the list makes the two one person."""
    name = " ".join(name.split())[:40]
    with job.lock:
        clips, words = _load(job)
        found = _people(job)
        p = _known(found, pid)
        same = next((q for q in found.people if q.id != pid and name and people.names(job, found)[q.id].casefold() == name.casefold()), None)
        history.snapshot(job, f"Name: {name}" if name else "Remove a name")
        p.name = name
        if name:
            people.remember(job, p)
        if same is not None:
            for w in words:
                w.who = pid if w.who == same.id else w.who
            for spots in found.spots.values():
                for s in spots:
                    s.who = pid if s.who == same.id else s.who
            found.places[pid] = {**found.places.pop(same.id, {}), **found.places.get(pid, {})}
            for heads in found.heads.values():
                if same.id in heads:
                    heads[pid] = sorted(heads.get(pid, []) + heads.pop(same.id))
            found.people.remove(same)
            job.save("words.json", words)
            plan = job.load("plan.json", EditPlan)
            for s in plan.segments:
                s.show = pid if s.show == same.id else s.show
            job.save("plan.json", plan)
        job.save("people.json", found)
        return plan_from_words(job, clips, words)


def place(job: Job, pid: str, clip_id: str, box: list[float] | None) -> EditPlan:
    """Where this person is in the picture, marked by hand (None = go by the recording again)."""
    with job.lock:
        clips, words = _load(job)
        found = _people(job)
        _known(found, pid)
        clip = next((c for c in clips if c.id == clip_id and c.role == Role.talk), None)
        if clip is None:
            raise EditError("That only works on the video people talk in.")
        b = _box(box) if box else None
        history.snapshot(job, "Mark where someone is")
        if b:
            found.places.setdefault(pid, {})[clip_id] = b
            clip.frame = "speaker"
            job.save("clips.json", clips)
        else:
            found.places.get(pid, {}).pop(clip_id, None)
        job.save("people.json", found)
        return plan_from_words(job, clips, words)


def show(job: Job, from_word: int, to_word: int, target: str) -> EditPlan:
    """Crop to one person while these words are said, whoever says them. "all" = the whole
    picture, "" = back to normal."""
    a, b = sorted((int(from_word), int(to_word)))
    _, words = _load(job)
    _said(words, a, b)
    if target not in ("", "all"):
        found = _people(job)
        _known(found, target)
        said = next(w for w in words if a <= w.id <= b and not w.cut)
        if people.view_of(found, target, said.clip, said.start) is None:
            raise EditError("It isn't known where this person is in the picture. Mark their place first.")

    def fn(plan: EditPlan) -> None:
        change_range(plan, words, a, b, {"show": target or None, "auto": False})
    return edit_plan(job, f"Show {target or 'whoever talks'} on words {a}-{b}", fn)


# ---- zooming to a thing --------------------------------------------------------------------
def _box(b) -> Box:
    try:
        x, y, w, h = (float(v) for v in b)
    except (TypeError, ValueError):
        raise EditError("That box isn't valid.")
    x, y = max(0.0, min(0.98, x)), max(0.0, min(0.98, y))
    w, h = min(1 - x, w), min(1 - y, h)
    if not (w > 0.005 and h > 0.005):
        raise EditError("Draw a bigger box.")
    return round(x, 4), round(y, 4), round(w, 4), round(h, 4)


def _shown(clips: list[Clip], words: list[Word], plan: EditPlan, a: int, b: int) -> tuple[Clip, list[float], Segment | None]:
    """What the picture shows during these words, and three moments of it (that clip's own time)."""
    by_id = {c.id: c for c in clips}
    placed = place_words(words, plan.ranges)
    said = [p for p in placed if a <= p.word.id <= b]
    if not said:
        raise EditError("Those words aren't in the video.")
    seg = next((s for s in plan.segments if s.layout != "face" and s.media in by_id and s.from_word <= said[0].word.id <= s.to_word), None)
    picks = [said[len(said) // 6], said[len(said) // 2], said[-1 - len(said) // 6]]
    if seg is None:
        clip = by_id[said[0].word.clip]
        return clip, [(p.word.start + p.word.end) / 2 for p in picks if p.word.clip == clip.id], None
    clip = by_id[seg.media]
    if clip.role == Role.still:
        return clip, [0.0], seg
    if seg.synced and clip.sync_offset is not None and clip.sync_to == said[0].word.clip:
        return clip, [p.word.start + clip.sync_offset for p in picks], seg
    began = next(p.start for p in placed if p.word.id >= seg.from_word)
    return clip, [clip.at(seg.media_start + p.start - began) for p in picks], seg


def _picture(job: Job, clip: Clip, t: float) -> bytes:
    args = [] if clip.role == Role.still else ["-ss", f"{max(0.0, min(t, clip.duration - 0.1)):.3f}"]
    return subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", *args, "-i", str(job.dir / clip.media), "-frames:v", "1",
                           "-vf", "scale='min(1280,iw)':-2", "-f", "image2", "-c:v", "mjpeg", "-q:v", "3", "-"],
                          capture_output=True, check=True).stdout


def _ask_vision(job: Job, what: str, shots: list[tuple[str, bytes]]) -> dict:
    """The Gemini API answers in seconds; Antigravity steps in when its quota is used up."""
    try:
        return llm.gemini_vision(THING_SYSTEM, [(f"Find: {what}", None), *shots], THING_SCHEMA, "thing",
                                 models=(settings().get("people") or {}).get("find_models"), timeout=15)[0]
    except llm.LLMUnavailable:
        if not agy.exe():
            raise
    with tempfile.TemporaryDirectory(dir=job.dir) as d:
        for n, (_, jpg) in enumerate(shots, start=1):
            (Path(d) / f"picture_{n}.jpg").write_bytes(jpg)
        return agy.ask("Read instructions.md and context.md, then open every picture named in context.md, all in the current folder. "
                       "Answer with the JSON object described in instructions.md.", THING_SYSTEM,
                       f"Find: {what}\n" + "\n".join(f"Picture {n}: picture_{n}.jpg" for n in range(1, len(shots) + 1)),
                       THING_SCHEMA, Path(d), model=(settings().get("ai_box") or {}).get("agy_model", "gemini-helium-high"), timeout=120, urgent=True)[0]


class Fits(EditError):
    """It is as large as it gets without cutting it off."""


def look_for(job: Job, what: str, a: int, b: int, media: str = "", start: float = 0.0) -> Box:
    """Find something by its description in the picture that's on screen during these words
    (media: in that clip, which is about to be shown on them)."""
    what = " ".join(what.split())[:200]
    if not what:
        raise EditError("Say what to zoom in on.")
    clips, words = _load(job)
    if coming := next((c for c in clips if c.id == media), None):
        clip, times = coming, [0.0 if coming.role == Role.still else min(start + 0.5, coming.duration / 2 if coming.duration < 1 else coming.duration - 0.1)]
    else:
        clip, times, _ = _shown(clips, words, job.load("plan.json", EditPlan), a, b)
    shots = [(f"Picture {n}:", _picture(job, clip, t)) for n, t in enumerate(times, start=1)]
    try:
        data = _ask_vision(job, what, shots)
    except llm.LLMUnavailable as e:
        raise EditError(f"Couldn't look for \"{what}\" right now ({e}). Draw a box around it on the timeline instead.")
    found = {}
    for p in data.get("pictures", []):
        v = p.get("box") or []
        if p.get("found") and len(v) == 4 and v[2] > v[0] and v[3] > v[1]:
            found[p.get("number")] = (v[1] / 1000, v[0] / 1000, (v[3] - v[1]) / 1000, (v[2] - v[0]) / 1000)
    if not found:
        raise EditError(f"I couldn't see \"{what}\" in the picture during those words. Try other words, or draw a box around it on the timeline.")
    # It may move a little: where it is in the middle of the stretch counts.
    return _box(found.get((len(shots) + 1) // 2) or next(iter(found.values())))


def zoom_to(job: Job, from_word: int, to_word: int, *, box: list[float] | None = None, what: str = "", person: str = "",
            factor: float | None = None, style: str = "smooth", label: str | None = None) -> EditPlan:
    """Zoom in on a box of the picture, a described thing, or a person, as far as makes it big."""
    from editor.edits import set_zoom
    a, b = sorted((int(from_word), int(to_word)))
    clips, words = _load(job)
    _said(words, a, b)
    if person:
        found = _people(job)
        _known(found, person)
        said = next(w for w in words if a <= w.id <= b and not w.cut)
        v = people.view_of(found, person, said.clip, said.start)
        if v is None:
            raise EditError("It isn't known where this person is in the picture.")
        spot, what = v.box, people.names(job, found)[person]
    else:
        spot = _box(box) if box else look_for(job, what, a, b)
    at = [spot[0] + spot[2] / 2, spot[1] + spot[3] / 2]
    z = factor or _closeness(job, clips, words, a, b, spot, at)
    if z < 1.05:
        raise Fits("That already fills the width of the screen, zooming in would cut it off.")
    return set_zoom(job, a, b, z, style, f"{at[0]:.4f},{at[1]:.4f}", label=label or (f"Zoom on {what}" if what else "Zoom on a spot"))


def _closeness(job: Job, clips: list[Clip], words: list[Word], a: int, b: int, spot: Box, at: list[float]) -> float:
    """The zoom that makes the box fill most of the frame."""
    v = settings().video
    W, H = v.width, v.height
    plan = job.load("plan.json", EditPlan)
    clip, _, seg = _shown(clips, words, plan, a, b)
    if seg is None:
        change_range(plan, words, a, b, {"zoom": 1.5, "zoom_at": at})
        placed = place_words(words, plan.ranges)
        view = next((p.view for p in people.pieces(job, clips, plan, placed, v.fps) if p.seg and p.seg.from_word <= b and p.seg.to_word >= a), None)
        x0, y0, x1, y1 = faces.to_output((spot[0], spot[1], spot[0] + spot[2], spot[1] + spot[3]), clip, 1.0, W, H, view)
        w, h = x1 - x0, y1 - y0
    else:
        area = H * zoom.SPLIT_TOP if seg.layout == "split" else H
        fits = seg.layout != "cutaway" or clip.role == Role.still or clip.landscape
        k = (min if fits else max)(W / clip.width, area / clip.height)
        w, h = spot[2] * clip.width * k, spot[3] * clip.height * k
        if clip.reads:      # text is worth nothing with its ends cut off
            return round(min(zoom.MAX_ZOOM, 0.92 * W / max(1.0, w), 0.6 * area / max(1.0, h)), 2)
    return round(max(1.15, min(zoom.MAX_ZOOM, 0.75 * W / max(1.0, w), 0.55 * H / max(1.0, h))), 2)
