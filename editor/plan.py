"""LLM pass #2: the visual edit plan (layouts, image overlays, zooms, music mood, hook).

The LLM only picks word ids, layout names, clip ids and search queries. Everything is
validated here; a deterministic fallback produces a sensible plan with no LLM at all.
"""

from __future__ import annotations

import logging
import math
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from editor import agy, assets, llm, picker, sfx
from editor import music as music_mod
from editor.brief import IMAGE_RATE, SOUND_RATE, Brief, wishes
from editor.clean import norm
from editor.config import settings
from editor.job import Job
from editor import zoom as zooming
from editor.models import LAYOUTS, ZOOM_STYLES, Asset, Clip, EditPlan, Music, Overlay, Role, Segment, Sound, Word
from editor.timeline import place_words, total

log = logging.getLogger(__name__)

SOUND_GAP_S = 1.5      # sound effects are at least this far apart

SCHEMA = {
    "type": "object",
    "properties": {
        "segments": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "from_word": {"type": "integer"}, "to_word": {"type": "integer"},
                "layout": {"type": "string", "enum": list(LAYOUTS)},
                "media": {"type": "string"}, "start": {"type": "number"}, "zoom": {"type": "number"}, "zoom_style": {"type": "string", "enum": ["smooth", "impact", "slow_in"]},
            },
            "required": ["from_word", "to_word", "layout", "media", "start", "zoom", "zoom_style"],
            "additionalProperties": False}},
        "overlays": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "at_word": {"type": "integer"}, "until_word": {"type": "integer"},
                "kind": {"type": "string", "enum": ["logo", "photo", "image"]},
                "query": {"type": "string"}, "media": {"type": "string"},
                "position": {"type": "string", "enum": ["top", "center"]},
            },
            "required": ["at_word", "until_word", "kind", "query", "media", "position"],
            "additionalProperties": False}},
        "music": {"type": "object",
                  "properties": {"mood": {"type": "string"},
                                 "energy": {"type": "string", "enum": ["low", "medium", "high"]}},
                  "required": ["mood", "energy"], "additionalProperties": False},
        "sounds": {"type": "array", "items": {
            "type": "object",
            "properties": {"at_word": {"type": "integer"}, "sound": {"type": "string"}},
            "required": ["at_word", "sound"], "additionalProperties": False}},
        "hooks": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["segments", "overlays", "music", "sounds", "hooks"],
    "additionalProperties": False,
}

