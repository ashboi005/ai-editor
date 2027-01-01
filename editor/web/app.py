"""Review web app (FastAPI). Open from the Mac over Tailscale: http://<predator-tailscale-ip>:8000"""

from __future__ import annotations

import json
import logging
import os
import threading
import re
import shutil
import subprocess
import time
import urllib.request
import webbrowser
from contextlib import asynccontextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from editor import camera, cast, edits, export, fonts, library, llm, pool, purge, sessions, sfx, subtitles, timeview
from editor import music as music_mod
from editor.ai_edit import ai_edit
from editor import brief as briefs
from editor.config import secret, settings
from editor.job import Job, jobs_root
from editor.models import CAPTION_OUTLINES, CAPTION_SIZES, Clip, EditPlan, Role
from editor.pipeline import finish, latest_output, process, process_ready, redo, render_job, write_captions
from editor.worker import Worker

STATIC = Path(__file__).parent / "static"
JOB_ID = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")
AGAIN = "Starting again after a restart"


# On the timeline the page plays the edit itself (?live=1): changes need no preview render, and
# every answer carries what the timeline draws.
LIVE: ContextVar[bool] = ContextVar("live", default=False)


class LiveRequests:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        token = LIVE.set(scope["type"] == "http" and b"live=1" in scope.get("query_string", b"").split(b"&"))
        try:
            await self.app(scope, receive, send)
        finally:
            LIVE.reset(token)


class PageFiles(StaticFiles):
    """The page's own files. Browsers ask each time whether they changed (a tiny answer if not), so
    after an update nobody has a new page with old scripts."""

    async def get_response(self, path, scope):
        r = await super().get_response(path, scope)
        r.headers["Cache-Control"] = "no-cache"
        return r


# ---- request bodies ------------------------------------------------------------------
class WordsBody(BaseModel):
    cut: list[int] = []
    restore: list[int] = []
    display: dict[int, str] = {}
    label: str | None = None


class TitleBody(BaseModel):
    title: str = Field("", max_length=200)


class FrameBody(BaseModel):
    frame: str


class TextBody(BaseModel):
    text: str = ""


class PromptBody(BaseModel):
    prompt: str
    selected: list[int] = []        # words selected in the transcript ("this part")
    playhead: float | None = None   # where the preview is paused, output seconds


class RenderBody(BaseModel):
    quality: str = "preview"


class LayoutBody(BaseModel):
    from_word: int
    to_word: int
    layout: str
    media: str | None = None
    zoom: float = 1.0
    media_start: float = 0.0
    synced: bool | None = None
    closeup: bool = False           # zoom in on the headline or number of something to read


class ZoomBody(BaseModel):
    from_word: int
    to_word: int
    zoom: float = 1.2       # 1.0 removes zooms on these words
    style: str = "impact"
    at: str = ""            # "" = the face, or "center", "top left", "0.7,0.3"
    # Instead of zoom and at: find it, and zoom in as far as it takes.
    find: str = Field(default="", max_length=200)                       # "the red car"
    person: str = ""
    box: list[float] | None = Field(default=None, min_length=4, max_length=4)   # x, y, width, height as fractions


class WhoBody(BaseModel):
    ids: list[int]
    person: str             # an id, or "new"
    name: str = Field(default="", max_length=60)


class PersonBody(BaseModel):
    name: str | None = Field(default=None, max_length=60)
    clip: str | None = None             # with box: where they are in this clip (no box = automatic again)
    box: list[float] | None = Field(default=None, min_length=4, max_length=4)


class ShowBody(BaseModel):
    from_word: int
    to_word: int
    show: str = ""          # a person's id, "all", or "" = whoever talks


class CameraBody(BaseModel):
    amount: Literal["none", "some", "lots"]


class ListenBody(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=200)


class SpanBody(BaseModel):
    clip: str
    start: float            # seconds, in the clip's own time
    end: float
    keep: bool              # bring it back, or take it out
    label: str | None = Field(default=None, max_length=80)


class SplitBody(BaseModel):
    clip: str
    t: float
    on: bool = True


class PlaceBody(BaseModel):
    from_word: int
    to_word: int


class OverlayBody(BaseModel):
    at_word: int
    until_word: int
    kind: str
    query: str = ""
    media: str | None = None
    position: str = "top"


class OverlayPatch(BaseModel):
    asset: str | None = None      # choose one of the candidates
    next: bool = False            # cycle to the next candidate
    query: str | None = None      # search again
    position: str | None = None
    at_word: int | None = None
    until_word: int | None = None


class TrackBody(BaseModel):
    mood: str | None = None
    energy: str | None = None
    title: str | None = None


class LookBody(BaseModel):
    style: str | None = None
    color: str | None = None
    size: str | None = None
    font: str | None = None         # see fonts.py
    weight: int | None = None
    outline: str | None = None
    caps: bool | None = None
    place: str | None = None        # captions-only videos: "" (usual) | top | middle | bottom


class EchoBody(BaseModel):
    on: bool


class CaptionsBody(BaseModel):
    language: str
    prompt: str | None = None


class PaceBody(BaseModel):
    pace: str


class BriefBody(BaseModel):
    brief: briefs.Brief | None = None


