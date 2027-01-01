"""Stage orchestration. Every stage writes JSON into the job folder so any stage can be re-run."""

from __future__ import annotations

import hashlib
import logging
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from editor import agy, cuts, dereverb, director, faces, history, llm, loudness, music, people, polish, ff
from editor import brief as briefs
from editor import captions as cap
from editor import plan as visual
from editor.clean import clean, kept_ranges
from editor.config import settings
from editor.ingest import ingest
from editor.job import Job
from editor.models import Asset, Clip, EditPlan, Look, Range, Role, Transcript, Word
from editor.render import burn, render, snap
from editor.roman import romanize_words
from editor.timeline import place_words, total
from editor.transcribe import transcribe

log = logging.getLogger(__name__)


def ranges_from_words(job: Job, clips: list[Clip], words: list[Word], pace: str) -> list[Range]:
    """What stays, going by the words alone (without hand-made trims)."""
    return snap(kept_ranges(words, clips, loudness.load(job, clips), pace), settings().video.fps)


def plan_from_words(job: Job, clips: list[Clip], words: list[Word],
                    keep_together: list[list[int]] | None = None, fresh: bool = False) -> EditPlan:
    """Rebuild ranges and caption groups from the (edited) word list. fresh = start the plan
    over (no layouts, cards, music or hook from the previous one)."""
    prev = job.load("plan.json", EditPlan) if job.has("plan.json") else None
    version = (prev.version + 1) if prev else 1
    if prev and prev.language:      # captions only: the video itself is never cut
        kt = keep_together if keep_together is not None else prev.keep_together
        plan = prev.model_copy(update={"version": version, "keep_together": kt, "captions": cap.group(
            place_words(words, prev.ranges), kt, cap.canvas(clips[0], prev.language))})
        job.save("plan.json", plan)
        return plan
    if fresh:
        prev = None
    wanted = briefs.load(job)
    pace = prev.pace if prev else wanted.pace
    kt = keep_together if keep_together is not None else (prev.keep_together if prev else [])
    trims = prev.trims if prev else []
    ranges = cuts.apply(ranges_from_words(job, clips, words, pace), trims, words, settings().video.fps)
    placed = place_words(words, ranges)
    plan = EditPlan(
        version=version,
        ranges=ranges,
        captions=cap.group(placed, kt),
        keep_together=kt,
        segments=prev.segments if prev else [],
        overlays=prev.overlays if prev else [],
        music=prev.music if prev else None,
        hook_text=prev.hook_text if prev else None,
        hook_options=prev.hook_options if prev else [],
        look=prev.look if prev else wanted.look,
        pace=pace,
        dry=prev.dry if prev else wanted.reduce_echo,
        trims=trims,
        splits=prev.splits if prev else [],
        sounds=prev.sounds if prev else [],
        framing=prev.framing if prev else {},
    )
    job.save("plan.json", plan)
    return plan


def load_assets(job: Job) -> dict[str, Asset]:
    if not job.has("assets.json"):
        return {}
    return {a.id: a for a in job.load("assets.json", list[Asset])}


def looks(job: Job, clips: list[Clip], words: list[Word], plan: EditPlan) -> str:
    """Fingerprint of everything a render shows (undoing back to it gives the same one)."""
    # Fields that came later are left out while unused, or every older preview would count as outdated.
    # Who says a word only shows if the picture follows them: that is what the views say.
    unused = {"segments": {i: {"auto"} | ({"show"} if s.show is None else set()) for i, s in enumerate(plan.segments)}}
    unused |= {k: True for k in ("dry", "sounds", "framing") if not getattr(plan, k)}
    unused["look"] = {k for k in ("font", "weight", "outline", "caps") if getattr(plan.look, k) == Look.model_fields[k].default}
    shown = {s.media for s in plan.segments}        # the image box holds more than the video shows
    parts = [plan.model_dump_json(exclude={"version": True, "hook_options": True, **unused}),
             *(c.model_dump_json(exclude={"pool", "about", "key"}) for c in clips if not c.pool or c.id in shown), *(w.model_dump_json(exclude={"who"}) for w in words)]
    fps = settings().video.fps
    seen = people.views(job, clips, plan.segments, place_words(words, plan.ranges), total(plan.ranges), fps)
    parts += [f"{s.start} {s.end} {s.view} {people.MAX_BLOWUP} {people.SMALL_CROP}" for s in seen if s.view]
    return hashlib.sha1("\n".join(parts).encode()).hexdigest()