SYSTEM = """You plan the visuals for a short vertical video (YouTube Shorts / Reels) about tech news or gaming, spoken in Hinglish. The cuts and captions are already done; you decide what is shown on screen.

Input: the kept transcript as lines "id<TAB>t=<seconds><TAB>word", the user's own media (screenshots, screen recordings) and the available music moods.

Return:
- segments: layout changes over word ranges (inclusive ids). Layouts:
  * cutaway: the user's media fills the screen while they keep talking (voice continues). Use for screenshots and screen recordings when the speaker refers to them.
  * split: media on top, speaker below. Good for longer explanations of what's on screen.
  * bubble: media full screen with the speaker in a small circle. Good for demos/gameplay.
  * face: speaker only, used ONLY to add a zoom (zoom 1.1-1.25) on an emphatic line.
  media = a clip id from the media list ("" for face). zoom = 1.0 unless it's a zoom.
  start = the second of a video at which it begins to play (0 = its beginning; 0 for pictures).
  zoom_style: smooth = glides in within half a second, holds, glides out (use this for nearly all) | impact = fast punch-in, only for a punchline or shock of 1-6 words | slow_in = slow push over one whole tense or emotional sentence. A zoom covers a full phrase of at least 1.2 s.
  Every item under "User media" should appear at least once, near where it's relevant (use file names and notes). Segments 2-6 s long, never overlapping. Zooms: as often as the creator's wishes say.
- overlays: small image cards that pop up while a thing is mentioned (1.5-4 s):
  * logo: brand/company/console/game logo when the brand is named. query = the brand name only, e.g. "PlayStation", "NVIDIA", "Xbox".
    When several brands are named together, or the speaker means a whole category ("AI tools", "consoles"), never pick one brand for it: query = 2-4 brand names separated by commas, e.g. "OpenAI, Claude, Gemini" or "PlayStation, Xbox, Nintendo". They appear side by side in one card.
  * photo: a product, device or news visual. query = a specific web image search, e.g. "PS6 console leaked render 2026", "RTX 5090 graphics card".
  * image: show one of the user's screenshots or own images as a card instead of a cutaway; media = its clip id, query = "".
  media = "" for logo/photo. position: "top" normally, "center" during a cutaway-free stretch with nothing at the top.
  Go through the whole transcript in order and make a card for EVERY specific product, device, app, service or brand the speaker names (their laptop, phone, MacBook, each tool they use) and for each category that has well-known brands. These cards are what makes the video interesting, so don't skip nameable things; do skip abstract ideas ("time", "setup", "job", "editing").
  at_word..until_word must be the exact words where the thing is NAMED, never later. If the speaker corrects a name ("Groq, not Grok"), show only the one they mean. Transcription can garble names ("ESO Predator" = Acer Predator): search for the real product.
  As many as the creator's wishes say (if two are too close, keep the more visual one), none during the first 1.5 s, none overlapping each other or a cutaway/split/bubble. Don't repeat the same card.
- music: mood = one of the available moods ("" if none fit or the list is empty), energy = low|medium|high.
- sounds: short sound effects from the "Sound effects" list (empty if there are none). sound = the exact file name, at_word = the word whose beginning it plays on. They underline something that happens at that moment: a picture coming in (the from_word of a segment, the at_word of a card), a zoom, a punchline, a reveal. Go by what each one is for; the creator's own notes on a sound win. Vary them, and never put one where nothing happens.
- hooks: 3 different options for the on-screen title of the first seconds, best first: one that states the payoff, one question, one bold claim. Each 3-7 punchy words, same language style as the speaker (Hinglish in Roman letters ok, never Devanagari, no emojis, no clickbait lies).

"The creator's own images" (ids i1, i2 ...) were picked by hand for this video, so they come before anything from the web: wherever one shows what is being said, use it instead of a logo or photo search. Use every one that fits a moment, at the exact words it belongs to (compare what it shows with what is said: names, numbers, claims), each only once, and leave out those that fit nowhere. Something to read (headline, web page, chart, table, app screenshot, post) is unreadable as a small card, so it always goes into a segment, 2.5-5 s long: cutaway, or split if it's landscape and the face matters there. Software zooms in on its headline or number by itself (zoom = 1.0). Only a product photo, logo or picture without text to read can be an image card.

"The creator's own b-roll" (ids v1, v2 ...) are videos picked the same way; they play without sound under the creator's voice. "shows" says what happens when. Use each where it fits what is said (cutaway normally, split or bubble when the face matters), 2-8 s long and not longer than what is left of the video after start. start = the second where the fitting moment begins. The same video may be used again with another moment of it.

The creator's wishes come first: where they conflict with the guidelines above, follow the wishes.
Use only ids that appear in the transcript."""


def _context(clips: list[Clip], words: list[Word], plan: EditPlan, brief: Brief) -> str:
    placed = place_words(words, plan.ranges)
    tlines = "\n".join(f"{p.word.id}\tt={p.start:.1f}\t{p.word.shown}" for p in placed)
    media = [c for c in clips if c.role != Role.talk]
    mlines = "\n".join(
        f"{c.id}: {'screenshot' if c.role == Role.still else 'screen recording'} "
        f"{'landscape' if c.landscape else 'portrait'}"
        + (f" {c.duration:.0f}s" if c.role == Role.broll else "")
        + f" file={Path(c.src).name}" + (f" note={c.note}" if c.note else "")
        for c in media if not c.pool) or "(none)"
    if rolls := [c for c in media if c.pool and c.role == Role.broll]:
        mlines += "\n\nThe creator's own b-roll:\n" + "\n".join(
            f"{c.id}: {'landscape' if c.landscape else 'portrait'} {c.duration:.1f}s file={c.src}" + (f" shows: {c.about}" if c.about else "") for c in rolls)
    if own := [c for c in media if c.pool and c.role == Role.still]:
        mlines += "\n\nThe creator's own images:\n" + "\n".join(
            f"{c.id}: {'landscape' if c.landscape else 'portrait'} file={c.src}" + (f" shows: {c.about}" if c.about else "") for c in own)
    moods = ", ".join(music_mod.moods()) or "(no music library)"
    effects = sfx.listing() if brief.sounds != "none" else ""
    return (f"{wishes(brief)}\n\nVideo length: {total(plan.ranges):.1f}s\n\nUser media:\n{mlines}\n\n"
            f"Music moods: {moods}\n\nSound effects:\n{effects or '(none)'}\n\nTranscript:\n{tlines}")


