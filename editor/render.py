"""Build one FFmpeg filter graph from the edit plan and render preview or final MP4.

Graph shape:
  talk clips ─┐
  b-roll/stills┼─► per-piece layout (face / cutaway / split / bubble, zoom) ─► concat
  mask PNGs ──┘                                                                │
  image cards ─────────────────────────────► timed overlays ◄──────────────────┘
                                                   │
                                     ASS captions + hook ─► video out
  talk audio (per piece, micro-fades) ─► concat ─► [music ducked under voice] ─► loudnorm
"""

from __future__ import annotations

import math
import os
import shutil
from dataclasses import dataclass, field, replace
from pathlib import Path

from PIL import Image

from editor import cards, dereverb, faces, ff, loudness, people, sfx
from editor import music as music_mod
from editor import zoom as zooming
from editor.config import settings
from editor.job import Job
from editor.models import Asset, Clip, EditPlan, Overlay, Range, Role, Word
from editor.timeline import Piece, Placed, overlay_window, place_words, total
from editor.zoom import Zoom

SPLIT_TOP = zooming.SPLIT_TOP
BUBBLE_SIZE = 0.36      # bubble diameter as a share of frame width
BUBBLE_BOTTOM = 0.05    # gap under the bubble as a share of frame height
FADE_IN = 0.18


def snap(ranges: list[Range], fps: int) -> list[Range]:
    """Align cut points to frame boundaries so audio and video segments have equal length
    (otherwise tiny mismatches add up to A/V drift across many cuts)."""
    out = []
    for r in ranges:
        s = round(r.start * fps) / fps
        e = round(r.end * fps) / fps
        if e - s >= 1 / fps:
            out.append(Range(clip=r.clip, start=s, end=e))
    return out


