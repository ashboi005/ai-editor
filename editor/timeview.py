"""What the timeline page draws and plays.

The page plays the edit itself, straight from the source clips, so a change shows at once instead
of after a render. Everything it needs to look like the render comes from the same functions the
render uses: pieces, zooms, card places, caption lines.
"""

from __future__ import annotations

import threading
from urllib.parse import quote

from editor import captions as cap
from editor import dereverb, ff, fonts, loudness, people, render, sfx
from editor import music as music_mod
from editor import zoom as zooming
from editor.config import settings
from editor.job import Job
from editor.models import CAPTION_OUTLINES, Clip, EditPlan, Role, Word
from editor.pipeline import load_assets
from editor.timeline import offsets, place_words, total

LIVE_SIDE = 540        # short side of the copies the page plays
THUMB_EVERY = 2        # seconds between film-strip pictures
THUMB_H = 54
THUMB_COLS = 20
WAVE_HZ = 50


def build(job: Job) -> dict:
    clips = job.load("clips.json", list[Clip])
    words = job.load("words.json", list[Word])
    plan = job.load("plan.json", EditPlan)
    v, c = settings().video, settings().captions
    W, H, fps = v.width, v.height, v.fps
    by_id = {x.id: x for x in clips}
    placed = place_words(words, plan.ranges)
    ps = people.pieces(job, clips, plan, placed, fps)
    length = round(total(plan.ranges) * fps) / fps
    url = f"/jobs/{job.id}/"

    runs = [{"clip": r.clip, "s": r.start, "e": r.end, "t": t} for r, t in zip(plan.ranges, offsets(plan.ranges))]
    blocks = []
    for r in runs:
        marks = sorted(s.t for s in plan.splits if s.clip == r["clip"] and r["s"] + 1 / fps < s.t < r["e"] - 1 / fps)
        for a, b in zip([r["s"], *marks], [*marks, r["e"]]):
            blocks.append({"clip": r["clip"], "s": a, "e": b, "t": r["t"] + a - r["s"]})

    segs = []
    for s in plan.segments:
        mine = [p for p in ps if p.seg is not None and p.seg.id == s.id]
        if not mine:
            continue
        z = zooming.for_segment(job, s, ps, by_id, W, H, fps)
        media = by_id.get(s.media or "")
        segs.append({"id": s.id, "t": mine[0].seg_out_start, "te": mine[-1].out_end, "layout": s.layout if media else "face",
                     "media": s.media, "media_start": s.media_start,
                     "sync": media.sync_offset if media and s.synced and media.sync_to == mine[0].clip else None,
                     "zoom": z and {"z": z.z, "style": z.style, "fx": z.fx, "fy": z.fy, "frames": z.frames,
                                    "begin": z.begin, "stay": z.stay}})
    views = []       # which part of the clip shows when, if it isn't all of it
    for p in ps:
        if p.view is None or (p.seg and p.seg.layout == "cutaway" and p.seg.media in by_id):
            continue
        lay = p.seg.layout if p.seg and p.seg.media in by_id else "face"
        (x, y, w, h), mode = p.view.crop(by_id[p.clip], *render.talk_area(lay, W, H), W)
        row = {"t": p.out_start, "te": p.out_end, "x": x, "y": y, "w": w, "h": h, "fit": mode == "fitblur"}
        if views and abs(views[-1]["te"] - row["t"]) < 1e-6 and all(views[-1][k] == row[k] for k in ("x", "y", "w", "h", "fit")):
            views[-1]["te"] = row["te"]
        else:
            views.append(row)
    shown = render.shown_cards(job, by_id, plan, load_assets(job), placed, ps, length, W, H)

    on, look = cap.canvas(look=plan.look), plan.look
    face = fonts.face(look)
    lines = []
    for g, end in cap.schedule(placed, plan.captions, total(plan.ranges)):
        units = cap._units(g, plan.keep_together) if look.style == "single" else [g]
        for i, u in enumerate(units):
            lines.append({"t": u[0].start, "te": units[i + 1][0].start if i + 1 < len(units) else end,
                          "k": cap.fit(u, look, on) / 100,
                          "w": [{"x": cap._caption_text(p, look.caps).replace("\\\\", "\\"), "t": p.start} for p in u]})
    # Font sizes in ASS mean line height; browsers count the letters' box.
    em = c.font_size * cap.text_size(look, on) / fonts.height(on.font_file, on.font_index)

    return {
        "version": plan.version, "dry": plan.dry, "fps": fps, "length": length, "runs": runs, "blocks": blocks, "segs": segs, "views": views,
        "clips": {x.id: {"url": url + x.media, "role": x.role.value, "pool": x.pool, "w": x.width, "h": x.height,
                         "frame": x.frame if x.role == Role.talk else render._media_mode(x), "duration": x.duration}
                  for x in clips if x.media},
        "src": {w.id: [w.start, w.end] for w in words},
        "groups": [g for g in plan.captions if g],
        "cards": [{"id": x.ov.id, "t": x.start, "te": x.end, "y": x.y / H, "scale": x.scale / W,
                   "url": url + x.card.relative_to(job.dir).as_posix()} for x in shown],
        "caps": {"style": look.style, "color": look.color, "y": on.y(look) / H, "em": em / W,
                 "outline": c.outline * CAPTION_OUTLINES.get(look.outline, 1.0) / W, "font": f"cap-{face.font}-{face.weight}", "caps": look.caps, "big": c.highlight_scale / 100, "lines": lines},
        "hook": {"text": plan.hook_text, "te": min(c.hook_seconds, length),
                 "em": int(c.font_size * 0.8 * on.font_scale) / fonts.height(on.font_file, on.font_index) / W}
        if plan.hook_text else None,
        "music": _music(job, clips, plan, length),
        "sounds": _sounds(job, clips, plan),
    }


