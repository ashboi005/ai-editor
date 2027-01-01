"""Export the edit for DaVinci Resolve / Premiere: a zip with an FCP7 XML timeline, the media it
uses, the image cards, the music track and the captions.

Timeline layout (1080x1920, 30 fps):
  V1  talking clip pieces (every cut)          A1  talking audio
  V2  b-roll / screenshots for layouts          A2  music (level as in the edit)
  V3  image cards (PNG with rounded card)      A3+ sound effects
Captions come as captions.srt (import as subtitles) and captions.ass.
Layout compositing (split / bubble / blur fill) is not rebuilt in the NLE: V2 clips sit at full
frame so you can position them; the rendered final.mp4 is included as a reference when present.
"""

from __future__ import annotations

import shutil
import zipfile
from pathlib import Path
from urllib.parse import quote
from xml.sax.saxutils import escape

from editor import cards, dereverb, ff, loudness, people, sfx
from editor import music as music_mod
from editor.config import settings
from editor.job import Job
from editor.models import Asset, Clip, EditPlan, Word
from editor.pipeline import latest_output, load_assets, write_captions
from editor.timeline import overlay_window, place_words, total


def _url(p: Path) -> str:
    return "file://localhost/" + quote(p.resolve().as_posix().lstrip("/"))


class XmlBuilder:
    def __init__(self, fps: int, W: int, H: int):
        self.fps, self.W, self.H = fps, W, H
        self.files: dict[str, str] = {}   # path -> file id (first use writes the full <file>)
        self.n = 0

    def rate(self) -> str:
        return f"<rate><timebase>{self.fps}</timebase><ntsc>FALSE</ntsc></rate>"

    def file_xml(self, path: Path, name: str, dur_f: int, w: int, h: int, audio: bool, still: bool) -> str:
        key = str(path)
        if key in self.files:
            return f'<file id="{self.files[key]}"/>'
        fid = f"file-{len(self.files) + 1}"
        self.files[key] = fid
        media = ""
        if w:
            media += (f"<video><samplecharacteristics><width>{w}</width><height>{h}</height>"
                      f"</samplecharacteristics></video>")
        if audio:
            media += ("<audio><samplecharacteristics><depth>16</depth><samplerate>48000</samplerate>"
                      "</samplecharacteristics><channelcount>2</channelcount></audio>")
        return (f'<file id="{fid}"><name>{escape(name)}</name><pathurl>{_url(path)}</pathurl>'
                f"{self.rate()}<duration>{dur_f}</duration><media>{media}</media></file>")

    def clip(self, path: Path, name: str, start: int, end: int, src_in: int, src_dur: int,
             w: int = 0, h: int = 0, audio: bool = False, kind: str = "video",
             still: bool = False, level_db: float | None = None) -> str:
        self.n += 1
        filters = ""
        if level_db is not None:
            gain = 10 ** (level_db / 20)
            filters = ("<filter><effect><name>Audio Levels</name><effectid>audiolevels</effectid>"
                       "<effecttype>audiolevels</effecttype><mediatype>audio</mediatype>"
                       f"<parameter><parameterid>level</parameterid><name>Level</name>"
                       f"<value>{gain:.4f}</value></parameter></effect></filter>")
        src = ""
        if kind == "audio":
            src = "<sourcetrack><mediatype>audio</mediatype><trackindex>1</trackindex></sourcetrack>"
        return (f'<clipitem id="clip-{self.n}"><name>{escape(name)}</name>'
                f"<duration>{src_dur}</duration>{self.rate()}<start>{start}</start><end>{end}</end>"
                f"<in>{src_in}</in><out>{src_in + (end - start)}</out>"
                f"{self.file_xml(path, name, src_dur, w, h, audio, still)}{src}{filters}</clipitem>")