def write_captions(job: Job, *, styled: bool = True) -> Path:
    """captions.srt (and .ass) of the edit as it is now. Returns the .srt."""
    clips, words = job.load("clips.json", list[Clip]), job.load("words.json", list[Word])
    plan = job.load("plan.json", EditPlan)
    placed = place_words(words, plan.ranges)
    if styled:
        on = cap.canvas(clips[0], plan.language, plan.look) if plan.language else cap.canvas(look=plan.look)
        cap.write_ass(placed, plan.captions, job.file("captions.ass"), total(plan.ranges), hook=plan.hook_text,
                      look=plan.look, keep=plan.keep_together, on=on)
    return cap.write_srt(placed, plan.captions, job.file("captions.srt"))


def render_job(job: Job, quality: str = "preview") -> Path:
    with job.lock:
        clips = job.load("clips.json", list[Clip])
        words = job.load("words.json", list[Word])
        plan = job.load("plan.json", EditPlan)
        assets = load_assets(job)
        if not plan.ranges:
            raise ValueError("Everything is cut - restore some words before rendering.")
        on = cap.canvas(clips[0], plan.language, plan.look) if plan.language else cap.canvas(look=plan.look)
        write_captions(job)
    # A new file per version: the browser never sees a half-written file, and Windows
    # never has to overwrite a file the web server may be streaming.
    seen = {"version": plan.version, "looks": looks(job, clips, words, plan),
            "ranges": [r.model_dump() for r in plan.ranges]}
    name = f"{quality}_v{plan.version}_{int(time.time() * 1000) % 10**8}.mp4"
    st = job.status()

    def say(message: str) -> None:
        job.set_status(st["state"], st.get("stage", ""), message)
    with ff.heavy(lambda: say("Waiting for another video to finish rendering"), lambda: say(st.get("message", ""))):
        if plan.language:
            out = burn(job, clips[0], quality, name, on.font_file)
        else:
            out = render(job, clips, plan, words, quality, out_name=name, assets=assets,
                         music=music.resolve(plan.music), font_file=on.font_file)
    if quality == "preview":        # edits wait for the user's OK, so the page must know what it is playing
        job.save("preview.json", seen)
    job.set_status("ready", message=f"{quality} rendered",
                   **{f"{quality}_version": plan.version, f"{quality}_file": name})
    for old in (job.dir / "out").glob(f"{quality}*.mp4"):
        if old.name != name:
            try:
                old.unlink()
            except OSError:
                pass  # still being streamed; it'll be removed after the next render
    return out


def latest_output(job: Job, quality: str) -> Path | None:
    """The newest completed render of this quality, if any."""
    name = job.status().get(f"{quality}_file")
    if name and (job.dir / "out" / name).exists():
        return job.dir / "out" / name
    # Temp files start with ".tmp_", so this glob only ever sees completed renders.
    files = sorted((job.dir / "out").glob(f"{quality}*.mp4"), key=lambda p: p.stat().st_mtime)
    return files[-1] if files else None


def process(job: Job, files: list[Path], *, fixture: Path | None = None, use_llm: bool = True,
            quality: str = "preview", roles: dict[str, Role] | None = None,
            notes: dict[str, str] | None = None, brief: briefs.Brief | None = None) -> dict:
    """Run every stage on an existing job folder. Updates status.json as it goes."""
    t0 = time.time()
    try:
        if brief is not None:
            job.save("brief.json", brief)
        job.set_status("processing", "ingest", f"Preparing {len(files)} file(s)")
        clips = ingest(job, files, roles=roles, notes=notes)
        log.info("Ingested %d clip(s): %s", len(clips),
                 ", ".join(f"{c.id}={c.role.value}" for c in clips))

        job.set_status("processing", "transcribe", "Transcribing speech")
        transcript = transcribe(job, clips, fixture=fixture)
        return _edit(job, clips, transcript, use_llm, quality, t0)
    except Exception as e:
        job.set_status("error", message=str(e))
        raise


def process_ready(job: Job) -> dict:
    """Edit a job whose clips and transcript are already there (a clip from a long recording)."""
    try:
        return _edit(job, job.load("clips.json", list[Clip]), job.load("transcript.json", Transcript), True, "preview", time.time())
    except Exception as e:
        job.set_status("error", message=str(e))
        raise