def validate(data: dict, clips: list[Clip], words: list[Word], plan: EditPlan,
             brief: Brief | None = None) -> EditPlan:
    """Turn raw LLM output into safe segments/overlays on the plan (in place) and return it."""
    brief = brief or Brief()
    kept = {w.id for w in words if not w.cut}
    by_id = {c.id: c for c in clips}
    length = total(plan.ranges)
    placed = {p.word.id: p for p in place_words(words, plan.ranges)}

    def ok_range(a, b) -> bool:
        return isinstance(a, int) and isinstance(b, int) and a <= b and a in kept and b in kept

    segs: list[Segment] = []
    taken: list[tuple[int, int]] = []
    v = settings().video
    # A page or a chart as a small card can't be read: full screen instead.
    large = [o for o in data.get("overlays", []) if o.get("kind") == "image" and (c := by_id.get(o.get("media") or "")) and c.reads]
    for i, s in enumerate(data.get("segments", []) + [{"from_word": o.get("at_word"), "to_word": o.get("until_word"), "layout": "cutaway",
                                                       "media": o["media"], "zoom": 1.0} for o in large]):
        a, b, lay = s.get("from_word"), s.get("to_word"), s.get("layout")
        if not ok_range(a, b) or lay not in LAYOUTS or any(not (b < x or a > y) for x, y in taken):
            continue
        media = s.get("media") or None
        if lay != "face":
            c = by_id.get(media or "")
            if c is None or c.role == Role.talk:
                continue
            lay = zooming.legible(c, lay, v.width, v.height)
        zoom = float(s.get("zoom") or 1.0)
        zoom = 1.0 if (lay != "face" and zoom < 1.05) or brief.zooms == "none" else max(1.0, min(1.4, zoom))
        if lay == "face" and zoom == 1.0:
            continue  # a face segment without zoom does nothing
        synced = bool(lay != "face" and by_id[media].sync_to)
        segs.append(Segment(id=f"s{i + 1}", from_word=a, to_word=b, layout=lay,
                            media=media if lay != "face" else None, zoom=zoom, synced=synced,
                            media_start=by_id[media].start_for(s.get("start"), placed[b].end - placed[a].start)
                            if lay != "face" and by_id[media].pool and a in placed and b in placed else 0.0,
                            zoom_style=s.get("zoom_style") if s.get("zoom_style") in ZOOM_STYLES else "smooth"))
        taken.append((a, b))
        if lay != "face" and zoom == 1.0 and brief.zooms != "none" and (near := zooming.closeup(by_id[media], lay, v.width, v.height)):
            segs[-1].zoom, segs[-1].zoom_at = near

    max_n = max(1, int(length * IMAGE_RATE[brief.images])) if brief.images != "none" else 0
    ovs: list[Overlay] = []
    last_end = -1.0
    for i, o in enumerate(sorted(data.get("overlays", []), key=lambda o: o.get("at_word", 0))):
        a, b, kind = o.get("at_word"), o.get("until_word"), o.get("kind")
        if not ok_range(a, b) or kind not in ("logo", "photo", "image") or len(ovs) >= max_n or o in large:
            continue
        start = placed[a].start if a in placed else 0
        if start < 1.0 or start < last_end + 1.0:
            continue
        # Don't stack a card on top of a full-screen layout.
        if any(not (b < s.from_word or a > s.to_word) for s in segs if s.layout != "face"):
            continue
        query, media = (o.get("query") or "").strip(), (o.get("media") or "").strip()
        if kind == "image":
            c = by_id.get(media)
            if c is None or c.role != Role.still:
                continue
        elif not query:
            continue
        if kind == "logo":
            query = generic_ai(query, [p.word.shown for p in placed.values() if a - 8 <= p.word.id <= b + 8],
                               [p.word.shown for p in placed.values() if a - 1 <= p.word.id <= b + 1])
        ovs.append(Overlay(id=f"o{i + 1}", at_word=a, until_word=b, kind=kind, query=query[:100],
                           position=o.get("position") if o.get("position") in ("top", "center") else "top"))
        ovs[-1].candidates = [media] if kind == "image" else []  # resolved to an asset id later
        last_end = placed[b].end if b in placed else start
    plan.segments, plan.overlays = segs, ovs

    plan.sounds = []
    for s in sorted((s for s in data.get("sounds") or [] if isinstance(s.get("at_word"), int)), key=lambda s: s["at_word"]):
        p, e = placed.get(s["at_word"]), sfx.find(str(s.get("sound") or ""))
        if p and e and len(plan.sounds) < math.ceil(length * SOUND_RATE[brief.sounds]) and (
                not plan.sounds or p.start - placed[last].start >= SOUND_GAP_S):
            plan.sounds.append(Sound(id=f"e{len(plan.sounds) + 1}", file=e.file, clip=p.word.clip, t=p.word.start))
            last = p.word.id

    hooks = [str(h).strip()[:60] for h in data.get("hooks") or [data.get("hook") or ""] if str(h).strip()][:3]
    plan.hook_options = hooks or plan.hook_options
    plan.hook_text = hooks[0] if hooks else plan.hook_text
    m = data.get("music") or {}
    plan.music = Music(mood=str(m.get("mood") or ""), energy=m.get("energy") or "medium", track=None)
    return plan