def _even(n: float) -> int:
    return max(2, int(n) // 2 * 2)


@dataclass
class Graph:
    inputs: list[str] = field(default_factory=list)
    parts: list[str] = field(default_factory=list)
    n_inputs: int = 0
    n_labels: int = 0

    def inp(self, *args: str) -> int:
        self.inputs += list(args)
        self.n_inputs += 1
        return self.n_inputs - 1

    def label(self, prefix: str) -> str:
        self.n_labels += 1
        return f"{prefix}{self.n_labels}"

    def add(self, part: str) -> None:
        self.parts.append(part)


def frame(g: Graph, src: str, w: int, h: int, mode: str, zoom: Zoom | None = None, fps: int = 30, enlarge: bool = False) -> str:
    """Fit stream `src` into w x h. mode: fill (crop) | fitblur (letterbox over blur). Returns label.
    enlarge: a small part of a picture is blown up, which gets a better scaler and some sharpening."""
    how, crisp = (":flags=lanczos", ",cas=0.45") if enlarge else ("", "")
    out = g.label("fr")
    if mode != "fill":      # "speaker" without a known speaker shows the whole picture
        bg, fg, bgb, fgs = (g.label(x) for x in ("bg", "fg", "bgb", "fgs"))
        bw, bh = _even(w / 4), _even(h / 4)
        g.add(f"[{src}]split=2[{bg}][{fg}]")
        g.add(f"[{bg}]scale={bw}:{bh}:force_original_aspect_ratio=increase,crop={bw}:{bh},"
              f"gblur=sigma=10,scale={w}:{h},eq=brightness=-0.06[{bgb}]")
        g.add(f"[{fg}]scale={w}:{h}:force_original_aspect_ratio=decrease{how}{crisp}[{fgs}]")
        g.add(f"[{bgb}][{fgs}]overlay=(W-w)/2:(H-h)/2,setsar=1[{out}]")
    else:
        g.add(f"[{src}]scale={w}:{h}:force_original_aspect_ratio=increase{how},crop={w}:{h}{crisp},setsar=1[{out}]")
    if zoom is not None:
        zoomed = g.label("zm")
        g.add(f"[{out}]format=yuv420p,{zoom.filters(w, h, fps)},setsar=1[{zoomed}]")
        return zoomed
    return out


def talk_area(layout: str, W: int, H: int) -> tuple[int, int]:
    """The part of the frame the talk clip gets."""
    if layout == "split":
        return W, H - _even(H * SPLIT_TOP)
    return (_even(W * BUBBLE_SIZE),) * 2 if layout == "bubble" else (W, H)


def talk_frame(g: Graph, src: str, w: int, h: int, clip: Clip, p: Piece, W: int, mode: str, zoom: Zoom | None = None,
               fps: int = 30) -> str:
    """frame() for the talk clip: only the part that's shown (the person talking), if there is one."""
    enlarge = False
    if p.view is not None:
        (x, y, cw, ch), mode = p.view.crop(clip, w, h, W)
        cut = g.label("cr")
        g.add(f"[{src}]crop={cw}:{ch}:{x}:{y}[{cut}]")
        src, enlarge = cut, w > cw * 1.2
    return frame(g, src, w, h, mode, zoom, fps, enlarge)


def _media_mode(clip: Clip) -> str:
    return "fitblur" if clip.role == Role.still or clip.landscape else "fill"


# The ducking below lowers the music by about this much while someone speaks, so volume_db is the
# level under speech and the music rises gently in the gaps.
DUCK_DB = 4.5


@dataclass
class Shown:
    """An image card on screen: when, and where its top edge is at what scale."""
    ov: Overlay
    card: Path
    start: float
    end: float
    y: int
    scale: float


def shown_cards(job: Job, by_id: dict[str, Clip], plan: EditPlan, assets: dict[str, Asset], placed: list[Placed],
                ps: list[Piece], length: float, W: int, H: int) -> list[Shown]:
    out = []
    scale = W / settings().video.width
    hook_until = settings().captions.hook_seconds if plan.hook_text else 0.0
    for ov in plan.overlays:
        a = assets.get(ov.asset or "")
        win = overlay_window(ov, placed, length)
        if a is None or win is None or not (job.dir / a.path).exists():
            continue
        start, end = win
        card = job.dir / "cards" / f"card_{ov.id}_{a.id}.png"
        if not card.exists():
            cards.make_card(job.dir / a.path, card, a.kind)
        # Keep clear of the speaker's head: move the card (and shrink it if there's little room).
        with Image.open(card) as im:
            card_h = im.height * scale
        hooked = start < hook_until
        want = H * 0.10 if ov.position == "top" and not hooked else H * 0.40 - card_h / 2
        y, k = faces.place(card_h, want, faces.head(job, by_id, ps, start, end, W, H),
                           safe_top=H * (0.24 if hooked else 0.05),
                           captions_top=H * settings().captions.position_y - 70 * scale, gap=H * 0.008)
        out.append(Shown(ov, card, start, end, int(y), scale * k))
    return out


def build_graph(job: Job, clips: list[Clip], plan: EditPlan, words: list[Word], W: int, H: int,
                fps: int, captions: str | None, assets: dict[str, Asset] | None = None,
                music: tuple[Path, float] | None = None) -> Graph:
    by_id = {c.id: c for c in clips}
    assets = assets or {}
    placed = place_words(words, plan.ranges)
    ps = people.pieces(job, clips, plan, placed, fps)
    length = round(total(plan.ranges) * fps) / fps
    fade = settings().clean.cut_fade
    g = Graph()

    def media_clip(p: Piece) -> Clip | None:
        if p.seg is None or p.seg.layout == "face" or not p.seg.media:
            return None
        c = by_id.get(p.seg.media)
        return c if c and c.media and (job.dir / c.media).exists() else None

    layouts = []
    for p in ps:
        lay = p.seg.layout if p.seg else "face"
        if lay != "face" and media_clip(p) is None:
            lay = "face"  # missing media -> fall back instead of failing the render
        layouts.append(lay)

    # ---- talk clips: one input each, split per piece --------------------------------
    talk_v: dict[int, str] = {}
    talk_a: dict[int, str] = {}
    used = list(dict.fromkeys(p.clip for p in ps))
    for cid in used:
        clip = by_id[cid]
        idx = g.inp("-i", clip.media)
        vp = [i for i, p in enumerate(ps) if p.clip == cid and layouts[i] != "cutaway"]
        ap = [i for i, p in enumerate(ps) if p.clip == cid]
        if vp:
            labels = [g.label("tv") for _ in vp]
            g.add(f"[{idx}:v]setsar=1,fps={fps},split={len(vp)}" + "".join(f"[{x}]" for x in labels))
            talk_v.update(zip(vp, labels))
        labels = [g.label("ta") for _ in ap]
        dry = dereverb.voice(job, clip, plan)
        g.add(f"[{g.inp('-i', dry) if dry else idx}:a]aformat=sample_rates=48000:channel_layouts=stereo,asplit={len(ap)}"
              + "".join(f"[{x}]" for x in labels))
        talk_a.update(zip(ap, labels))

    # ---- b-roll / stills: one input per segment (or per synced clip) -----------------
    media_v: dict[int, str] = {}
    groups: dict[str, list[int]] = {}
    for i, p in enumerate(ps):
        if layouts[i] == "face":
            continue
        c = media_clip(p)
        synced = bool(p.seg.synced and c.sync_offset is not None and c.sync_to == p.clip)
        key = f"sync:{c.id}" if synced else f"seg:{p.seg.id}"
        groups.setdefault(key, []).append(i)
    for key, idxs in groups.items():
        first = ps[idxs[0]]
        c = media_clip(first)
        labels = [g.label("mv") for _ in idxs]
        outs = "".join(f"[{x}]" for x in labels)
        if key.startswith("sync:"):
            idx = g.inp("-i", c.media)
            g.add(f"[{idx}:v]setsar=1,fps={fps},split={len(idxs)}{outs}")
            for i, lab in zip(idxs, labels):
                p = ps[i]
                s = max(0.0, p.src_start + c.sync_offset)
                tl = g.label("mt")
                g.add(f"[{lab}]trim=start={s:.4f}:duration={p.duration:.4f},setpts=PTS-STARTPTS,"
                      f"tpad=stop_mode=clone:stop_duration={p.duration:.4f},"
                      f"trim=duration={p.duration:.4f}[{tl}]")
                media_v[i] = tl
            continue
        seg_len = ps[idxs[-1]].out_end - first.seg_out_start
        if c.role == Role.still:
            idx = g.inp("-loop", "1", "-framerate", str(fps), "-t", f"{seg_len + 0.2:.3f}", "-i", c.media)
            g.add(f"[{idx}:v]setsar=1,format=yuv420p,split={len(idxs)}{outs}")
        else:
            start = max(0.0, min(first.seg.media_start, max(0.0, c.duration - 0.1)))
            again = ["-stream_loop", "-1"] if c.pool and start + seg_len > c.duration else []
            idx = g.inp(*again, "-ss", f"{start:.3f}", "-t", f"{seg_len + 0.5:.3f}", "-i", c.media)
            g.add(f"[{idx}:v]setsar=1,fps={fps},tpad=stop_mode=clone:stop_duration={seg_len:.3f},"
                  f"split={len(idxs)}{outs}")
        for i, lab in zip(idxs, labels):
            p = ps[i]
            rel = p.out_start - p.seg_out_start
            tl = g.label("mt")
            g.add(f"[{lab}]trim=start={rel:.4f}:duration={p.duration:.4f},setpts=PTS-STARTPTS[{tl}]")
            media_v[i] = tl

    # ---- compose each piece ----------------------------------------------------------
    D = _even(W * BUBBLE_SIZE)
    cards_dir = job.dir / "cards"
    concat_in = []
    moves = {s.id: zooming.for_segment(job, s, ps, by_id, W, H, fps) for s in plan.segments}
    for i, p in enumerate(ps):
        lay = layouts[i]
        zoom = moves.get(p.seg.id) if p.seg else None
        if zoom is not None:
            zoom = replace(zoom, first=round((p.out_start - p.seg_out_start) * fps))
        talk = by_id[p.clip]
        tv = None
        if i in talk_v:
            tv = g.label("tt")
            g.add(f"[{talk_v[i]}]trim=start={p.src_start:.4f}:duration={p.duration:.4f},"
                  f"setpts=PTS-STARTPTS[{tv}]")
        if lay == "face":
            v = talk_frame(g, tv, W, H, talk, p, W, talk.frame, zoom, fps)
        elif lay == "cutaway":
            v = frame(g, media_v[i], W, H, _media_mode(media_clip(p)), zoom, fps)
        elif lay == "split":
            ht = _even(H * SPLIT_TOP)
            top = frame(g, media_v[i], W, ht, "fitblur", zoom, fps)
            bot = talk_frame(g, tv, W, H - ht, talk, p, W, "fill")
            v = g.label("sp")
            g.add(f"[{top}][{bot}]vstack=inputs=2[{v}]")
        else:  # bubble
            bg = frame(g, media_v[i], W, H, "fitblur", zoom, fps)
            face = talk_frame(g, tv, D, D, talk, p, W, "fill")
            mask_png = cards.circle_mask(D, cards_dir / f"mask_{D}.png")
            ring_png = cards.ring(D, max(3, D // 60), cards_dir / f"ring_{D}.png")
            mi = g.inp("-loop", "1", "-framerate", str(fps), "-t", f"{p.duration + 0.1:.3f}", "-i",
                       mask_png.relative_to(job.dir).as_posix())
            ri = g.inp("-loop", "1", "-framerate", str(fps), "-t", f"{p.duration + 0.1:.3f}", "-i",
                       ring_png.relative_to(job.dir).as_posix())
            fa, fr, v = g.label("fa"), g.label("fr"), g.label("bu")
            x, y = W - D - _even(W * 0.05), H - D - _even(H * BUBBLE_BOTTOM)
            g.add(f"[{face}]format=yuva420p[{fa}x];[{mi}:v]format=gray,scale={D}:{D}[{fa}m];"
                  f"[{fa}x][{fa}m]alphamerge[{fa}]")
            g.add(f"[{bg}][{fa}]overlay={x}:{y}:shortest=1[{fr}]")
            g.add(f"[{fr}][{ri}:v]overlay={x}:{y}:shortest=1[{v}]")
        pv = g.label("pv")
        g.add(f"[{v}]setsar=1,fps={fps},format=yuv420p,trim=duration={p.duration:.4f}[{pv}]")

        d = p.duration
        f = min(fade, d / 4)
        pa = g.label("pa")
        g.add(f"[{talk_a[i]}]atrim=start={p.src_start:.4f}:duration={d:.4f},asetpts=PTS-STARTPTS,"
              f"afade=t=in:st=0:d={f:.3f},afade=t=out:st={d - f:.4f}:d={f:.3f}[{pa}]")
        concat_in.append(f"[{pv}][{pa}]")
    g.add(f"{''.join(concat_in)}concat=n={len(ps)}:v=1:a=1[vj][ac]")
    # Without this copy, one card is enough for FFmpeg to keep the frames of all pieces in memory
    # until the end (measured: 1.8 GB instead of 0.8 GB after 45 s of a preview).
    g.add("[vj]copy[vc]")

    # ---- image cards -----------------------------------------------------------------
    cur = "vc"
    for c in shown_cards(job, by_id, plan, assets, placed, ps, length, W, H):
        # Only the frames in which the card fades: between them the overlay keeps showing the last one.
        # A looping input as long as the video, for every card, took gigabytes.
        ci = g.inp("-framerate", str(fps), "-threads", "1", "-i", c.card.relative_to(job.dir).as_posix())
        first = int(c.start * fps)
        count = int(c.end * fps) + 2 - first
        edge = math.ceil(FADE_IN * fps) + 3
        skip = max(0, count - 2 * edge)
        lab, nxt = g.label("ov"), g.label("vo")
        out_fade = max(c.start, c.end - FADE_IN)
        g.add(f"[{ci}:v]format=rgba,scale=iw*{c.scale:.4f}:-1,"
              f"loop=loop={count - skip - 1}:size=1:start=0,settb=1/{fps},"
              f"setpts='N+{first}+if(gte(N,{edge}),{skip},0)',"
              f"fade=t=in:st={c.start:.3f}:d={FADE_IN}:alpha=1,"
              f"fade=t=out:st={out_fade:.3f}:d={FADE_IN}:alpha=1[{lab}]")
        g.add(f"[{cur}][{lab}]overlay=x=(main_w-overlay_w)/2:y={c.y}:"
              f"enable='between(t,{c.start:.3f},{c.end:.3f})':eof_action=pass[{nxt}]")
        cur = nxt

    if captions:
        g.add(f"[{cur}]ass={captions}:fontsdir=fonts,format=yuv420p[vout]")
    else:
        g.add(f"[{cur}]format=yuv420p[vout]")

    # ---- audio: voice + ducked music + sound effects ---------------------------------------------------
    lufs = settings().video.target_lufs
    voice, effects = "ac", sfx.placed(plan)
    # Real levels, not assumed ones: the voice as recorded, and the part of the song in use.
    spoken = loudness.voice_level(job, clips, plan.ranges) if effects or (music and plan.music and plan.music.enabled) else None
    if music and plan.music and plan.music.enabled:
        path, track_lufs = music
        mi = g.inp("-stream_loop", "-1", "-ss", f"{max(0.0, plan.music.offset):.3f}",
                   "-t", f"{length:.3f}", "-i", path.as_posix())
        voice_gain = max(-12.0, min(18.0, lufs - spoken)) if spoken is not None else 0.0
        try:
            track_lufs = music_mod.section_lufs(path, max(0.0, plan.music.offset), length)
        except OSError:
            pass
        gain = max(-50.0, min(24.0, (lufs - track_lufs) + plan.music.volume_db + DUCK_DB))
        fade_out = max(0.0, length - 1.5)
        g.add(f"[{mi}:a]aformat=sample_rates=48000:channel_layouts=stereo,volume={gain:.2f}dB,"
              f"afade=t=in:st=0:d=0.6,afade=t=out:st={fade_out:.3f}:d=1.5[mus]")
        g.add(f"[ac]volume={voice_gain:.2f}dB,asplit=2[vo1][vo2]")
        g.add("[mus][vo1]sidechaincompress=threshold=0.06:ratio=1.6:attack=20:release=400[duck]")
        g.add("[vo2][duck]amix=inputs=2:duration=first:normalize=0[mix]")
        voice = "mix"
    if effects:
        loud = spoken + (voice_gain if voice == "mix" else 0.0) if spoken is not None else lufs
        labels = []
        for p in effects:
            si, lab = g.inp("-i", p.path.as_posix()), g.label("fx")
            g.add(f"[{si}:a]aformat=sample_rates=48000:channel_layouts=stereo,atrim=start={p.skip:.4f}:duration={p.length:.4f},"
                  f"asetpts=PTS-STARTPTS,volume={sfx.gain(p, loud):.2f}dB,adelay={round(p.start * 48000)}S:all=1[{lab}]")
            labels.append(lab)
        g.add(f"[{voice}]{''.join(f'[{x}]' for x in labels)}amix=inputs={len(labels) + 1}:duration=first:normalize=0[sfx]")
        voice = "sfx"
    g.add(f"[{voice}]atrim=duration={length:.4f},loudnorm=I={lufs}:TP=-1.5:LRA=11,"
          f"aresample=48000,atrim=duration={length:.4f}[aout]")
    return g


def _fonts(job: Job, font_file: str) -> None:
    fonts = job.dir / "fonts"
    fonts.mkdir(exist_ok=True)
    src = Path(font_file)
    if src.exists() and not (fonts / src.name).exists():
        shutil.copy2(src, fonts / src.name)


def burn(job: Job, clip: Clip, quality: str, out_name: str, font_file: str) -> Path:
    """Captions-only mode: the finished video with captions.ass burned in. Nothing else changes:
    same size, frame rate and length, and the sound is copied as it is."""
    _fonts(job, font_file)
    info = ff.probe(job.file(clip.media))
    video = next(s for s in info["streams"] if s.get("codec_type") == "video")
    audio = next(s for s in info["streams"] if s.get("codec_type") == "audio")
    if quality == "preview":
        short = min(settings().video.preview_width, clip.width, clip.height)
        w, h = ((-2, short) if clip.landscape else (short, -2))
        size = f"scale={w}:{h}"
    else:
        size = "scale=trunc(iw/2)*2:trunc(ih/2)*2"      # H.264 needs even sizes; a no-op for nearly all videos
    encode = ff.video_encoder_args(quality)
    rate = int(video.get("bit_rate") or info["format"].get("bit_rate") or 0)
    if quality == "final" and rate:   # don't blow the file up: captions add little to what's there
        cap = int(max(rate * (1.5 if video.get("codec_name") == "h264" else 2.5), 4_000_000))
        encode += ["-maxrate", str(cap), "-bufsize", str(cap * 2)]
    sound = ["-c:a", "copy"] if audio.get("codec_name") in ("aac", "mp3") else ["-c:a", "aac", "-b:a", "256k"]
    out_dir = job.dir / "out"
    out_dir.mkdir(exist_ok=True)
    out, tmp = out_dir / out_name, out_dir / f".tmp_{out_name}"
    try:
        ff.run(["-i", clip.media, "-map", "0:v:0", "-map", "0:a:0", "-vf", f"{size},ass=captions.ass:fontsdir=fonts,format=yuv420p",
                *encode, *sound, "-movflags", "+faststart", tmp.relative_to(job.dir).as_posix()], cwd=job.dir)
        os.replace(tmp, out)
    finally:
        tmp.unlink(missing_ok=True)
    return out


def render(job: Job, clips: list[Clip], plan: EditPlan, words: list[Word], quality: str = "preview",
           captions_file: str | None = "captions.ass", out_name: str | None = None,
           assets: dict[str, Asset] | None = None, music: tuple[Path, float] | None = None,
           font_file: str | None = None) -> Path:
    v = settings().video
    W, H = (v.preview_width, v.preview_height) if quality == "preview" else (v.width, v.height)

    _fonts(job, font_file or settings().captions.font_file)

    g = build_graph(job, clips, plan, words, W, H, v.fps, captions_file, assets, music)
    graph_file = job.file(f"graph_{quality}.txt")
    graph_file.write_text(";\n".join(g.parts), encoding="utf-8")

    out_dir = job.dir / "out"
    out_dir.mkdir(exist_ok=True)
    out = out_dir / (out_name or f"{quality}.mp4")
    # Write under a hidden temp name and rename when complete, so nothing (the web UI,
    # a download) can ever pick up a half-written file.
    tmp = out_dir / f".tmp_{out.name}"
    # Every filter gets this many threads of its own; one per core costs memory and is slower.
    args = [*g.inputs, "-filter_complex_threads", "4", "-/filter_complex", graph_file.name, "-map", "[vout]", "-map", "[aout]",
            *ff.video_encoder_args(quality), "-r", str(v.fps),
            "-c:a", "aac", "-b:a", v.audio_bitrate, "-movflags", "+faststart",
            tmp.relative_to(job.dir).as_posix()]
    # Run inside the job folder so filters can use plain relative paths
    # (Windows drive letters need painful escaping inside filter graphs).
    try:
        ff.run(args, cwd=job.dir)
        os.replace(tmp, out)
    finally:
        tmp.unlink(missing_ok=True)
    return out