def redo(job: Job, *, use_llm: bool = True, quality: str = "preview", brief: briefs.Brief | None = None) -> dict:
    """Make the edit again from the saved clips and transcript with the current rules (no upload
    or transcription). One undo step brings the previous edit back."""
    t0 = time.time()
    try:
        clips = job.load("clips.json", list[Clip])
        transcript = job.load("transcript.json", Transcript)
        snapped = job.has("plan.json")
        if snapped:
            history.snapshot(job, "Redo edit from scratch")
        if brief is not None:
            job.save("brief.json", brief)
        try:
            return _edit(job, clips, transcript, use_llm, quality, t0)
        except Exception:
            if snapped:
                history.undo(job)  # put the previous edit back, so the job stays usable
            raise
    except Exception as e:
        job.set_status("ready" if job.has("plan.json") else "error", message=f"Redo failed: {e}")
        raise


def _edit(job: Job, clips: list[Clip], transcript: Transcript, use_llm: bool, quality: str, t0: float) -> dict:
    """Everything after transcription: the cut (rules, director, captions), then the dressing
    (layouts, images, zooms, music, review). The brief can ask to stop in between."""
    with ThreadPoolExecutor(1, thread_name_prefix="echo") as side:      # takes a while, so it runs next to the cutting
        echo = side.submit(dereverb.prepare, job, clips) if briefs.load(job).reduce_echo else None
        stats = _cut(job, clips, transcript, use_llm)
        if echo:
            job.set_status("processing", "echo", "Reducing the echo in your voice")
            try:
                echo.result()
            except Exception as e:  # noqa: BLE001 - the sound as recorded is better than no video
                log.warning("Echo reduction skipped: %s", e)
                with job.lock:
                    plan = job.load("plan.json", EditPlan)
                    plan.dry = False
                    job.save("plan.json", plan)
    if use_llm and briefs.load(job).check_cut:
        job.set_status("processing", "render", "Rendering the cut for you to check")
        out = render_job(job, quality)
        stats |= {"output": str(out), "elapsed_s": round(time.time() - t0, 1)}
        job.save("stats.json", stats)
        job.set_status("ready", message="Check the cut", awaiting="cut")
        return stats
    return _dress(job, clips, use_llm, quality, t0, stats)


def finish(job: Job, *, use_llm: bool = True, quality: str = "preview") -> dict:
    """The user looked at the cut and is happy: add images, zooms, music and the review."""
    t0 = time.time()
    try:
        history.snapshot(job, "Images, zooms and music")
        stats = job.load("stats.json", dict) if job.has("stats.json") else {}
        return _dress(job, job.load("clips.json", list[Clip]), use_llm, quality,
                      t0 - float(stats.get("elapsed_s") or 0), stats)
    except Exception as e:
        job.set_status("ready", message=f"Couldn't finish the edit: {e}")   # still awaiting: can be tried again
        raise


def _cut(job: Job, clips: list[Clip], transcript: Transcript, use_llm: bool) -> dict:
    brief, prefs = briefs.load(job), briefs.prefs()
    job.set_status("processing", "clean", "Removing fillers, retakes and pauses", awaiting=None)
    romanize_words(transcript.words, use_llm=use_llm)
    loud = loudness.load(job, clips)
    loudness.tighten_words(transcript.words, loud)
    words = clean(transcript.words)
    seen = people.prepare(job, clips, words)

    keep_together: list[list[int]] = []
    llm_used, directed = None, {}
    if use_llm and (llm.available() or agy.exe()):
        faces.prepare(job, [c for c in clips if c.role == Role.talk and c.media])
        job.set_status("processing", "direct", "AI is reading the whole recording and choosing what stays")
        try:
            directed = director.direct(job, clips, words, brief, loud)
        except Exception as e:  # noqa: BLE001 - without a director the rules' cut is still a good edit
            log.warning("AI director skipped: %s", e)
        job.set_status("processing", "polish", "Cleaning captions with AI")
        try:
            keep_together, llm_used = polish.polish(
                words, job.dir / "review" / "captions", topic=directed.get("topic", ""),
                misheard=directed.get("misheard"), names=prefs.names)
        except llm.LLMUnavailable as e:
            log.warning("Polish pass skipped: %s", e)
    elif use_llm:
        log.warning("No LLM API key configured; skipping the AI passes.")
    for w in words:
        w.maybe = None
    if (found := seen()) is not None:
        people.apply(job, clips, words, *found)
    job.save("words.json", words)
    plan = plan_from_words(job, clips, words, keep_together, fresh=True)
    return {
        "job": str(job.dir),
        "transcriber": transcript.provider,
        "llm": llm_used or "none",
        "director": {k: v for k, v in directed.items() if k != "misheard"} or None,
        "talk_seconds_in": round(sum(c.duration for c in clips if c.role == Role.talk), 2),
        "seconds_out": round(total(plan.ranges), 2),
        "cuts": dict(Counter(w.reason for w in words if w.cut)),
        "cut_count": len(plan.ranges),
        "caption_groups": len(plan.captions),
    }


