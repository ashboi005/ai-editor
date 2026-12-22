"""AI edit box: plain-language request -> a list of allowed operations -> applied deterministically.

The LLM never writes code or timestamps. It can only pick from the operations below,
referring to existing word / clip / layout / overlay ids; everything is validated before it
is applied, and the whole request is one undo step.
"""

from __future__ import annotations

import logging
from pathlib import Path

from editor import edits, history, llm
from editor import music as music_mod
from editor.edits import FRAMES, EditError, _load
from editor.job import Job
from editor.models import LAYOUTS, EditPlan, Role
from editor.pipeline import load_assets, plan_from_words
from editor.timeline import place_words

log = logging.getLogger(__name__)

OPS = ["cut", "restore", "caption", "frame", "hook", "layout", "zoom", "remove_layout",
       "add_image", "swap_image", "search_image", "remove_image", "music", "music_volume",
       "unsupported"]
WORD_OPS = ("cut", "restore", "caption", "frame")

SCHEMA = {
    "type": "object",
    "properties": {
        "ops": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "op": {"type": "string", "enum": OPS},
                    "ids": {"type": "array", "items": {"type": "integer"}},
                    "text": {"type": "string"},
                    "target": {"type": "string"},
                },
                "required": ["op", "ids", "text", "target"],
                "additionalProperties": False,
            },
        },
        "reply": {"type": "string"},
    },
    "required": ["ops", "reply"],
    "additionalProperties": False,
}

SYSTEM = """You are the edit assistant inside a short-form video editor. The user asks for a change in English or Hinglish; you answer ONLY with operations from this list.

Words:
- cut: remove words. ids = word ids to remove ("remove the part about X", "cut the first sentence").
- restore: bring back removed words. ids = word ids currently CUT.
- caption: change how ONE word appears in captions. ids = [word id], text = new caption text ("" hides that word's caption, e.g. stray letters of a misheard word). Audio doesn't change.
- hook: set the on-screen title shown in the first seconds. text = the hook ("" removes it).
Picture:
- frame: how a talk clip is framed. target = clip id, text = "fill" (crop) or "fitblur" (whole frame over blur).
- layout: show user media while words are spoken. ids = [first word id, last word id], text = cutaway | split | bubble | face, target = media clip id (a screenshot or screen recording; "" for face). cutaway = media full screen; split = media top, speaker bottom; bubble = media full screen + speaker in a circle; face = back to just the speaker (removes layouts on those words).
- zoom: punch-in on the speaker. ids = [first, last], text = zoom factor like "1.15" (1.05-1.3).
- remove_layout: target = layout id (s1, s2...).
Image cards (small pictures that pop up):
- add_image: ids = [first, last word id while it shows], target = "logo" (brand logo, text = brand name only; several logos in one card: comma-separated, "OpenAI, Claude, Gemini") or "photo" (text = specific image search like "PS6 console render") or a screenshot clip id (text = "").
- swap_image: show the next already-found option. target = overlay id (o1, o2...).
- search_image: find different images. target = overlay id, text = new search query (for a logo card, comma-separated names show several logos).
- remove_image: target = overlay id.
Music:
- music: text = a mood from the available list (switch to a track of that mood) | "next" (another track) | "off" | "on".
- music_volume: text = level in dB under the voice, from -40 (very quiet) to -6 (loud); default is -20. "quieter" = current-4, "louder" = current+4.
- unsupported: the request needs something not available (sound effects, animations, colour grading, new footage, text other than captions/hook). text = short explanation. Don't approximate it with other ops.

Transcript lines are: id<TAB>[clip]<TAB>t=<output seconds or CUT><TAB>caption text. Output seconds are positions in the current edit ("first 5 seconds" = kept words with t < 5).

Write all caption and hook text in Roman letters, never Devanagari.
Fields that don't apply to an op: ids = [], text = "", target = "".
Keep edits minimal and precise; never touch things the user didn't ask about.
reply: one short sentence telling the user what you changed (same language style they used)."""