class PresetBody(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    brief: briefs.Brief


class SuggestionBody(BaseModel):
    id: str
    accept: bool


class IndexBody(BaseModel):
    index: int


class NotesBody(BaseModel):
    indexes: list[int] | None = None


class MusicBody(BaseModel):
    enabled: bool | None = None
    mood: str | None = None
    track: str | None = None
    volume_db: float | None = None
    next: bool = False


class EffectBody(BaseModel):
    title: str | None = None
    about: str | None = None


class SoundBody(BaseModel):
    file: str | None = None
    at: float | None = None          # second of the video
    word: int | None = None
    volume_db: float | None = None


class FramingBody(BaseModel):
    kind: str
    clip: str = ""                   # "" = all talking clips
    at: float | None = None
    box: list[float] | None = None


# ---- helpers -------------------------------------------------------------------------
def get_job(job_id: str) -> Job:
    if not JOB_ID.match(job_id):
        raise HTTPException(400, "Bad job id")
    p = jobs_root() / job_id
    if not p.is_dir():
        raise HTTPException(404, "Job not found")
    return Job(p)


def full_edit(job_id: str) -> Job:
    """For everything a captions-only video doesn't have: cuts, layouts, images, music..."""
    job = get_job(job_id)
    if subtitles.is_captions(job):
        raise HTTPException(400, "This video only gets captions, so that can't be changed here.")
    return job


def free_gb() -> float:
    return round(shutil.disk_usage(jobs_root()).free / 1e9, 1)


def folder_mb(p: Path) -> float:
    return round(sum(f.stat().st_size for f in p.rglob("*") if f.is_file()) / 1e6, 1)


def _reviewers() -> list[str]:
    from editor import review
    return review.available()


def create_app(worker: Worker | None = None, purge_enabled: bool = True) -> FastAPI:
    worker = worker or Worker(parallel=int(settings().web.get("parallel_videos", 7)))

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        for job in reversed(Job.all()):
            try:
                resume(job)
            except Exception:  # noqa: BLE001 - one broken folder must not keep the app from starting
                logging.getLogger(__name__).exception("Couldn't pick up %s again", job.id)
        worker.start()
        stop = threading.Event()

        def purger():
            while not stop.is_set():
                try:
                    purge.purge_old()
                except Exception:  # noqa: BLE001
                    logging.getLogger(__name__).exception("auto-purge failed")
                stop.wait(6 * 3600)
        if purge_enabled:
            threading.Thread(target=purger, name="purge", daemon=True).start()
        yield
        stop.set()

    app = FastAPI(title="AI Shorts Editor", docs_url=None, redoc_url=None, lifespan=lifespan)
    app.add_middleware(LiveRequests)

    def queue_render(job: Job, quality: str) -> None:
        """Only when the user asks: an edit never renders by itself."""
        def task():
            job.set_status("rendering", quality, f"Rendering {quality}")
            render_job(job, quality)
        worker.submit(job, f"render-{quality}", task, coalesce=True, quick=True,
                      queued_message=f"{quality.title()} render queued")

    def state(job: Job) -> dict:
        s = edits.ui_state(job)
        s["title"] = library.title(job.id, s["status"])
        if sessions.is_session(job):
            s["session"] = sessions.ui(job)
        if subtitles.is_captions(job):
            s["captions"] = subtitles.load(job).model_dump()
        else:
            s["pool"] = pool.ui(job)
        if not subtitles.is_captions(job) and LIVE.get() and s.get("plan") and job.media_dir.exists():
            s["timeline"] = timeview.build(job)
        return s

    def save_uploads(files: list[UploadFile], job: Job) -> list[Path]:
        up = job.dir / "uploads"
        up.mkdir(exist_ok=True)
        out = []
        for i, f in enumerate(files):
            dest = up / f"{i + 1:02d}_{SAFE_NAME.sub('_', Path(f.filename or 'file').name)[-80:]}"
            with open(dest, "wb") as fh:
                shutil.copyfileobj(f.file, fh, 4 * 1024 * 1024)
            out.append(dest)
        return out

    async def fill_box(job: Job, files: list[UploadFile]) -> list[str]:
        """Images and b-roll into the video's box; videos are converted, and what all of it shows is
        written down, in the background."""
        notes, added = [], 0
        for f in files:         # one at a time: a phone's photos are large
            if Path(f.filename or "").suffix.lower() in pool.VIDEO_EXT or (f.content_type or "").startswith("video/"):
                wrong = await run_in_threadpool(pool.add_video, job, f.filename, f.file)
                added, notes = added + (not wrong), notes + ([wrong] if wrong else [])
                continue
            new, said = await run_in_threadpool(pool.add, job, [(f.filename or "image", await f.read(pool.MAX_MB * 1024 * 1024 + 1))])
            added, notes = added + len(new), notes + [n for n in said if n not in notes]
        if added:
            threading.Thread(target=pool.describe, args=(job,), name="image-box", daemon=True).start()
        return notes

    def resume(job: Job) -> None:
        """At start: a job interrupted by a restart would otherwise look busy forever. Clips of a
        long recording have everything they need, so they just start again."""
        status = job.status()
        if pool.waiting(job):
            threading.Thread(target=pool.describe, args=(job,), name="image-box", daemon=True).start()
        if status.get("state") in ("queued", "processing", "rendering"):
            if status.get("parent") and not status.get("preview_file"):
                if job.has("transcript.json") and job.has("clips.json"):
                    job.set_status("queued", "process", AGAIN)
                    edit_clip(job)
                else:       # half cut out: its topic is still waiting and is cut again
                    shutil.rmtree(job.dir, ignore_errors=True)
                return
            usable = job.has("plan.json") or (sessions.is_session(job) and sessions.load(job).topics)
            job.set_status("ready" if usable else "error", message="Interrupted by a server restart")
        if sessions.is_session(job):
            for tid in sessions.waiting(job):
                cut_out(job, tid)

    def edit_clip(child: Job) -> None:
        worker.submit(child, "process", lambda: process_ready(child), queued_message="Waiting for its turn to be edited")

    def cut_out(session: Job, tid: str) -> None:
        worker.submit(session, f"make-{tid}", lambda: make_clips(session, [tid]), quick=True,
                      queued_message="Waiting to cut out more clips")

    def make_clips(session: Job, ids: list[str]) -> None:
        """Cut the topics out now, then queue one normal edit per clip."""
        failed = []
        for n, tid in enumerate(ids, start=1):
            session.set_status("processing", "cut", f"Cutting out clip {n} of {len(ids)}")
            try:
                child = sessions.make_clip(session, tid)
            except Exception as e:  # noqa: BLE001 - one bad clip must not stop the others
                logging.getLogger(__name__).exception("clip %s failed", tid)
                failed.append(str(e))
                sessions.ask(session, tid, False)
                continue
            edit_clip(child)
        if sessions.waiting(session):       # asked for meanwhile: those are queued already
            session.set_status("queued", "make", "Waiting to cut out more clips")
            return
        session.set_status("ready", message=f"{len(ids) - len(failed)} clip(s) on their way"
                           + (f", {len(failed)} failed: {failed[0]}" if failed else ""))

    def find_and_make(session: Job, r: sessions.Request) -> None:
        session.set_status("processing", "topics", "AI is reading everything and looking for topics (can take a few minutes)")
        now, later = sessions.find_topics(session, r)
        make_clips(session, [t.id for t in now])
        if not now:
            session.set_status("ready", message="No matching topic found" + ("; see the other topics" if later else ""))

    # ---- pages ---------------------------------------------------------------------
    @app.get("/")
    @app.get("/new")
    @app.get("/videos")
    @app.get("/music")
    @app.get("/sounds")
    def index():        # one page that shows the part its address asks for
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})

    @app.get("/job/{job_id}")
    def job_page(job_id: str):
        page = "session.html" if sessions.is_session(get_job(job_id)) else "job.html"
        return FileResponse(STATIC / page, headers={"Cache-Control": "no-cache"})

    app.mount("/static", PageFiles(directory=STATIC), name="static")
    app.mount("/jobs", StaticFiles(directory=jobs_root()), name="jobs")
    app.mount("/music", StaticFiles(directory=music_mod.music_dir()), name="music")
    app.mount("/sounds", StaticFiles(directory=sfx.folder()), name="sounds")

    # ---- API -----------------------------------------------------------------------
    @app.get("/api/fonts")
    def caption_fonts():
        return {"fonts": fonts.listing(), "sizes": CAPTION_SIZES, "outlines": CAPTION_OUTLINES, "outline": settings().captions.outline}

    @app.get("/fonts/{font}/{weight}")
    def font_file(font: str, weight: int):
        """For the page, so that other devices show captions in the same font as the video."""
        f = fonts.faces(font).get(weight)
        if not f or f.index or f.file.lower().endswith(".ttc"):      # browsers can't read collections
            raise HTTPException(404, "No such font")
        return FileResponse(f.file, headers={"Cache-Control": "max-age=86400"})

    @app.get("/api/info")
    def info():
        return {"free_gb": free_gb(), "low_disk_gb": settings().web.low_disk_gb,
                "purge_after_days": settings().web.get("purge_after_days", 7),
                "llm": llm.available(),
                "reviewers": _reviewers(),
                "transcriber_ready": bool(secret("DEEPGRAM_API_KEY") or secret("GROQ_API_KEY"))}

    @app.get("/api/music")
    def music_library():
        tracks = music_mod.refresh()
        moods = sorted({t.mood for t in tracks} | set(music_mod.MOODS))
        return {"tracks": [t.model_dump() for t in tracks], "moods": moods}

    @app.post("/api/music/track")
    def music_track(file: str, body: TrackBody):
        if body.energy and body.energy not in ("low", "medium", "high"):
            raise HTTPException(400, "energy must be low, medium or high")
        try:
            return music_mod.update_track(file, mood=body.mood, energy=body.energy, title=body.title).model_dump()
        except KeyError:
            raise HTTPException(404, "No such track")

    @app.delete("/api/music/track")
    def music_delete(file: str):
        if file not in {t.file for t in music_mod.load_manifest()}:
            raise HTTPException(404, "No such track")
        try:
            (music_mod.music_dir() / file).unlink(missing_ok=True)
        except PermissionError:
            raise HTTPException(409, "The file is being played or used right now. Stop it, then try again.")
        music_mod.refresh()
        return music_library()

    @app.post("/api/music/scan")
    def music_scan():
        return {"tracks": len(music_mod.scan(progress=lambda m: None))}

    @app.post("/api/music/upload")
    async def music_upload(files: list[UploadFile] = File(...)):
        root = music_mod.music_dir()
        for f in files:
            name = SAFE_NAME.sub("_", Path(f.filename or "track").name)[-100:]
            if Path(name).suffix.lower() not in music_mod.AUDIO_EXT:
                raise HTTPException(400, f"{name}: not an audio file")
            with open(root / name, "wb") as out:
                while chunk := await f.read(4 * 1024 * 1024):
                    out.write(chunk)
        return {"tracks": len(music_mod.scan(progress=lambda m: None))}

    # ---- sound effects library -----------------------------------------------------------
    def effects_state(notes: list[str] = ()) -> dict:
        items, bad = sfx.refresh()
        return {"sounds": [e.model_dump() for e in items], "notes": [*notes, *bad], "starter": list(sfx.STARTER)}

    @app.get("/api/sounds")
    def effects():
        return effects_state()

    @app.post("/api/sounds/upload")
    async def effects_upload(files: list[UploadFile] = File(...)):
        notes, root = [], sfx.folder()
        for f in files:
            name = SAFE_NAME.sub("_", Path(f.filename or "sound").name)[-100:]
            if Path(name).suffix.lower() not in music_mod.AUDIO_EXT:
                notes.append(f"{name}: not an audio file.")
                continue
            with open(root / name, "wb") as out:
                while chunk := await f.read(4 * 1024 * 1024):
                    out.write(chunk)
            try:
                sfx.measure(root / name)
                sfx.replaced(name)
            except Exception as e:  # noqa: BLE001 - told to the user, and the file doesn't stay
                (root / name).unlink(missing_ok=True)
                notes.append(f"{name}: {e if isinstance(e, ValueError) else 'this file cannot be read as sound'}.")
        return effects_state(notes)

    @app.post("/api/sounds/starter")
    def effects_starter():
        sfx.add_starter()
        return effects_state()

    @app.post("/api/sounds/item")
    def effects_update(file: str, body: EffectBody):
        try:
            return sfx.update(file, title=body.title, about=body.about).model_dump()
        except KeyError:
            raise HTTPException(404, "No such sound")

    @app.delete("/api/sounds/item")
    def effects_delete(file: str):
        if file not in {e.file for e in sfx.load()}:
            raise HTTPException(404, "No such sound")
        try:
            (sfx.folder() / file).unlink(missing_ok=True)
        except PermissionError:
            raise HTTPException(409, "The file is being played or used right now. Stop it, then try again.")
        return effects_state()

    # ---- brief: defaults, presets, suggestions ----------------------------------------
    def prefs_state() -> dict:
        p = briefs.prefs()
        return {"brief": p.brief.model_dump(), "built_in": list(briefs.BUILT_IN),
                "presets": {k: b.model_dump() for k, b in {**briefs.BUILT_IN, **p.presets}.items()},
                "suggestions": [{"id": s["id"], "text": s["text"]} for s in briefs.suggestions()],
                "tracks": [{"file": t.file, "title": t.title or Path(t.file).stem} for t in music_mod.load_manifest()]}

    @app.get("/api/prefs")
    def get_prefs():
        return prefs_state()

    @app.post("/api/prefs/default")
    def post_default(body: PresetBody):
        p = briefs.prefs()
        p.brief = body.brief.model_copy(update={"prompt": ""})
        briefs.save_prefs(p)
        return prefs_state()

    @app.post("/api/prefs/preset")
    def post_preset(body: PresetBody):
        if body.name in briefs.BUILT_IN:
            raise HTTPException(400, "That name is taken by a built-in preset.")
        p = briefs.prefs()
        p.presets[body.name.strip()] = body.brief
        briefs.save_prefs(p)
        return prefs_state()

    @app.delete("/api/prefs/preset")
    def delete_preset(name: str):
        p = briefs.prefs()
        if p.presets.pop(name, None) is None:
            raise HTTPException(404, "No such preset")
        briefs.save_prefs(p)
        return prefs_state()

    @app.post("/api/prefs/suggestion")
    def post_suggestion(body: SuggestionBody):
        try:
            briefs.answer(body.id, body.accept)
        except KeyError:
            raise HTTPException(404, "That suggestion is gone")
        return prefs_state()

    @app.get("/api/jobs")
    def list_jobs():
        out = []
        for job in Job.all():
            try:
                s, mb = edits.ui_state(job), folder_mb(job.dir)
            except FileNotFoundError:       # being deleted right now
                continue
            out.append({"id": job.id, "status": s["status"], "plan": s.get("plan"),
                        "clips": sum(not c["pool"] for c in s.get("clips", [])), "final": "final" in s,
                        "session": len(sessions.load(job).topics) if sessions.is_session(job) else None,
                        "captions": subtitles.is_captions(job),
                        "preview": s.get("preview", {}).get("url"), "mb": mb})
        return out

    @app.get("/api/videos")
    def list_videos(page: int = 1, per: int = 12, show: str = "all", q: str = "", sort: str = "new"):
        """One page of the videos, with a picture of each."""
        return library.page(page, min(max(per, 1), 60), show if show in library.SHOWS else "all", q[:100], sort)

    @app.get("/api/jobs/{job_id}/thumb")
    def thumb(job_id: str):
        f = library.picture(get_job(job_id))
        if f is None:
            raise HTTPException(404, "No picture yet")
        return FileResponse(f, media_type="image/jpeg", headers={"Cache-Control": "max-age=604800"})

    @app.post("/api/jobs/{job_id}/title")
    def post_title(job_id: str, body: TitleBody):
        job = get_job(job_id)
        library.rename(job, body.title)
        return {"title": library.title(job.id, job.status())}

    @app.post("/api/jobs")
    async def create_job(files: list[UploadFile] = File(...), meta: str = Form("{}")):
        try:
            m = json.loads(meta)
        except ValueError:
            raise HTTPException(400, "meta must be JSON")
        items = m.get("items", [])
        if not files:
            raise HTTPException(400, "No files")
        try:
            brief = briefs.Brief.model_validate(m.get("brief") or {})
        except ValueError as e:
            raise HTTPException(400, f"Something in the brief isn't valid: {e}")
        # Images for the AI to choose from go into the video's image box, the rest is what the video is made of.
        boxed = [f for i, f in enumerate(files) if i < len(items) and items[i].get("role") == "pool"]
        if len(boxed) == len(files):
            raise HTTPException(400, "Add at least one video you talk in.")
        files, items = [f for f in files if f not in boxed], [it for it in items if it.get("role") != "pool"]
        job = Job.create(m.get("name") or Path(files[0].filename or "video").stem)
        if m.get("name"):
            library.rename(job, str(m["name"]))
        up, roles, notes = job.dir / "uploads", {}, {}
        saved = await run_in_threadpool(save_uploads, files, job)
        if boxed:
            await fill_box(job, boxed)
        for i, dest in enumerate(saved):
            name, item = dest.name, items[i] if i < len(items) else {}
            if item.get("role") in {r.value for r in Role}:
                roles[name] = Role(item["role"])
            if item.get("note"):
                notes[name] = str(item["note"])[:200]
        use_llm = bool(m.get("use_llm", True))
        fixture = None
        if m.get("fixture") and os.environ.get("EDITOR_ALLOW_FIXTURE") == "1":
            fixture = Path(m["fixture"])

        def task():
            process(job, saved, fixture=fixture, use_llm=use_llm, roles=roles, notes=notes, brief=brief)
            if settings().web.delete_uploads_after_ingest:
                shutil.rmtree(up, ignore_errors=True)

        job.set_status("queued", "upload", "Uploaded, waiting to process")
        worker.submit(job, "process", task, queued_message="Uploaded, waiting to process")
        return {"id": job.id}

    # ---- clips from a long recording ---------------------------------------------------
    @app.post("/api/sessions")
    async def create_session(files: list[UploadFile] = File(...), meta: str = Form("{}")):
        try:
            m = json.loads(meta)
            r = sessions.Request.model_validate(m.get("request") or {})
        except ValueError as e:
            raise HTTPException(400, f"Something in the form isn't valid: {e}")
        job = Job.create(m.get("name") or Path(files[0].filename or "recording").stem)
        if m.get("name"):
            library.rename(job, str(m["name"]))
        saved = await run_in_threadpool(save_uploads, files, job)
        job.save("session.json", sessions.Session(request=r))
        fixture = Path(m["fixture"]) if m.get("fixture") and os.environ.get("EDITOR_ALLOW_FIXTURE") == "1" else None

        def task():
            sessions.prepare(job, saved, r, fixture=fixture)
            find_and_make(job, r)
        job.set_status("queued", "upload", "Uploaded, waiting to process")
        worker.submit(job, "session", task, queued_message="Uploaded, waiting to process")
        return {"id": job.id}

    # ---- captions on a finished video ----------------------------------------------------
    @app.post("/api/captions")
    async def create_captions(files: list[UploadFile] = File(...), meta: str = Form("{}")):
        try:
            m = json.loads(meta)
            r = subtitles.Request.model_validate(m.get("request") or {})
        except ValueError as e:
            raise HTTPException(400, f"Something in the form isn't valid: {e}")
        if len(files) != 1:
            raise HTTPException(400, "Upload one finished video at a time.")
        job = Job.create(m.get("name") or Path(files[0].filename or "video").stem)
        if m.get("name"):
            library.rename(job, str(m["name"]))
        saved = await run_in_threadpool(save_uploads, files, job)
        job.save(subtitles.FILE, r)
        fixture = Path(m["fixture"]) if m.get("fixture") and os.environ.get("EDITOR_ALLOW_FIXTURE") == "1" else None

        def task():
            subtitles.process(job, saved[0], r, fixture=fixture)
            shutil.rmtree(job.dir / "uploads", ignore_errors=True)
        job.set_status("queued", "upload", "Uploaded, waiting to process")
        worker.submit(job, "process", task, queued_message="Uploaded, waiting to process")
        return {"id": job.id}

    @app.post("/api/jobs/{job_id}/captions")
    def post_captions(job_id: str, body: CaptionsBody):
        """Captions again from the saved transcript: another language, or a note about names."""
        job = get_job(job_id)
        if not subtitles.is_captions(job) or not job.has("clips.json") or not any(job.media_dir.glob("c1.*")):
            raise HTTPException(400, "The video isn't here any more. Upload it again.")
        if job.status().get("state") in ("queued", "processing", "rendering"):
            raise HTTPException(409, "Job is busy")
        old = subtitles.load(job)
        look = job.load("plan.json", EditPlan).look if job.has("plan.json") else old.look
        try:
            r = subtitles.Request(language=body.language, look=look, prompt=old.prompt if body.prompt is None else body.prompt)
        except ValueError as e:
            raise HTTPException(400, f"Something in the form isn't valid: {e}")
        worker.submit(job, "captions", lambda: subtitles.again(job, r), queued_message="Waiting to make the captions")
        return state(job)

    def recording(job_id: str, more: bool = False) -> Job:
        """more: only another clip is wanted, which can line up behind clips being cut out."""
        job = get_job(job_id)
        if not sessions.is_session(job) or not job.has("transcript.json"):
            raise HTTPException(400, "This isn't a finished recording.")
        st = job.status()
        if st.get("state") in ("queued", "processing") and not (more and st.get("stage", "").startswith(("cut", "make"))):
            raise HTTPException(409, "Still busy with this recording")
        if not all(Path(c.src).exists() for c in job.load("clips.json", list[Clip])):
            raise HTTPException(400, "The recording was deleted to free space. Upload it again to make more clips.")
        return job

    @app.post("/api/sessions/{job_id}/find")
    def post_find(job_id: str, body: sessions.Request):
        job = recording(job_id)
        worker.submit(job, "session", lambda: find_and_make(job, body), queued_message="Waiting to look for topics")
        return state(job)

    @app.post("/api/sessions/{job_id}/make/{topic_id}")
    def post_make(job_id: str, topic_id: str):
        job = recording(job_id, more=True)
        if topic_id not in {t.id for t in sessions.load(job).topics}:
            raise HTTPException(404, "No such topic")
        if sessions.ask(job, topic_id):
            cut_out(job, topic_id)
        return state(job)

    @app.get("/api/jobs/{job_id}")
    def get_state(job_id: str):
        return state(get_job(job_id))

    @app.post("/api/jobs/{job_id}/words")
    def post_words(job_id: str, body: WordsBody):
        job = get_job(job_id)
        try:
            edits.edit_words(job, cut=body.cut, restore=body.restore, display=body.display,
                             label=body.label or "Edit words")
        except edits.EditError as e:
            raise HTTPException(400, str(e))
        return state(job)

    @app.post("/api/jobs/{job_id}/listen")
    def post_listen(job_id: str, body: ListenBody):
        """Captions that don't match: hear those words again and write down what is really said."""
        job = get_job(job_id)
        try:
            notes = edits.recaption(job, edits.listen(job, body.ids))
        except edits.EditError as e:
            raise HTTPException(400, str(e))
        return {**state(job), "notes": notes}

    @app.post("/api/jobs/{job_id}/clips/{clip_id}")
    def post_frame(job_id: str, clip_id: str, body: FrameBody):
        job = full_edit(job_id)
        try:
            edits.set_frame(job, clip_id, body.frame)
        except edits.EditError as e:
            raise HTTPException(400, str(e))
        return state(job)

    @app.post("/api/jobs/{job_id}/hook")
    def post_hook(job_id: str, body: TextBody):
        job = full_edit(job_id)
        edits.set_hook(job, body.text)
        return state(job)

    def edit(job: Job, fn, *args, **kwargs) -> dict:
        try:
            fn(job, *args, **kwargs)
        except edits.EditError as e:
            raise HTTPException(400, str(e))
        return state(job)

    @app.post("/api/jobs/{job_id}/look")
    def post_look(job_id: str, body: LookBody):
        return edit(get_job(job_id), edits.set_look, style=body.style, color=body.color, size=body.size, place=body.place,
                    font=body.font, weight=body.weight, outline=body.outline, caps=body.caps)

    @app.post("/api/jobs/{job_id}/pace")
    def post_pace(job_id: str, body: PaceBody):
        return edit(full_edit(job_id), edits.set_pace, body.pace)

    @app.post("/api/jobs/{job_id}/echo")
    def post_echo(job_id: str, body: EchoBody):
        job = full_edit(job_id)
        if job.status().get("state") in ("queued", "processing"):
            raise HTTPException(409, "This video is still being edited.")
        return edit(job, edits.set_dry, body.on)

    @app.post("/api/jobs/{job_id}/finish")
    def post_finish(job_id: str):
        job = full_edit(job_id)
        if job.status().get("awaiting") != "cut":
            raise HTTPException(409, "This video isn't waiting for you to check the cut.")
        if job.status().get("state") in ("queued", "processing"):
            raise HTTPException(409, "Job is busy")
        worker.submit(job, "finish", lambda: finish(job), queued_message="Adding images, zooms and music")
        return state(job)

    # ---- timeline --------------------------------------------------------------------------
    @app.get("/api/jobs/{job_id}/live/{clip_id}")
    def get_live(job_id: str, clip_id: str):
        job = full_edit(job_id)
        if not job.has("clips.json") or not job.media_dir.exists():
            raise HTTPException(404, "The media of this video is gone.")
        try:
            return timeview.media(job, clip_id)
        except StopIteration:
            raise HTTPException(404, "No such clip")

    @app.post("/api/jobs/{job_id}/span")
    def post_span(job_id: str, body: SpanBody):
        return edit(full_edit(job_id), edits.set_span, body.clip, body.start, body.end, body.keep, label=body.label)

    @app.post("/api/jobs/{job_id}/split")
    def post_split(job_id: str, body: SplitBody):
        return edit(full_edit(job_id), edits.set_split, body.clip, body.t, body.on)

    @app.post("/api/jobs/{job_id}/segments/{seg_id}/place")
    def post_place_segment(job_id: str, seg_id: str, body: PlaceBody):
        return edit(full_edit(job_id), edits.place_segment, seg_id, body.from_word, body.to_word)

    @app.post("/api/jobs/{job_id}/overlays/{ov_id}/large")
    def post_large(job_id: str, ov_id: str):
        job = full_edit(job_id)
        out = edit(job, pool.enlarge, ov_id)
        threading.Thread(target=pool.describe, args=(job,), name="image-box", daemon=True).start()
        return out

    @app.post("/api/jobs/{job_id}/overlays/{ov_id}/place")
    def post_place_overlay(job_id: str, ov_id: str, body: PlaceBody):
        return edit(full_edit(job_id), edits.place_overlay, ov_id, body.from_word, body.to_word)

    @app.post("/api/jobs/{job_id}/segments")
    def post_segment(job_id: str, body: LayoutBody):
        return edit(full_edit(job_id), edits.set_layout, body.from_word, body.to_word, body.layout,
                    media=body.media, zoom=body.zoom, media_start=body.media_start, synced=body.synced, closeup=body.closeup)

    @app.post("/api/jobs/{job_id}/zoom")
    def post_zoom(job_id: str, body: ZoomBody):
        if body.find.strip() or body.box or body.person:
            return edit(full_edit(job_id), cast.zoom_to, body.from_word, body.to_word, box=body.box, what=body.find,
                        person=body.person, style=body.style)
        return edit(full_edit(job_id), edits.set_zoom, body.from_word, body.to_word, body.zoom, body.style, body.at)

    # ---- people ----------------------------------------------------------------------------
    @app.post("/api/jobs/{job_id}/people")
    def post_people(job_id: str):
        job = full_edit(job_id)
        if job.status().get("state") in ("queued", "processing"):
            raise HTTPException(409, "This video is still being edited.")
        return edit(job, cast.find)

    @app.post("/api/jobs/{job_id}/who")
    def post_who(job_id: str, body: WhoBody):
        return edit(full_edit(job_id), cast.assign, body.ids, body.person, body.name)

    @app.post("/api/jobs/{job_id}/people/{pid}")
    def post_person(job_id: str, pid: str, body: PersonBody):
        if body.clip:
            return edit(full_edit(job_id), cast.place, pid, body.clip, body.box)
        return edit(full_edit(job_id), cast.rename, pid, body.name or "")

    @app.post("/api/jobs/{job_id}/show")
    def post_show(job_id: str, body: ShowBody):
        return edit(full_edit(job_id), cast.show, body.from_word, body.to_word, body.show)

    @app.post("/api/jobs/{job_id}/camera")
    def post_camera(job_id: str, body: CameraBody):
        return edit(full_edit(job_id), camera.remix, body.amount)

    @app.delete("/api/jobs/{job_id}/segments/{seg_id}")
    def delete_segment(job_id: str, seg_id: str):
        return edit(full_edit(job_id), edits.remove_segment, seg_id)

    @app.post("/api/jobs/{job_id}/pool")
    async def post_pool(job_id: str, files: list[UploadFile] = File(...)):
        """The image box: pictures the AI can choose from, at any time."""
        job = full_edit(job_id)
        if job.status().get("state") == "archived":
            raise HTTPException(409, "The media of this video was deleted, so it can't be edited any more.")
        notes = await fill_box(job, files)
        return {**await run_in_threadpool(state, job), "notes": notes}

    @app.delete("/api/jobs/{job_id}/pool/{image_id}")
    def delete_pool(job_id: str, image_id: str):
        return edit(full_edit(job_id), pool.remove, image_id)

    @app.post("/api/jobs/{job_id}/overlays")
    def post_overlay(job_id: str, body: OverlayBody):
        return edit(full_edit(job_id), edits.add_overlay, body.at_word, body.until_word, body.kind,
                    query=body.query, media=body.media, position=body.position)

    @app.post("/api/jobs/{job_id}/overlays/upload")
    async def upload_new_overlay(job_id: str, at_word: int = Form(...), until_word: int = Form(...),
                                 file: UploadFile = File(...)):
        job = full_edit(job_id)
        data = await file.read(16 * 1024 * 1024 + 1)
        if len(data) > 16 * 1024 * 1024:
            raise HTTPException(413, "Image too large (16 MB max)")
        return edit(job, edits.add_overlay_upload, at_word, until_word, data, file.filename or "pasted.png")

    @app.post("/api/jobs/{job_id}/overlays/{ov_id}")
    def patch_overlay(job_id: str, ov_id: str, body: OverlayPatch):
        job = full_edit(job_id)
        if body.asset:
            return edit(job, edits.choose_asset, ov_id, body.asset)
        if body.next:
            return edit(job, edits.next_asset, ov_id)
        if body.query is not None:
            return edit(job, edits.requery, ov_id, body.query)
        return edit(job, edits.update_overlay, ov_id, position=body.position,
                    at_word=body.at_word, until_word=body.until_word)

    @app.post("/api/jobs/{job_id}/overlays/{ov_id}/upload")
    async def upload_overlay(job_id: str, ov_id: str, file: UploadFile = File(...)):
        job = full_edit(job_id)
        data = await file.read(16 * 1024 * 1024 + 1)
        if len(data) > 16 * 1024 * 1024:
            raise HTTPException(413, "Image too large (16 MB max)")
        return edit(job, edits.upload_asset, ov_id, data, file.filename or "upload")

    @app.delete("/api/jobs/{job_id}/overlays/{ov_id}")
    def delete_overlay(job_id: str, ov_id: str):
        return edit(full_edit(job_id), edits.remove_overlay, ov_id)

    @app.post("/api/jobs/{job_id}/music")
    def post_music(job_id: str, body: MusicBody):
        return edit(full_edit(job_id), edits.set_music, enabled=body.enabled, mood=body.mood,
                    track=body.track, volume_db=body.volume_db, next_track=body.next)

    @app.post("/api/jobs/{job_id}/sounds")
    def post_sound(job_id: str, body: SoundBody):
        return edit(full_edit(job_id), edits.add_sound, body.file or "", at=body.at, word=body.word, volume_db=body.volume_db or 0.0)

    @app.post("/api/jobs/{job_id}/sounds/{sound_id}")
    def change_sound(job_id: str, sound_id: str, body: SoundBody):
        return edit(full_edit(job_id), edits.update_sound, sound_id, file=body.file, at=body.at, volume_db=body.volume_db)

    @app.delete("/api/jobs/{job_id}/sounds/{sound_id}")
    def delete_sound(job_id: str, sound_id: str):
        return edit(full_edit(job_id), edits.remove_sound, sound_id)

    @app.post("/api/jobs/{job_id}/framing")
    def post_framing(job_id: str, body: FramingBody):
        return edit(full_edit(job_id), edits.set_framing, body.kind, clip_id=body.clip, at=body.at, box=body.box)

    @app.post("/api/jobs/{job_id}/review")
    def post_review(job_id: str):
        job = full_edit(job_id)
        if not job.has("plan.json"):
            raise HTTPException(400, "Job hasn't finished processing")
        from editor import review

        def task():
            job.set_status("rendering", "review", "AI review: rendering preview")
            plan_v = job.load("plan.json", dict)["version"]
            if job.status().get("preview_version") != plan_v:
                render_job(job, "preview")
            job.set_status("rendering", "review", "AI review: checking the edit")
            rv = review.review(job)
            if rv.get("auto", {}).get("applied"):
                job.set_status("rendering", "preview", "Rendering AI review fixes")
                render_job(job, "preview")
            else:
                job.set_status("ready", message=f"AI review done ({len(rv['issues'])} notes)")
        worker.submit(job, "review", task, coalesce=True, queued_message="AI review queued")
        return state(job)

    @app.post("/api/jobs/{job_id}/review/apply")
    def post_review_apply(job_id: str, body: IndexBody):
        from editor import review
        return edit(full_edit(job_id), review.apply_one, body.index)

    @app.post("/api/jobs/{job_id}/review/fix")
    def post_review_fix(job_id: str, body: NotesBody):
        """Let the AI solve notes that came without a fix."""
        from editor import review
        try:
            return edit(full_edit(job_id), review.fix_notes, body.indexes)
        except llm.LLMUnavailable as e:
            raise HTTPException(400, f"The AI isn't reachable right now: {e}")

    @app.post("/api/jobs/{job_id}/ai")
    def post_ai(job_id: str, body: PromptBody):
        job = get_job(job_id)
        try:
            result = ai_edit(job, body.prompt, selected=body.selected, playhead=body.playhead)
        except (edits.EditError, llm.LLMUnavailable) as e:
            raise HTTPException(400, str(e))
        return {"result": result, "state": state(job)}

    @app.post("/api/jobs/{job_id}/undo")
    def post_undo(job_id: str):
        job = get_job(job_id)
        label = edits.undo(job)
        if label is None:
            raise HTTPException(400, "Nothing to undo")
        return {"undone": label, "state": state(job)}

    @app.post("/api/jobs/{job_id}/render")
    def post_render(job_id: str, body: RenderBody):
        if body.quality not in ("preview", "final"):
            raise HTTPException(400, "quality must be preview or final")
        job = get_job(job_id)
        if not job.has("plan.json"):
            raise HTTPException(400, "Job hasn't finished processing")
        queue_render(job, body.quality)
        return state(job)

    @app.get("/api/jobs/{job_id}/download/{kind}")
    def download(job_id: str, kind: str):
        job = get_job(job_id)
        if kind == "export":
            p, mime = job.dir / "out" / f"{job.id}_export.zip", "application/zip"
            if p.exists():
                return FileResponse(p, media_type=mime, filename=p.name)
            raise HTTPException(404, "Export not built yet")
        if kind == "final":
            p, mime = latest_output(job, "final"), "video/mp4"
        elif kind == "srt":
            p, mime = write_captions(job, styled=False) if job.has("plan.json") else None, "text/plain"
        else:
            raise HTTPException(404)
        if p is None or not p.exists():
            raise HTTPException(404, "Not rendered yet")
        ext = ".mp4" if kind == "final" else ".srt"
        return FileResponse(p, media_type=mime, filename=f"{job.id}{ext}")

    @app.post("/api/jobs/{job_id}/cleanup")
    def cleanup(job_id: str):
        """'Uploaded' - delete all media, keep the small JSON files as history."""
        job = get_job(job_id)
        if job.status().get("state") in ("queued", "processing", "rendering"):
            raise HTTPException(409, "Job is busy")
        freed = purge.clear_media(job, "Media deleted after upload")
        if purge.folder_bytes(job):
            raise HTTPException(409, "Some files are still open, so not everything was deleted. Close the video in other tabs, then try again.")
        return {"freed_mb": round(freed / 1e6, 1)}

    @app.post("/api/jobs/{job_id}/redo")
    def post_redo(job_id: str, body: BriefBody | None = None):
        job = full_edit(job_id)
        if not job.has("transcript.json") or not (job.dir / "media").exists():
            raise HTTPException(400, "This job's media is gone, so it can't be redone. Upload it again.")
        if job.status().get("state") in ("queued", "processing", "rendering"):
            raise HTTPException(409, "Job is busy")
        use_llm = bool(llm.available())
        worker.submit(job, "redo", lambda: redo(job, use_llm=use_llm, brief=body.brief if body else None), queued_message="Redo queued")
        return state(job)

    @app.post("/api/jobs/{job_id}/export")
    def post_export(job_id: str):
        job = full_edit(job_id)
        if not job.has("plan.json"):
            raise HTTPException(400, "Job hasn't finished processing")

        def task():
            if job.load("plan.json", dict)["version"] not in (job.status().get("preview_version"), job.status().get("final_version")):
                job.set_status("rendering", "preview", "Rendering your changes for the export")
                render_job(job, "preview")
            job.set_status("rendering", "export", "Building DaVinci/Premiere export")
            export.export_bundle(job)
            job.set_status("ready", message="Export ready")
        worker.submit(job, "export", task, coalesce=True, quick=True, queued_message="Export queued")
        return state(job)

    @app.delete("/api/jobs/{job_id}")
    def delete_job(job_id: str):
        """The whole video: media, renders and edit history. Clips made from a long recording stay."""
        job = get_job(job_id)
        if job.status().get("state") in ("processing", "rendering"):
            raise HTTPException(409, "It's being worked on right now. Delete it when that's done.")
        try:
            freed = purge.delete(job, worker)
        except purge.InUse as e:
            raise HTTPException(409, str(e))
        return {"deleted": job_id, "freed_mb": round(freed / 1e6, 1)}

    return app