def generic_ai(query: str, nearby: list[str], covered: list[str]) -> str:
    """The speaker said "AI" in general but one company's logo was picked: show several."""
    q = " ".join(query.lower().split())
    said = " ".join(norm(w) for w in nearby).replace(" ", "")
    if q == "ai" or (q in assets.AI_BRANDS and "ai" in {norm(w) for w in covered}
                     and q.replace(" ", "") not in said and assets.AI_BRANDS[q] not in said):
        return assets.GENERIC_AI
    return query


def fallback(clips: list[Clip], words: list[Word], plan: EditPlan) -> EditPlan:
    """No LLM: show each user media item once as a ~3 s cutaway, spread across the video."""
    media = [c for c in clips if c.role != Role.talk and not c.pool]
    placed = place_words(words, plan.ranges)
    if media and placed:
        length = total(plan.ranges)
        segs = []
        for k, c in enumerate(media):
            target = length * (k + 1) / (len(media) + 1)
            idx = min(range(len(placed)), key=lambda i: abs(placed[i].start - target))
            end = idx
            while end + 1 < len(placed) and placed[end + 1].end - placed[idx].start < 3.0:
                end += 1
            a, b = placed[idx].word.id, placed[end].word.id
            if segs and a <= segs[-1].to_word:
                continue
            segs.append(Segment(id=f"s{k + 1}", from_word=a, to_word=b, layout="cutaway", media=c.id,
                                synced=bool(c.sync_to)))
        plan.segments = segs
    plan.music = Music(mood="", energy="medium")
    return plan


def place_unused(clips: list[Clip], words: list[Word], plan: EditPlan) -> None:
    """Every uploaded screenshot / recording should appear: give any the LLM skipped a ~3 s
    cutaway in the largest gap between existing layouts."""
    used = {s.media for s in plan.segments} | {c for o in plan.overlays for c in o.candidates}
    missing = [c for c in clips if c.role != Role.talk and not c.pool and c.id not in used]
    if not missing:
        return
    placed = place_words(words, plan.ranges)
    if not placed:
        return
    busy = [(s.from_word, s.to_word) for s in plan.segments] + \
           [(o.at_word, o.until_word) for o in plan.overlays]
    for c in missing:
        free = [p for p in placed if p.start > 1.0 and
                not any(a - 2 <= p.word.id <= b + 2 for a, b in busy)]
        if not free:
            break
        # Start of the longest run of free consecutive words.
        runs, run = [], [free[0]]
        for p in free[1:]:
            if p.word.id == run[-1].word.id + 1:
                run.append(p)
            else:
                runs.append(run)
                run = [p]
        runs.append(run)
        best = max(runs, key=lambda r: r[-1].end - r[0].start)
        end = 0
        while end + 1 < len(best) and best[end + 1].end - best[0].start < 3.0:
            end += 1
        a, b = best[0].word.id, best[end].word.id
        sid = f"s{len(plan.segments) + 1}"
        while any(s.id == sid for s in plan.segments):
            sid += "x"
        plan.segments.append(Segment(id=sid, from_word=a, to_word=b, layout="cutaway", media=c.id,
                                     synced=bool(c.sync_to)))
        busy.append((a, b))
    plan.segments.sort(key=lambda s: s.from_word)


