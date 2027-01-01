"""The brief: what the user wants from an edit, asked before it starts, plus remembered
preferences (default brief, presets, names, and suggestions learned from past videos).

Every setting has a default that means "edit it as usual", so an empty brief is fine.
"""

from __future__ import annotations

import json
import os
import re
from collections import Counter, defaultdict
from pathlib import Path
from statistics import median
from typing import Literal

from pydantic import BaseModel, Field

from editor import ROOT, fonts
from editor.clean import norm
from editor.job import Job
from editor.models import EditPlan, Look, Word

Amount = Literal["none", "some", "lots"]
MUSIC_DB = -16.0


class Brief(BaseModel):
    length: Literal["keep", "tighten", "target"] = "keep"
    target_s: int = Field(60, ge=10, le=1800)
    pace: Literal["relaxed", "normal", "snappy"] = "normal"
    look: Look = Field(default_factory=Look)
    zooms: Amount = "some"
    images: Amount = "some"
    camera: Amount = "some"          # calls: cuts to people reacting and to the whole call
    sounds: Amount = "some"          # sound effects from the library (sfx.py)
    music: str = "auto"              # auto | off | a file name in the music library
    music_db: float = Field(MUSIC_DB, ge=-40, le=-6)
    prompt: str = Field("", max_length=2000)
    reduce_echo: bool = False        # clean the voice of room echo (dereverb.py)
    check_cut: bool = False          # stop after the cut so the user can look at it first


def load(job: Job) -> Brief:
    if job.has("brief.json"):
        try:
            return job.load("brief.json", Brief)
        except ValueError:
            pass
    return Brief()


# Cards per second of video, and how often the camera moves.
IMAGE_RATE = {"none": 0.0, "some": 0.2, "lots": 0.33}
IMAGE_TEXT = {
    "none": "No image cards at all: return an empty overlays list.",
    "some": "Image cards: at most one every ~5 s.",
    "lots": "Image cards: they want many. Up to one every ~3 s; also show photos of the scene, game, person or "
            "device being described, not just logos."}
ZOOM_TEXT = {
    "none": "No zooms at all: never set zoom above 1.",
    "some": "Zooms: one per ~10 s, on emphatic lines.",
    "lots": "Zooms: they want an energetic edit. About one every 4-5 s, stronger ones (1.2-1.35) on the big moments."}
SOUND_RATE = {"none": 0.0, "some": 0.1, "lots": 0.25}      # effects per second of video, at most
SOUND_TEXT = {
    "none": "No sound effects at all: return an empty sounds list.",
    "some": "Sound effects: a few, at most one every ~10 s, only where one really adds something.",
    "lots": "Sound effects: they want many, about one every 4-5 s."}
PACE_TEXT = {"relaxed": "relaxed, natural pauses stay", "normal": "normal", "snappy": "fast and snappy"}


def wishes(b: Brief) -> str:
    """The brief as text for the visual planner and the reviewer."""
    length = {"keep": "keep everything that was said (minus retakes)", "tighten": "tightened: no rambling or repetition",
              "target": f"about {b.target_s} seconds"}[b.length]
    return (f"What the creator asked for:\n- Length: {length}\n- Pace: {PACE_TEXT[b.pace]}\n"
            f"- {IMAGE_TEXT[b.images]}\n- {ZOOM_TEXT[b.zooms]}\n- {SOUND_TEXT[b.sounds]}\n"
            f"- In their own words: {b.prompt.strip() or '(nothing extra)'}")


# ---- remembered preferences ----------------------------------------------------------------
class Prefs(BaseModel):
    brief: Brief = Field(default_factory=Brief)          # what the upload form starts with
    presets: dict[str, Brief] = Field(default_factory=dict)
    names: dict[str, str] = Field(default_factory=dict)  # misheard -> right, always applied
    dismissed: list[str] = Field(default_factory=list)


BUILT_IN = {
    "Snappy Short (60 s)": Brief(length="target", target_s=60, pace="snappy", zooms="lots", images="lots", sounds="lots"),
    "Keep everything": Brief(),
}


def prefs_file() -> Path:
    return Path(os.environ.get("EDITOR_PREFS") or ROOT / "config" / "prefs.json")


