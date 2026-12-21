"""AI edit box: plain-language request -> a list of allowed operations -> applied deterministically.

The LLM never writes code or timestamps. It can only pick from the operations below,
referring to existing word ids and clip ids; everything is validated before it is applied,
and the whole request is one undo step.
"""

from __future__ import annotations

from pathlib import Path

from editor import history, llm
from editor.edits import FRAMES, EditError, _load
from editor.job import Job
from editor.models import EditPlan
from editor.pipeline import plan_from_words
from editor.timeline import place_words

# Operations available now. Later milestones add: swap_asset, add_overlay, set_music, ...
OPS = ["cut", "restore", "caption", "frame", "hook", "unsupported"]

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
                    "clip": {"type": "string"},
                },
                "required": ["op", "ids", "text", "clip"],
                "additionalProperties": False,
            },
        },
        "reply": {"type": "string"},
    },
    "required": ["ops", "reply"],
    "additionalProperties": False,
}

SYSTEM = """You are the edit assistant inside a short-form video editor. The user asks for a change in English or Hinglish; you answer ONLY with operations from this list:

- cut: remove words. ids = word ids to remove. Use for "remove the part about X", "cut the first sentence", "delete 'basically'".
- restore: bring back removed words. ids = word ids currently CUT.
- caption: change how a word appears in captions. ids = [one word id], text = new caption text for that word (fix spelling, casing, Roman Hinglish). The spoken audio does not change.
- frame: change how a clip is framed. clip = clip id, text = "fill" (crop to fill the vertical frame) or "fitblur" (show the whole frame over a blurred background; best for screen recordings).
- hook: set the on-screen hook/title text. text = the hook.
- unsupported: the request needs something not available yet (music, images/overlays, sound effects, zooms, colour changes, adding new footage). text = short explanation. Do not approximate it with other ops.

Transcript lines are: id<TAB>[clip]<TAB>t=<output seconds or CUT><TAB>caption text. Output seconds are positions in the current edit, so "first 5 seconds" means kept words with t < 5.

Fields that don't apply to an op: ids = [], text = "", clip = "".
Keep edits minimal and precise. Never cut words the user didn't ask about.
reply: one short sentence telling the user what you changed (same language style they used)."""


def _context(job: Job) -> str:
    clips, words = _load(job)
    plan = job.load("plan.json", EditPlan)
    placed = {p.word.id: p for p in place_words(words, plan.ranges)}
    clip_lines = "\n".join(f"{c.id}: role={c.role.value} frame={c.frame} "
                           f"{'landscape' if c.landscape else 'portrait'} file={Path(c.src).name}"
                           + (f" note={c.note}" if c.note else "") for c in clips)
    word_lines = "\n".join(
        f"{w.id}\t[{w.clip}]\t{'t=' + format(placed[w.id].start, '.1f') if w.id in placed else 'CUT'}\t{w.shown}"
        for w in words)
    return (f"Clips:\n{clip_lines}\n\nHook text: {plan.hook_text or '(none)'}\n\n"
            f"Transcript:\n{word_lines}")


def validate(ops: list[dict], word_ids: set[int], clip_ids: set[str]) -> tuple[list[dict], list[str]]:
    """Drop anything malformed. Returns (valid ops, notes about rejected/unsupported ones)."""
    good, notes = [], []
    for op in ops:
        kind = op.get("op")
        ids = [i for i in op.get("ids", []) if isinstance(i, int) and i in word_ids]
        text = str(op.get("text", "")).strip()
        clip = str(op.get("clip", "")).strip()
        if kind in ("cut", "restore") and ids:
            good.append({"op": kind, "ids": ids})
        elif kind == "caption" and len(ids) == 1 and text:
            good.append({"op": kind, "ids": ids, "text": text})
        elif kind == "frame" and clip in clip_ids and text in FRAMES:
            good.append({"op": kind, "clip": clip, "text": text})
        elif kind == "hook":
            good.append({"op": kind, "text": text})
        elif kind == "unsupported":
            notes.append(text or "That isn't supported yet.")
        else:
            notes.append(f"Skipped an invalid '{kind}' operation.")
    return good, notes


def apply_ops(job: Job, ops: list[dict], label: str) -> EditPlan:
    """Apply validated ops as ONE undo step."""
    with job.lock:
        clips, words = _load(job)
        by_id = {w.id: w for w in words}
        history.snapshot(job, label)
        hook = None
        for op in ops:
            if op["op"] == "cut":
                for i in op["ids"]:
                    by_id[i].cut, by_id[i].reason = True, "manual"
            elif op["op"] == "restore":
                for i in op["ids"]:
                    by_id[i].cut, by_id[i].reason = False, None
            elif op["op"] == "caption":
                by_id[op["ids"][0]].display = op["text"]
            elif op["op"] == "frame":
                next(c for c in clips if c.id == op["clip"]).frame = op["text"]
            elif op["op"] == "hook":
                hook = op["text"]
        job.save("words.json", words)
        job.save("clips.json", clips)
        plan = plan_from_words(job, clips, words)
        if hook is not None:
            plan.hook_text = hook or None
            job.save("plan.json", plan)
        return plan


def ai_edit(job: Job, prompt: str) -> dict:
    prompt = prompt.strip()
    if not prompt:
        raise EditError("Type what you want changed.")
    if not llm.available():
        raise EditError("No LLM API key configured (add GROQ_API_KEY or GEMINI_API_KEY to config/.env).")
    clips, words = _load(job)
    data, provider = llm.complete_json(SYSTEM, f"{_context(job)}\n\nRequest: {prompt}", SCHEMA, "edit_ops")
    ops, notes = validate(data.get("ops", []), {w.id for w in words}, {c.id for c in clips})
    reply = str(data.get("reply", "")).strip()
    if ops:
        apply_ops(job, ops, f"AI: {prompt[:60]}")
    elif not notes:
        notes.append("I couldn't map that to a change - try being more specific.")
    return {"reply": reply, "ops": ops, "notes": notes, "provider": provider, "changed": bool(ops)}