def _sounds(job: Job, clips: list[Clip], plan: EditPlan) -> list[dict]:
    if not (heard := sfx.placed(plan)):
        return []
    spoken = loudness.voice_level(job, clips, plan.ranges)
    voice = spoken if spoken is not None else settings().video.target_lufs
    return [{"id": p.sound.id, "file": p.effect.file, "title": p.effect.title, "url": "/sounds/" + quote(p.effect.file), "at": p.at, "t": p.start,
             "te": p.start + p.length, "skip": p.skip, "volume_db": p.sound.volume_db,
             "volume": min(1.0, 10 ** (sfx.gain(p, voice) / 20))} for p in heard]


def _music(job: Job, clips: list[Clip], plan: EditPlan, length: float) -> dict | None:
    track = music_mod.resolve(plan.music)
    if track is None or not plan.music:
        return None
    path, lufs = track
    try:
        lufs = music_mod.section_lufs(path, max(0.0, plan.music.offset), length)
    except OSError:
        pass
    spoken = loudness.voice_level(job, clips, plan.ranges)
    db = (spoken if spoken is not None else settings().video.target_lufs) - lufs + plan.music.volume_db
    return {"url": "/music/" + quote(path.name), "offset": plan.music.offset, "volume": min(1.0, 10 ** (db / 20))}


# ---- files for the page: small copies that jump quickly, film strips, loudness -----------------
_making: dict[str, threading.Lock] = {}
_guard = threading.Lock()


def media(job: Job, clip_id: str) -> dict:
    """Made the first time a clip is shown on the timeline (a few seconds per minute of video)."""
    clip = next(c for c in job.load("clips.json", list[Clip]) if c.id == clip_id)
    if clip.role == Role.still:
        return {}
    with _guard:
        lock = _making.setdefault(f"{job.id}/{clip_id}", threading.Lock())
    live = job.dir / "live"
    video, strip = live / f"{clip_id}.mp4", live / f"{clip_id}.jpg"
    with lock:
        live.mkdir(exist_ok=True)
        if not video.exists():
            tmp = live / f".tmp_{clip_id}.mp4"
            # A picture every 10 frames that doesn't depend on others: jumping there is instant.
            ff.run(["-i", clip.media, "-vf", f"scale='if(gt(iw,ih),-2,{LIVE_SIDE})':'if(gt(iw,ih),{LIVE_SIDE},-2)'",
                    *ff.video_encoder_args("preview"), "-g", "10", "-bf", "0", "-c:a", "copy", "-movflags", "+faststart",
                    tmp.relative_to(job.dir).as_posix()], cwd=job.dir)
            tmp.replace(video)
        if not strip.exists():
            tmp = live / f".tmp_{clip_id}.jpg"
            n = max(1, int(clip.duration / THUMB_EVERY) + 1)
            ff.run(["-i", video.relative_to(job.dir).as_posix(), "-an", "-vf",
                    f"fps=1/{THUMB_EVERY}:round=up,scale=-2:{THUMB_H},tile={THUMB_COLS}x{-(-n // THUMB_COLS)}", "-frames:v", "1",
                    tmp.relative_to(job.dir).as_posix()], cwd=job.dir)
            tmp.replace(strip)
        dry = dereverb.voice(job, clip, job.load("plan.json", EditPlan))
        if dry:
            quiet = live / f"{clip_id}.dry.mp4"
            if not quiet.exists():
                tmp = live / f".tmp_{clip_id}.dry.mp4"
                ff.run(["-i", str(video), "-i", str(job.dir / dry), "-map", "0:v:0", "-map", "1:a:0", "-c", "copy", "-movflags", "+faststart", str(tmp)])
                tmp.replace(quiet)
            video = quiet
    base = f"/jobs/{job.id}/live/"
    out = {"video": base + video.name, "strip": base + strip.name, "every": THUMB_EVERY, "cols": THUMB_COLS, "th": THUMB_H,
           "tw": round(THUMB_H * clip.width / clip.height / 2) * 2}
    if clip.role == Role.talk and clip_id in (loud := loudness.load(job, [clip])):
        out["wave"], out["hz"] = _wave(loud[clip_id].db), WAVE_HZ
    return out


def _wave(db) -> list[int]:
    """Loudness as 0-100, quiet room = 0."""
    import numpy as np
    step = loudness.FPS // WAVE_HZ
    db = db[:len(db) // step * step].reshape(-1, step).max(axis=1)
    if not len(db):
        return []
    lo, hi = np.percentile(db, 5), np.percentile(db, 99)
    return [int(x) for x in np.clip((db - lo) / max(6.0, hi - lo) * 100, 0, 100)]