def _dress(job: Job, clips: list[Clip], use_llm: bool, quality: str, t0: float, stats: dict) -> dict:
    with job.lock:
        words, plan, steps = job.load("words.json", list[Word]), job.load("plan.json", EditPlan), history.marks(job)
    start = plan.model_copy(deep=True)
    job.set_status("processing", "plan", "Planning layouts, images and music")
    brief = briefs.load(job)
    from editor import camera, pool  # late import: they build on edits, which imports this module
    if use_llm and (pool.of(job) or pool.waiting(job)):
        job.set_status("processing", "plan", "Looking at your images and b-roll")
        pool.describe(job, retry=True)
        job.set_status("processing", "plan", "Planning layouts, images and music")
    clips = job.load("clips.json", list[Clip])      # with the images that were added meanwhile
    with ThreadPoolExecutor(1, thread_name_prefix="camera") as pool:
        found = people.load(job) if brief.camera != "none" and any(c.frame == "speaker" for c in clips) else None
        watching = pool.submit(camera.watch, job, clips, plan.ranges, found) if found else None
        plan, planner = visual.make_plan(job, clips, words, plan, use_llm=use_llm, brief=brief)
        if watching:
            try:
                if camera.mix(job, clips, words, plan, brief.camera, watching.result()):
                    camera.save_heads(job, watching.result())
            except Exception as e:  # noqa: BLE001 - the picture stays on whoever talks
                log.warning("Camera cuts skipped: %s", e)
    # Card ids never repeat within a job: old cards stay on disk so undo can show them.
    used = max((int(a.overlay[1:]) for a in load_assets(job).values()
                if a.overlay and a.overlay[1:].isdigit()), default=0)
    for n, ov in enumerate((o for o in plan.overlays if not o.asset), start=used + 1):
        ov.id = f"o{n}"
    if plan.overlays:
        job.set_status("processing", "assets", f"Finding images for {len(plan.overlays)} overlay(s)")
        visual.resolve_assets(job, clips, plan, words)
    with job.lock:      # planning takes minutes, and the page can be used meanwhile
        now, planned = job.load("plan.json", EditPlan), plan
        if now != start:
            plan = visual.keep_meanwhile(planned, start, now)
            history.change_plans(job, steps, lambda p: visual.keep_meanwhile(planned, start, p))
        there = {c.id for c in job.load("clips.json", list[Clip])}
        plan.segments = [s for s in plan.segments if not s.media or s.media in there]     # an image was removed meanwhile
        plan.version = max(plan.version, now.version) + (1 if history.entries(job) else 0)
        job.save("plan.json", plan)
    if plan.music and plan.music.track:
        music.mark_used(plan.music.track)

    job.set_status("processing", "render", f"Rendering {quality}")
    out = render_job(job, quality)

    reviewed = None
    if use_llm and settings().get("review", {}).get("enabled", False):
        from editor import review  # late import: review builds on edits, which imports this module
        if review.available():
            job.set_status("processing", "review", "AI review of the preview")
            try:
                rv = review.review(job)
                reviewed = {"backend": rv["backend"], "score": rv["score"],
                            "issues": len(rv["issues"]), "auto_fixed": len(rv.get("auto", {}).get("applied", []))}
                if reviewed["auto_fixed"]:
                    job.set_status("processing", "render", "Rendering preview with AI review fixes")
                    out = render_job(job, quality)
            except Exception as e:  # noqa: BLE001 - a failed review must never fail the job
                log.warning("AI review failed: %s", e)
                reviewed = {"error": str(e)[:300]}
    plan = job.load("plan.json", EditPlan)
    stats = {
        **stats,
        "output": str(out),
        "planner": planner,
        "segments": len(plan.segments),
        "overlays": len(plan.overlays),
        "music": plan.music.track if plan.music else None,
        "review": reviewed,
        "seconds_out": round(total(plan.ranges), 2),
        "elapsed_s": round(time.time() - t0, 1),
    }
    job.save("stats.json", stats)
    job.set_status("ready", message="Ready for review", awaiting=None)
    return stats


def run(files: list[Path], *, name: str | None = None, **kwargs) -> tuple[Job, dict]:
    job = Job.create(name)
    log.info("Job %s", job.dir)
    return job, process(job, files, **kwargs)