def ask_planner(job: Job, context: str) -> tuple[dict, str]:
    """Antigravity (your sign-in) when it's there: it finds far more of the products being named
    than the fast API models, which are the fallback."""
    c = settings().get("plan") or {}
    if c.get("use_agy", True) and agy.exe():
        try:
            return agy.ask("Read instructions.md, then context.md, both in the current folder. "
                           "Answer with the JSON object described in instructions.md.",
                           SYSTEM, context, SCHEMA, job.dir / "review" / "plan",
                           model=c.get("agy_model", "gemini-helium-low"), timeout=int(c.get("agy_timeout", 120)))
        except llm.LLMUnavailable as e:
            log.warning("Antigravity planner failed, using the API models: %s", e)
    return llm.complete_json(SYSTEM, context, SCHEMA, "visual_plan")


def make_plan(job: Job, clips: list[Clip], words: list[Word], plan: EditPlan,
              use_llm: bool = True, brief: Brief | None = None) -> tuple[EditPlan, str]:
    """Fill segments/overlays/music/hook. Returns (plan, provider or 'rules'). Whatever the user
    already put there while checking the cut stays."""
    brief = brief or Brief()
    provider = "rules"
    mine = plan.model_copy(deep=True)
    if use_llm and llm.available():
        try:
            data, provider = ask_planner(job, _context(clips, words, plan, brief))
            validate(data, clips, words, plan, brief)
            place_unused(clips, words, plan)
        except llm.LLMUnavailable as e:
            log.warning("Visual plan via LLM failed, using rules: %s", e)
            fallback(clips, words, plan)
            provider = "rules"
    else:
        fallback(clips, words, plan)
    _keep_mine(plan, mine)
    if not (mine.music and mine.music.track):
        wanted_music(plan, brief)
    return plan, provider


def _keep_mine(plan: EditPlan, mine: EditPlan) -> None:
    """Merge layouts, cards, hook and music the user set by hand over the planner's."""
    busy = [(s.from_word, s.to_word) for s in mine.segments] + [(o.at_word, o.until_word) for o in mine.overlays]

    def free(a: int, b: int) -> bool:
        return not any(a <= y and x <= b for x, y in busy)
    shown = {s.media for s in mine.segments if s.media}
    if mine.segments:
        plan.segments = [s for s in plan.segments if free(s.from_word, s.to_word) and s.media not in shown]
    for i, s in enumerate(plan.segments if mine.segments else [], start=1):
        s.id = f"s{len(mine.segments) + 100 + i}"
    plan.segments = sorted(plan.segments + mine.segments, key=lambda s: s.from_word)
    cards = [o for o in plan.overlays if free(o.at_word, o.until_word)] if busy else plan.overlays
    plan.overlays = sorted(cards + mine.overlays, key=lambda o: o.at_word)
    plan.hook_text = mine.hook_text or plan.hook_text
    if mine.music and mine.music.track:
        plan.music = mine.music
    plan.sounds = mine.sounds or plan.sounds


def keep_meanwhile(plan: EditPlan, start: EditPlan, now: EditPlan) -> EditPlan:
    """The user went on editing while the planner turned `start` into `plan`, which made `now` out of
    the same `start`. What they changed wins, the planner's work fills in the rest."""
    plan, out = plan.model_copy(deep=True), now.model_copy(deep=True)     # cuts, captions, pace, style: theirs
    out.hook_options = plan.hook_options
    if now.hook_text == start.hook_text:
        out.hook_text = plan.hook_text
    if now.music == start.music:
        out.music = plan.music
    if now.sounds == start.sounds:
        out.sounds = plan.sounds
    if (now.segments, now.overlays) == (start.segments, start.overlays):
        out.segments, out.overlays = plan.segments, plan.overlays
        return out

    def span(o: Overlay) -> tuple[int, int]:
        return o.at_word, o.until_word
    busy = [(s.from_word, s.to_word) for p in (start, now) for s in p.segments] + [span(o) for p in (start, now) for o in p.overlays]

    def free(a: int, b: int) -> bool:
        return not any(a <= y and x <= b for x, y in busy)
    shown = {s.media for s in now.segments if s.media}
    segments = [s for s in plan.segments if free(s.from_word, s.to_word) and s.media not in shown]
    cards = [o for o in plan.overlays if free(*span(o))]
    # A card from before that they left alone may have got its picture by now.
    before, done = {span(o): o for o in start.overlays}, {span(o): o for o in plan.overlays}
    mine = [done.get(span(o), o) if before.get(span(o)) == o else o for o in out.overlays]
    for prefix, new, theirs in (("s", segments, out.segments), ("o", cards, mine)):
        taken = {x.id for x in theirs}
        n = max((int(x.id[1:]) for x in [*new, *theirs] if x.id[1:].isdigit()), default=0)
        for x in new:
            if x.id in taken:
                n += 1
                x.id = f"{prefix}{n}"
    out.segments = sorted(out.segments + segments, key=lambda s: s.from_word)
    out.overlays = sorted(mine + cards, key=lambda o: o.at_word)
    return out


