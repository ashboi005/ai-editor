"""Stage orchestration. Every stage writes JSON into the job folder so any stage can be re-run."""

from __future__ import annotations

import logging
import time
from collections import Counter
from pathlib import Path

from editor import captions as cap
from editor import llm, polish
from editor.clean import clean, kept_ranges
from editor.config import settings
from editor.ingest import ingest
from editor.job import Job
from editor.models import Clip, EditPlan, Role, Word
from editor.render import render, snap
from editor.timeline import place_words, total
from editor.transcribe import transcribe

log = logging.getLogger(__name__)


def plan_from_words(job: Job, clips: list[Clip], words: list[Word],
                    keep_together: list[list[int]] | None = None) -> EditPlan:
    """Rebuild ranges and caption groups from the (edited) word list."""
    prev = job.load("plan.json", EditPlan) if job.has("plan.json") else None
    kt = keep_together if keep_together is not None else (prev.keep_together if prev else [])
    ranges = snap(kept_ranges(words, clips), settings().video.fps)
    placed = place_words(words, ranges)
    plan = EditPlan(
        version=(prev.version + 1) if prev else 1,
        ranges=ranges,
        captions=cap.group(placed, kt),
        keep_together=kt,
        overlays=prev.overlays if prev else [],
        music=prev.music if prev else None,
        hook_text=prev.hook_text if prev else None,
    )
    job.save("plan.json", plan)
    return plan


def render_job(job: Job, quality: str = "preview") -> Path:
    clips = job.load("clips.json", list[Clip])
    words = job.load("words.json", list[Word])
    plan = job.load("plan.json", EditPlan)
    placed = place_words(words, plan.ranges)
    length = total(plan.ranges)
    cap.write_ass(placed, plan.captions, job.file("captions.ass"), length)
    cap.write_srt(placed, plan.captions, job.file("captions.srt"))
    return render(job, clips, plan.ranges, quality)


def run(files: list[Path], *, fixture: Path | None = None, use_llm: bool = True,
        quality: str = "preview", name: str | None = None,
        roles: dict[str, Role] | None = None) -> tuple[Job, dict]:
    t0 = time.time()
    job = Job.create(name)
    log.info("Job %s", job.dir)

    clips = ingest(job, files, roles=roles)
    log.info("Ingested %d clip(s): %s", len(clips), ", ".join(f"{c.id}={c.role.value}" for c in clips))

    transcript = transcribe(job, clips, fixture=fixture)
    words = clean(transcript.words)

    keep_together: list[list[int]] = []
    llm_used = None
    if use_llm and llm.available():
        try:
            keep_together, llm_used = polish.polish(words)
        except llm.LLMUnavailable as e:
            log.warning("Polish pass skipped: %s", e)
    elif use_llm:
        log.warning("No LLM API key configured; skipping polish pass (captions use raw transcript text).")
    for w in words:
        w.maybe = None
    job.save("words.json", words)

    plan = plan_from_words(job, clips, words, keep_together)
    out = render_job(job, quality)

    talk_secs = sum(c.duration for c in clips if c.role == Role.talk)
    stats = {
        "job": str(job.dir),
        "output": str(out),
        "transcriber": transcript.provider,
        "llm": llm_used or "none",
        "talk_seconds_in": round(talk_secs, 2),
        "seconds_out": round(total(plan.ranges), 2),
        "cuts": dict(Counter(w.reason for w in words if w.cut)),
        "cut_count": len(plan.ranges),
        "caption_groups": len(plan.captions),
        "elapsed_s": round(time.time() - t0, 1),
    }
    job.save("stats.json", stats)
    return job, stats