def _context(job: Job) -> str:
    clips, words = _load(job)
    plan = job.load("plan.json", EditPlan)
    placed = {p.word.id: p for p in place_words(words, plan.ranges)}
    amap = load_assets(job)
    clip_lines = "\n".join(
        f"{c.id}: {c.role.value} frame={c.frame} {'landscape' if c.landscape else 'portrait'} "
        f"file={Path(c.src).name}" + (f" note={c.note}" if c.note else "") for c in clips)
    seg_lines = "\n".join(
        f"{s.id}: words {s.from_word}-{s.to_word} {s.layout}"
        + (f" media={s.media}" if s.media else "") + (f" zoom={s.zoom:g}" if s.zoom > 1 else "")
        for s in plan.segments) or "(none)"
    ov_lines = "\n".join(
        f"{o.id}: words {o.at_word}-{o.until_word} {o.kind} query='{o.query}' "
        f"showing={(amap[o.asset].title[:50] if o.asset in amap else 'nothing')!r} "
        f"options={len(o.candidates)} position={o.position}"
        for o in plan.overlays) or "(none)"
    m = plan.music
    music_line = (f"{'on' if m.enabled else 'off'}, track={m.track}, mood={m.mood}, volume={m.volume_db:g} dB"
                  if m else "off")
    word_lines = "\n".join(
        f"{w.id}\t[{w.clip}]\t{'t=' + format(placed[w.id].start, '.1f') if w.id in placed else 'CUT'}\t{w.shown}"
        for w in words)
    return (f"Clips:\n{clip_lines}\n\nLayouts:\n{seg_lines}\n\nImage cards:\n{ov_lines}\n\n"
            f"Music: {music_line}\nAvailable music moods: {', '.join(music_mod.moods()) or '(library empty)'}\n\n"
            f"Hook text: {plan.hook_text or '(none)'}\n\nTranscript:\n{word_lines}")


def validate(ops: list[dict], word_ids: set[int], clip_ids: set[str], *,
             media_ids: set[str] = frozenset(), still_ids: set[str] = frozenset(),
             seg_ids: set[str] = frozenset(), ov_ids: set[str] = frozenset()) -> tuple[list[dict], list[str]]:
    """Drop anything malformed. Returns (valid ops, notes about rejected/unsupported ones)."""
    good, notes = [], []
    for op in ops:
        kind = op.get("op")
        ids = [i for i in op.get("ids", []) if isinstance(i, int) and i in word_ids]
        text = str(op.get("text", "")).strip()
        target = str(op.get("target", "")).strip()
        if kind in ("cut", "restore") and ids:
            good.append({"op": kind, "ids": ids})
        elif kind == "caption" and len(ids) == 1:
            # Empty text hides that word's caption (the audio stays).
            good.append({"op": kind, "ids": ids, "text": text})
        elif kind == "frame" and target in clip_ids and text in FRAMES:
            good.append({"op": kind, "target": target, "text": text})
        elif kind == "hook":
            good.append({"op": kind, "text": text})
        elif kind == "layout" and ids and text in LAYOUTS and (text == "face" or target in media_ids):
            good.append({"op": kind, "ids": [min(ids), max(ids)], "text": text, "target": target})
        elif kind == "zoom" and ids:
            try:
                z = float(text)
            except ValueError:
                notes.append("Skipped a zoom without a number.")
                continue
            good.append({"op": kind, "ids": [min(ids), max(ids)], "text": f"{max(1.0, min(1.3, z)):.2f}"})
        elif kind == "remove_layout" and target in seg_ids:
            good.append({"op": kind, "target": target})
        elif kind == "add_image" and ids and ((target in ("logo", "photo") and text) or target in still_ids):
            good.append({"op": kind, "ids": [min(ids), max(ids)], "text": text, "target": target})
        elif kind in ("swap_image", "remove_image") and target in ov_ids:
            good.append({"op": kind, "target": target})
        elif kind == "search_image" and target in ov_ids and text:
            good.append({"op": kind, "target": target, "text": text})
        elif kind in ("music", "music_volume") and text:
            good.append({"op": kind, "text": text})
        elif kind == "unsupported":
            notes.append(text or "That isn't supported yet.")
        else:
            notes.append(f"Skipped an invalid '{kind}' operation.")
    return good, notes