def wanted_music(plan: EditPlan, brief: Brief) -> None:
    """Music the way the brief asks: a certain song, off, or a fitting one."""
    choose_music(plan)
    track = next((t for t in music_mod.load_manifest() if t.file == brief.music
                  and (music_mod.music_dir() / t.file).exists()), None)
    if track:
        plan.music = Music(mood=track.mood, energy=track.energy, track=track.file,
                           offset=music_mod.start_for(track, total(plan.ranges)))
    if plan.music:
        plan.music.volume_db = brief.music_db
        plan.music.enabled = brief.music != "off"


def choose_music(plan: EditPlan, exclude: str | None = None) -> None:
    want = plan.music or Music()
    music_mod.refresh()
    picked = music_mod.pick(want.mood, want.energy, total(plan.ranges), exclude=exclude)
    if picked:
        picked.volume_db = want.volume_db
        plan.music = picked
    elif plan.music:
        plan.music.track = None


def _search(job: Job, ov: Overlay, query: str | None = None) -> list[Asset]:
    try:
        return assets.fetch(job, ov, query, keep=picker.pool())
    except Exception as e:  # noqa: BLE001 - a failed image search must never fail the job
        log.warning("Asset search failed for %r: %s", query or ov.query, e)
        return []


CARDS_PER_LOOK = 4      # one sheet of images per AI session; the sessions run side by side


def resolve_assets(job: Job, clips: list[Clip], plan: EditPlan, words: list[Word] = ()) -> None:
    """Download candidates for every overlay that has none yet (network) and pick by looking at them.
    Nothing here depends on another card, so groups of cards are searched and judged side by side."""
    by_id = {c.id: c for c in clips}
    todo = []
    for ov in plan.overlays:
        if ov.asset:
            continue
        if ov.kind != "image":
            todo.append(ov)
        elif ov.candidates and (c := by_id.get(ov.candidates[0])) is not None:
            a = assets.from_clip(job, ov, c)
            ov.candidates, ov.asset = [a.id], a.id
    if not todo:
        return
    lock, done = threading.Lock(), 0

    def say(finished: int = 0) -> None:
        nonlocal done
        with lock:
            done += finished
            job.set_status("processing", "assets", f"Finding images and picking the best: {done} of {len(todo)} cards done "
                                                   "(can take a minute or two)")

    def said(ov: Overlay) -> str:
        return " ".join(w.shown for w in words if not w.cut and ov.at_word - 8 <= w.id <= ov.until_word + 4)

    def group(cards: list[Overlay]) -> None:
        _find_and_pick(job, cards, said)
        say(len(cards))
    say()
    groups = [todo[i:i + CARDS_PER_LOOK] for i in range(0, len(todo), CARDS_PER_LOOK)]
    with ThreadPoolExecutor(5) as pool:
        list(pool.map(group, groups))


def _find_and_pick(job: Job, cards: list[Overlay], said) -> None:
    keep = settings().assets.per_overlay
    queries: dict[str, str | None] = {ov.id: None for ov in cards}      # None = the card's own query
    found: dict[str, list[Asset]] = {}
    for last in (False, True):
        with ThreadPoolExecutor(CARDS_PER_LOOK) as pool:
            got = dict(zip(queries, pool.map(lambda ov: _search(job, ov, queries[ov.id]),
                                             [ov for ov in cards if ov.id in queries])))
        # A second search that brings nothing new leaves the card empty: what it had was wrong.
        look = [ov for ov in cards if got.get(ov.id) or (ov.id in queries and not last)]
        found |= {ov.id: got[ov.id] for ov in look}
        choices = picker.choose(job, [picker.Card(ov, found[ov.id], said(ov)) for ov in look])
        queries = {}
        for ov in look:
            c = choices.get(ov.id)
            if c is not None and not c.order:
                # Nothing shows the right thing: one better search, else no image rather than a wrong one.
                log.info("No fitting image for %r", ov.query)
                ov.candidates, ov.asset = [a.id for a in found[ov.id]][:keep], None
                if c.search and not last:
                    queries[ov.id] = c.search
                continue
            order = (c.order if c else found[ov.id])[:keep]
            ov.candidates = [a.id for a in order]
            ov.asset = order[0].id if order else None
        if not queries:
            break