def build_xml(job: Job, clips: list[Clip], words: list[Word], plan: EditPlan,
              assets: dict[str, Asset], media_root: Path, name: str) -> str:
    v = settings().video
    fps, W, H = v.fps, v.width, v.height
    by_id = {c.id: c for c in clips}
    placed = place_words(words, plan.ranges)
    length = total(plan.ranges)
    ps = people.pieces(job, clips, plan, placed, fps)
    x = XmlBuilder(fps, W, H)
    F = lambda s: int(round(s * fps))  # noqa: E731

    def media_path(c: Clip) -> Path:
        return media_root / Path(c.media).name

    v1, v2, v3, a1, a2 = [], [], [], [], []
    for p in ps:
        c = by_id[p.clip]
        st, en = F(p.out_start), F(p.out_end)
        v1.append(x.clip(media_path(c), Path(c.src).name, st, en, F(p.src_start), F(c.duration),
                         c.width, c.height, audio=True))
        a1.append(x.clip(media_path(c), Path(c.src).name, st, en, F(p.src_start), F(c.duration),
                         c.width, c.height, audio=True, kind="audio"))
    # b-roll per segment (one clipitem per contiguous run of pieces of the same segment)
    runs: list[list] = []
    for p in ps:
        if p.seg and p.seg.layout != "face" and p.seg.media in by_id:
            if runs and runs[-1][0].seg.id == p.seg.id and abs(runs[-1][-1].out_end - p.out_start) < 1e-6:
                runs[-1].append(p)
            else:
                runs.append([p])
    for run in runs:
        seg, c = run[0].seg, by_id[run[0].seg.media]
        if not c.media:
            continue
        st, en = F(run[0].out_start), F(run[-1].out_end)
        still = c.role.value == "still"
        if seg.synced and c.sync_offset is not None and c.sync_to == run[0].clip:
            src_in = max(0, F(run[0].src_start + c.sync_offset))
        else:
            src_in = F(seg.media_start + (run[0].out_start - run[0].seg_out_start))
        whole = F(c.duration)
        while c.pool and not still and whole > 0 and src_in + en - st > whole:      # it starts over when it ends
            src_in %= whole
            part = min(whole - src_in, en - st)
            v2.append(x.clip(media_path(c), Path(c.src).name, st, st + part, src_in, whole, c.width, c.height, still=False))
            st, src_in = st + part, 0
        if en <= st:
            continue
        dur = max(whole, en - st + src_in) if not still else en - st
        v2.append(x.clip(media_path(c), Path(c.src).name, st, en, 0 if still else src_in, dur,
                         c.width, c.height, still=still))
    for ov in plan.overlays:
        a = assets.get(ov.asset or "")
        win = overlay_window(ov, placed, length)
        if not a or not win:
            continue
        card = media_root / f"card_{ov.id}.png"
        if card.exists():
            st, en = F(win[0]), F(win[1])
            v3.append(x.clip(card, f"{ov.id} {a.title[:40]}", st, en, 0, en - st, 1, 1, still=True))
    m = plan.music
    track = music_mod.resolve(m)
    if track and m:
        path, _ = track
        dest = media_root / path.name
        st, en = 0, F(length)
        # Same balance as the render, relative to the voice as recorded (it isn't normalized here).
        spoken = loudness.voice_level(job, clips, plan.ranges)
        base = spoken if spoken is not None else settings().video.target_lufs
        level = max(-50.0, min(12.0, base - music_mod.section_lufs(path, max(0.0, m.offset), length) + m.volume_db))
        a2.append(x.clip(dest, path.name, st, en, F(m.offset), F(m.offset) + en + 1,
                         audio=True, kind="audio", level_db=level))

    # Sound effects that overlap need tracks of their own.
    fx: list[list] = []
    spoken = loudness.voice_level(job, clips, plan.ranges) if plan.sounds else None
    for p in sfx.placed(plan):
        st, en = F(p.start), max(F(p.start) + 1, F(p.start + p.length))
        row = next((r for r in fx if r[0] <= st), None)
        if row is None:
            fx.append(row := [0, []])
        row[0] = en
        row[1].append(x.clip(media_root / _sound_name(p), p.effect.title, st, en, F(p.skip), max(1, F(p.effect.duration)), audio=True, kind="audio",
                             level_db=min(12.0, sfx.gain(p, spoken if spoken is not None else settings().video.target_lufs))))

    def track(items: list[str]) -> str:
        return f"<track>{''.join(items)}</track>"
    video = "".join(track(t) for t in (v1, v2, v3) if t)
    audio = "".join(track(t) for t in (a1, a2, *(r[1] for r in fx)) if t)
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE xmeml>\n<xmeml version="4">'
            f"<sequence><name>{escape(name)}</name><duration>{F(length)}</duration>{x.rate()}"
            "<media><video><format><samplecharacteristics>"
            f"{x.rate()}<width>{W}</width><height>{H}</height><pixelaspectratio>square</pixelaspectratio>"
            f"</samplecharacteristics></format>{video}</video>"
            f"<audio>{audio}</audio></media></sequence></xmeml>\n")