def tailscale_ip() -> str:
    try:
        out = subprocess.run(["tailscale", "ip", "-4"], capture_output=True, text=True, timeout=10)
        lines = out.stdout.strip().splitlines() if out.returncode == 0 else []
        return lines[0].strip() if lines else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def resolve_host(host: str, wait_s: float = 60) -> str:
    """"auto" = this machine's Tailscale IP. At login Tailscale may still be connecting, so
    wait for it a little before falling back to localhost-only."""
    if host != "auto":
        return host
    if not shutil.which("tailscale"):       # only used on this PC
        return "127.0.0.1"
    deadline = time.time() + wait_s
    while True:
        ip = tailscale_ip()
        if ip or time.time() >= deadline:
            break
        time.sleep(5)
    if not ip:
        print("  Tailscale isn't connected - listening on 127.0.0.1 only (not reachable from the Mac).")
    return ip or "127.0.0.1"


def running(url: str) -> bool:
    """Is the editor already answering at this address?"""
    try:
        with urllib.request.urlopen(f"{url}/api/info", timeout=2) as r:
            return r.status == 200
    except (OSError, ValueError):
        return False


def _open_when_ready(url: str) -> None:
    for _ in range(60):
        if running(url):
            webbrowser.open(url)
            return
        time.sleep(0.5)


def serve(host: str | None = None, port: int | None = None, open_browser: bool = False) -> None:
    """open_browser is for the desktop shortcut: a second click just opens the page."""
    import uvicorn

    w = settings().web
    h = resolve_host(host or w.host)
    p = port or w.port
    url = f"http://{h}:{p}"
    if open_browser:
        if running(url):
            print(f"\n  Already running -> {url}\n")
            webbrowser.open(url)
            return
        threading.Thread(target=_open_when_ready, args=(url,), daemon=True).start()
        print("\n  Keep this window open while you edit. Close it to stop the editor.")
    print(f"\n  AI Shorts Editor -> {url}\n", flush=True)
    uvicorn.run(create_app(), host=h, port=p, log_level="warning")
