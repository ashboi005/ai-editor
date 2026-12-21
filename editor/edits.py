"""Edits to a job's state, shared by the web UI, the AI edit box and the CLI.

Every edit: take an undo snapshot -> change words/clips/plan -> rebuild the plan.
Nothing here renders; callers queue a preview render afterwards.
"""

from __future__ import annotations

from pathlib import Path

from editor import history
from editor.job import Job
from editor.models import Clip, EditPlan, Word
from editor.pipeline import latest_output, plan_from_words
from editor.timeline import place_words, total

FRAMES = {"fill", "fitblur"}


class EditError(ValueError):
    pass


def _load(job: Job) -> tuple[list[Clip], list[Word]]:
    if not job.has("words.json"):
        raise EditError("This job hasn't finished processing yet.")
    return job.load("clips.json", list[Clip]), job.load("words.json", list[Word])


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
        job.save("words.json", words)
        return plan_from_words(job, clips, words)


def set_frame(job: Job, clip_id: str, frame: str, label: str | None = None) -> EditPlan:
    if frame not in FRAMES:
        raise EditError(f"Unknown frame '{frame}' (use fill or fitblur)")
    with job.lock:
        clips, words = _load(job)
        clip = next((c for c in clips if c.id == clip_id), None)
        if clip is None:
            raise EditError(f"No clip {clip_id}")
        history.snapshot(job, label or f"Frame {clip_id} -> {frame}")
        clip.frame = frame
        job.save("clips.json", clips)
        return plan_from_words(job, clips, words)


def set_hook(job: Job, text: str, label: str = "Hook text") -> EditPlan:
    with job.lock:
        history.snapshot(job, label)
        plan = job.load("plan.json", EditPlan)
        plan.hook_text = text.strip() or None
        job.save("plan.json", plan)
        return plan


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


def ui_state(job: Job) -> dict:
    """Everything the editor page needs in one response."""
    status = job.status()
    out: dict = {"id": job.id, "status": status, "history": len(history.entries(job))}
    if job.has("clips.json"):
        clips = job.load("clips.json", list[Clip])
        out["clips"] = [{"id": c.id, "name": Path(c.src).name, "role": c.role.value,
                         "frame": c.frame, "landscape": c.landscape, "duration": round(c.duration, 2),
                         "note": c.note} for c in clips]
    if job.has("words.json") and job.has("plan.json"):
        words = job.load("words.json", list[Word])
        plan = job.load("plan.json", EditPlan)
        placed = {p.word.id: p for p in place_words(words, plan.ranges)}
        out["words"] = [{"id": w.id, "clip": w.clip, "text": w.text, "display": w.display,
                         "cut": w.cut, "reason": w.reason,
                         "t": round(placed[w.id].start, 3) if w.id in placed else None,
                         "te": round(placed[w.id].end, 3) if w.id in placed else None}
                        for w in words]
        out["plan"] = {"version": plan.version, "duration": round(total(plan.ranges), 2),
                       "cuts": len(plan.ranges), "hook_text": plan.hook_text}
    for q in ("preview", "final"):
        f = latest_output(job, q)
        if f is not None:
            out[q] = {"url": f"/jobs/{job.id}/out/{f.name}?v={int(f.stat().st_mtime)}",
                      "version": status.get(f"{q}_version"), "mb": round(f.stat().st_size / 1e6, 1)}
    if job.has("stats.json"):
        out["stats"] = job.load("stats.json", dict)
    return out