def prefs() -> Prefs:
    try:
        return Prefs.model_validate_json(prefs_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return Prefs()


def save_prefs(p: Prefs) -> None:
    f = prefs_file()
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(p.model_dump(mode="json"), indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, f)


# ---- learning from past videos -------------------------------------------------------------
SAME_LAST = 3        # a habit: the same choice in the last three videos
NAME_VIDEOS = 2      # a name corrected the same way in two videos


def _changed_names(words: list[Word]) -> dict[str, str]:
    """Names whose caption had to be corrected: {misheard: right}."""
    out = {}
    for w in words:
        heard, right = norm(w.text), (w.display or "").strip()
        if (w.cut or len(heard) < 4 or not re.fullmatch(r"[A-Z][\w'.-]*", right) or norm(right) == heard
                or re.search(r"\d", heard + right)):
            continue
        out[heard] = right
    return out


def suggestions() -> list[dict]:
    """Defaults worth changing, judging by what the finished videos ended up with."""
    p = prefs()
    seen: list[tuple[Brief, EditPlan]] = []
    names: dict[tuple[str, str], int] = Counter()
    clash = defaultdict(set)
    for job in Job.all():
        if not (job.has("plan.json") and job.has("words.json")) or job.status().get("awaiting"):
            continue
        try:
            plan, words = job.load("plan.json", EditPlan), job.load("words.json", list[Word])
        except (OSError, ValueError):
            continue
        for heard, right in _changed_names(words).items():
            names[(heard, right)] += 1
            clash[heard].add(right.lower())
        if job.has("brief.json") and plan.ranges:
            seen.append((load(job), plan))
    out = []
    for (heard, right), n in names.items():
        if n >= NAME_VIDEOS and len(clash[heard]) == 1 and heard not in p.names:
            out.append({"id": f"name:{heard}:{right}", "text": f"“{heard}” was corrected to “{right}” in {n} videos. Always write “{right}”?",
                        "set": {"name": [heard, right]}})
    last = seen[:SAME_LAST]
    if len(last) == SAME_LAST:
        looks = {pl.look.model_dump_json() for _, pl in last}
        if len(looks) == 1 and last[0][1].look != p.brief.look:
            look = last[0][1].look
            font = fonts.FONTS[look.font][0] if look.font in fonts.FONTS else look.font
            out.append({"id": f"look:{look.model_dump_json()}", "text": f"Your last {SAME_LAST} videos all ended up with "
                        f"“{look.style}” captions in {look.color} ({font}, size {look.size.upper()}). Make that the default?", "set": {"look": look.model_dump()}})
        paces = {pl.pace for _, pl in last}
        if len(paces) == 1 and last[0][1].pace != p.brief.pace:
            out.append({"id": f"pace:{last[0][1].pace}", "text": f"Your last {SAME_LAST} videos all ended up "
                        f"{PACE_TEXT[last[0][1].pace]}. Make that the default pace?", "set": {"pace": last[0][1].pace}})
        if all(b.zooms != "none" and not any(s.zoom > 1 for s in pl.segments) for b, pl in last):
            out.append({"id": "zooms:none", "text": f"You removed every zoom in your last {SAME_LAST} videos. Turn zooms off by default?",
                        "set": {"zooms": "none"}})
        if all(b.images != "none" and not pl.overlays for b, pl in last):
            out.append({"id": "images:none", "text": f"You removed every image in your last {SAME_LAST} videos. Turn them off by default?",
                        "set": {"images": "none"}})
        if all(b.music != "off" and pl.music and pl.music.track and not pl.music.enabled for b, pl in last):
            out.append({"id": "music:off", "text": f"You turned music off in your last {SAME_LAST} videos. Leave it off by default?",
                        "set": {"music": "off"}})
        else:
            moved = [pl.music.volume_db - b.music_db for b, pl in last if pl.music and pl.music.enabled]
            if len(moved) == SAME_LAST and (min(moved) >= 2 or max(moved) <= -2):
                db = round(median(pl.music.volume_db for _, pl in last))
                out.append({"id": f"music_db:{db}", "text": f"You turned the music {'up' if moved[0] > 0 else 'down'} in your last "
                            f"{SAME_LAST} videos. Start at {db} dB from now on?", "set": {"music_db": db}})
    now = p.brief.model_dump()
    return [s for s in out if s["id"] not in p.dismissed and any(now.get(k) != v for k, v in s["set"].items())]


def answer(suggestion_id: str, accept: bool) -> None:
    """Take over a suggestion as a new default, or never show it again."""
    s = next((x for x in suggestions() if x["id"] == suggestion_id), None)
    if s is None:
        raise KeyError(suggestion_id)
    p = prefs()
    if not accept:
        p.dismissed.append(suggestion_id)
    elif "name" in s["set"]:
        heard, right = s["set"]["name"]
        p.names[heard] = right
    else:
        p.brief = Brief.model_validate({**p.brief.model_dump(), **s["set"]})
    save_prefs(p)