def _volume(text: str, current: float) -> float:
    t = text.lower()
    if any(k in t for k in ("quiet", "lower", "down", "soft")):
        return current - 4
    if any(k in t for k in ("loud", "up", "higher")):
        return current + 4
    return float(t.replace("db", "").strip())


def _apply_one(job: Job, op: dict) -> None:
    kind, text, target = op["op"], op.get("text", ""), op.get("target", "")
    if kind == "hook":
        edits.set_hook(job, text)
    elif kind == "layout":
        edits.set_layout(job, *op["ids"], text, media=target or None)
    elif kind == "zoom":
        edits.set_layout(job, *op["ids"], "face", zoom=float(text))
    elif kind == "remove_layout":
        edits.remove_segment(job, target)
    elif kind == "add_image":
        if target in ("logo", "photo"):
            edits.add_overlay(job, *op["ids"], target, query=text)
        else:
            edits.add_overlay(job, *op["ids"], "image", media=target)
    elif kind == "swap_image":
        edits.next_asset(job, target)
    elif kind == "search_image":
        edits.requery(job, target, text)
    elif kind == "remove_image":
        edits.remove_overlay(job, target)
    elif kind == "music":
        t = text.lower()
        if t == "off":
            edits.set_music(job, enabled=False)
        elif t == "on":
            edits.set_music(job, enabled=True)
        elif t == "next":
            edits.set_music(job, next_track=True)
        else:
            edits.set_music(job, mood=text)
    elif kind == "music_volume":
        plan = job.load("plan.json", EditPlan)
        current = plan.music.volume_db if plan.music else -20.0
        try:
            vol = _volume(text, current)
        except ValueError:
            raise EditError(f"Didn't understand volume '{text}'.")
        edits.set_music(job, volume_db=vol)


def apply_ops(job: Job, ops: list[dict], label: str) -> list[str]:
    """Apply validated ops as ONE undo step. Returns notes for ops that couldn't be applied
    (e.g. no usable images found); the rest still go through."""
    notes: list[str] = []
    with job.lock, history.batch(job, label):
        word_ops = [o for o in ops if o["op"] in WORD_OPS]
        if word_ops:
            clips, words = _load(job)
            by_id = {w.id: w for w in words}
            history.snapshot(job, label)
            for op in word_ops:
                if op["op"] == "cut":
                    for i in op["ids"]:
                        by_id[i].cut, by_id[i].reason = True, "manual"
                elif op["op"] == "restore":
                    for i in op["ids"]:
                        by_id[i].cut, by_id[i].reason = False, None
                elif op["op"] == "caption":
                    by_id[op["ids"][0]].display = op["text"]
                elif op["op"] == "frame":
                    next(c for c in clips if c.id == op["target"]).frame = op["text"]
            job.save("words.json", words)
            job.save("clips.json", clips)
            plan_from_words(job, clips, words)
        for op in ops:
            if op["op"] in WORD_OPS:
                continue
            try:
                _apply_one(job, op)
            except EditError as e:
                notes.append(str(e))
    return notes


def ai_edit(job: Job, prompt: str) -> dict:
    prompt = prompt.strip()
    if not prompt:
        raise EditError("Type what you want changed.")
    if not llm.available():
        raise EditError("No LLM API key configured (add GROQ_API_KEY or GEMINI_API_KEY to .env).")
    clips, words = _load(job)
    plan = job.load("plan.json", EditPlan)
    data, provider = llm.complete_json(SYSTEM, f"{_context(job)}\n\nRequest: {prompt}", SCHEMA, "edit_ops")
    ops, notes = validate(
        data.get("ops", []), {w.id for w in words}, {c.id for c in clips},
        media_ids={c.id for c in clips if c.role != Role.talk},
        still_ids={c.id for c in clips if c.role == Role.still},
        seg_ids={s.id for s in plan.segments}, ov_ids={o.id for o in plan.overlays})
    reply = str(data.get("reply", "")).strip()
    changed = False
    if ops:
        before = len(history.entries(job))
        notes += apply_ops(job, ops, f"AI: {prompt[:60]}")
        changed = len(history.entries(job)) > before
    elif not notes:
        notes.append("I couldn't map that to a change - try being more specific.")
    return {"reply": reply, "ops": ops, "notes": notes, "provider": provider, "changed": changed}
