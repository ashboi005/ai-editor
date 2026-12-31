"""The list of videos on the page: names to read, a picture of each, and one page at a time.

Listing must stay quick with hundreds of videos, so it reads only the small status files of all of
them, and looks closer only at the ones on the page that is shown.
"""

from __future__ import annotations

import json
import os
import re
import threading
from datetime import datetime
from pathlib import Path

from editor import ff
from editor.job import Job, jobs_root

STAMP = re.compile(r"^(\d{8}-\d{6})(?:-|$)")
WORKING = ("queued", "processing", "rendering")
_drawing = threading.Semaphore(3)       # a page asks for all its pictures at once


def made_at(job_id: str) -> datetime | None:
    m = STAMP.match(job_id)
    try:
        return datetime.strptime(m[1], "%Y%m%d-%H%M%S") if m else None
    except ValueError:
        return None


def title(job_id: str, status: dict) -> str:
    """What the user called it, else what the folder name says without its time stamp (and with
    the apostrophe that folder names lose)."""
    if status.get("title"):
        return status["title"]
    name = STAMP.sub("", job_id).replace("-", " ").strip()
    if m := re.fullmatch(r"(\d{4}) (\d\d) (\d\d)( \d\d)*", name):       # OBS names files after the clock
        try:
            d = datetime(int(m[1]), int(m[2]), int(m[3]))
            return f"Recording from {d.day} {d:%B}"
        except ValueError:
            pass
    if re.fullmatch(r"[\d ]*", name):        # a phone's file number says nothing: the hook on the video does
        when = made_at(job_id)
        plan = _json(jobs_root() / job_id / "plan.json") or {}
        return plan.get("hook_text") or (f"Video from {when.day} {when:%B}" if when else name or "Untitled")
    return re.sub(r"(?<=\w) s\b", "'s", name)


def rename(job: Job, name: str) -> None:
    with job._io:
        data = job.status()
        data.pop("title", None)
        if name.strip():
            data["title"] = name.strip()[:80]
        job.save("status.json", data)


def _size(folder: str) -> int:
    total = 0
    try:
        with os.scandir(folder) as entries:
            for e in entries:
                total += _size(e.path) if e.is_dir(follow_symlinks=False) else e.stat().st_size
    except FileNotFoundError:           # being deleted right now
        pass
    return total


def _json(p: Path):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _kind(d: Path, status: dict) -> str:
    if (d / "session.json").exists():
        return "recording"
    if (d / "captions_only.json").exists():
        return "captions"
    return "clip" if status.get("parent") else "video"


def _matches(it: dict, show: str) -> bool:
    if show == "working":
        return it["status"].get("state") in WORKING
    if show == "recordings":
        return it["kind"] == "recording"
    if show == "final":
        return it["final"]
    if show == "unfinished":
        return not it["final"] and it["kind"] != "recording" and it["status"].get("state") != "archived"
    return True


SHOWS = ("all", "working", "unfinished", "final", "recordings")


def page(number: int = 1, per: int = 12, show: str = "all", q: str = "", sort: str = "new") -> dict:
    found = []
    for d in jobs_root().iterdir():
        if not d.is_dir():
            continue
        status = _json(d / "status.json") or {"state": "ready" if (d / "plan.json").exists() else "new", "stage": "", "message": ""}
        final = status.get("final_file")
        found.append({"id": d.name, "title": title(d.name, status), "status": status, "kind": _kind(d, status),
                      "final": bool(final and (d / "out" / final).exists())})
    names = {it["id"]: it["title"] for it in found}
    want = q.lower().split()
    found = [it for it in found if all(w in f"{it['title']} {names.get(it['status'].get('parent'), '')}".lower() for w in want)]
    counts = {s: sum(_matches(it, s) for it in found) for s in SHOWS}
    found = [it for it in found if _matches(it, show)]
    found.sort(key=lambda it: (it["status"].get("updated") or "" if sort == "touched" else "", it["id"]), reverse=True)
    pages = max(1, -(-len(found) // per))
    number = min(max(1, number), pages)
    shown = found[(number - 1) * per:number * per]
    for it in shown:
        d = jobs_root() / it["id"]
        when = made_at(it["id"])
        it["made"] = when.isoformat() if when else None
        it["parent"] = names.get(it["status"].get("parent"))
        it["mb"] = round(_size(str(d)) / 1e6, 1)
        plan = _json(d / "plan.json")
        it["duration"] = round(sum(r["end"] - r["start"] for r in plan.get("ranges", [])), 1) if plan else None
        it["topics"] = len((_json(d / "session.json") or {}).get("topics", [])) if it["kind"] == "recording" else None
        src = _picture_source(d, it["status"])
        have = d / "thumb.jpg"
        it["thumb"] = f"/api/jobs/{it['id']}/thumb?v={int((src or have).stat().st_mtime)}" if src or have.exists() else None
    return {"items": shown, "page": number, "pages": pages, "total": len(found), "counts": counts}


def _picture_source(d: Path, status: dict) -> Path | None:
    for q in ("preview", "final"):
        name = status.get(f"{q}_file")
        if name and (d / "out" / name).exists():
            return d / "out" / name
    for c in _json(d / "clips.json") or []:
        if c.get("role") != "still" and c.get("media") and (p := d / c["media"]).exists():
            return p
    return None


def picture(job: Job) -> Path | None:
    """A small picture of the video as it is now. It stays when the big files are deleted."""
    out, src = job.dir / "thumb.jpg", _picture_source(job.dir, job.status())
    if src is None:
        return out if out.exists() else None
    if out.exists() and out.stat().st_mtime >= src.stat().st_mtime:
        return out
    with _drawing:
        for at in ("1.2", "0"):         # shorter than that: the first picture
            try:
                data = ff.run_bytes(["-ss", at, "-i", str(src), "-frames:v", "1", "-vf", "scale=360:-2", "-q:v", "4", "-f", "mjpeg", "-"])
            except ff.FFmpegError:
                continue
            tmp = job.dir / f".thumb-{threading.get_ident()}.tmp"
            tmp.write_bytes(data)
            try:
                os.replace(tmp, out)
            except PermissionError:     # being sent to another page right now
                tmp.unlink(missing_ok=True)
            return out if out.exists() else None
    return out if out.exists() else None