def _sound_name(p: sfx.Placed) -> str:
    return f"sound_{p.path.name}"


README = """Exported from AI Shorts Editor
================================

DaVinci Resolve: File > Import > Timeline... > timeline.xml
  (if clips show as offline: select them in the Media Pool > Relink > choose this folder's media/)
Premiere Pro:   File > Import > timeline.xml

Tracks: V1 talking clip (all cuts) | V2 screenshots / recordings | V3 image cards
        A1 voice | A2 music (level set as in the edit) | A3 and up: sound effects
Captions: import captions.srt as subtitles (captions.ass has the styled version).
Layouts (split, bubble, blur fill) are not rebuilt - V2 sits full-frame; reference.mp4 shows
the rendered edit.
"""


def export_bundle(job: Job) -> Path:
    """Write out/<job>_export.zip and return its path."""
    clips = job.load("clips.json", list[Clip])
    words = job.load("words.json", list[Word])
    plan = job.load("plan.json", EditPlan)
    assets = load_assets(job)
    out_dir = job.dir / "out"
    stage = out_dir / "export"
    shutil.rmtree(stage, ignore_errors=True)
    media = stage / "media"
    media.mkdir(parents=True)

    used = {r.clip for r in plan.ranges} | {s.media for s in plan.segments if s.media}
    for c in clips:
        if c.id in used and c.media and (job.dir / c.media).exists():
            if dry := dereverb.voice(job, c, plan):
                ff.run(["-i", str(job.dir / c.media), "-i", str(job.dir / dry), "-map", "0:v:0", "-map", "1:a:0", "-c", "copy",
                        "-movflags", "+faststart", str(media / Path(c.media).name)])
            else:
                _link_or_copy(job.dir / c.media, media / Path(c.media).name)
    for ov in plan.overlays:
        a = assets.get(ov.asset or "")
        if a and (job.dir / a.path).exists():
            cards.make_card(job.dir / a.path, media / f"card_{ov.id}.png", a.kind)
    track = music_mod.resolve(plan.music)
    if track:
        _link_or_copy(track[0], media / track[0].name)
    for p in sfx.placed(plan):
        if not (media / _sound_name(p)).exists():
            _link_or_copy(p.path, media / _sound_name(p))
    xml = build_xml(job, clips, words, plan, assets, media, job.id)
    (stage / "timeline.xml").write_text(xml, encoding="utf-8")
    write_captions(job)
    for name in ("captions.srt", "captions.ass"):
        if job.has(name):
            shutil.copy2(job.file(name), stage / name)
    st = job.status()
    quality = "final" if st.get("final_version") == plan.version else "preview"
    ref = latest_output(job, quality)
    if ref:
        _link_or_copy(ref, stage / "reference.mp4")
    (stage / "README.txt").write_text(README, encoding="utf-8")

    zpath = out_dir / f"{job.id}_export.zip"
    tmp = out_dir / f".tmp_{zpath.name}"
    with zipfile.ZipFile(tmp, "w") as z:
        for f in sorted(stage.rglob("*")):
            if f.is_file():
                # Video/audio are already compressed; storing them is much faster.
                comp = zipfile.ZIP_STORED if f.suffix.lower() in (".mp4", ".mp3", ".m4a", ".png", ".jpg") \
                    else zipfile.ZIP_DEFLATED
                z.write(f, f.relative_to(stage).as_posix(), compress_type=comp)
    tmp.replace(zpath)
    shutil.rmtree(stage, ignore_errors=True)
    return zpath


def _link_or_copy(src: Path, dest: Path) -> None:
    """Hard link when possible (same drive, no extra disk space), else copy."""
    try:
        dest.hardlink_to(src)
    except OSError:
        shutil.copy2(src, dest)
