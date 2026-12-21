"""Build one FFmpeg filter graph from the edit plan and render preview or final MP4."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from editor import ff
from editor.config import settings
from editor.job import Job
from editor.models import Clip, Range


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


def frame_filter(clip: Clip, W: int, H: int) -> str:
    """Filter chain (no labels) that turns a clip into a W x H vertical frame."""
    if clip.frame == "fitblur":
        bw, bh = _even(W / 4), _even(H / 4)
        return (
            f"split=2[bg][fg];"
            f"[bg]scale={bw}:{bh}:force_original_aspect_ratio=increase,crop={bw}:{bh},"
            f"gblur=sigma=10,scale={W}:{H},eq=brightness=-0.06[bgb];"
            f"[fg]scale={W}:{H}:force_original_aspect_ratio=decrease[fgs];"
            f"[bgb][fgs]overlay=(W-w)/2:(H-h)/2"
        )
    return f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H}"


def build_graph(clips: list[Clip], ranges: list[Range], W: int, H: int, fps: int,
                captions: str | None) -> tuple[list[str], str]:
    by_id = {c.id: c for c in clips}
    used: list[str] = []
    for r in ranges:
        if r.clip not in used:
            used.append(r.clip)
    counts = {cid: sum(1 for r in ranges if r.clip == cid) for cid in used}
    fade = settings().clean.cut_fade

    inputs, parts = [], []
    for k, cid in enumerate(used):
        clip = by_id[cid]
        inputs += ["-i", clip.media]
        n = counts[cid]
        vouts = "".join(f"[s{k}v{j}]" for j in range(n))
        aouts = "".join(f"[s{k}a{j}]" for j in range(n))
        chain = frame_filter(clip, W, H)
        # Prefix each internal label with the clip index so graphs for several clips don't collide.
        chain = (chain.replace("[bg]", f"[bg{k}]").replace("[fg]", f"[fg{k}]")
                 .replace("[bgb]", f"[bgb{k}]").replace("[fgs]", f"[fgs{k}]"))
        parts.append(f"[{k}:v]{chain},setsar=1,fps={fps},format=yuv420p,split={n}{vouts}")
        parts.append(f"[{k}:a]aformat=sample_rates=48000:channel_layouts=stereo,asplit={n}{aouts}")

    seen = {cid: 0 for cid in used}
    concat_in = []
    for i, r in enumerate(ranges):
        k = used.index(r.clip)
        j = seen[r.clip]
        seen[r.clip] += 1
        d = r.duration
        f = min(fade, d / 4)
        parts.append(f"[s{k}v{j}]trim=start={r.start:.4f}:end={r.end:.4f},setpts=PTS-STARTPTS[v{i}]")
        parts.append(
            f"[s{k}a{j}]atrim=start={r.start:.4f}:end={r.end:.4f},asetpts=PTS-STARTPTS,"
            f"afade=t=in:st=0:d={f:.3f},afade=t=out:st={d - f:.4f}:d={f:.3f}[a{i}]"
        )
        concat_in.append(f"[v{i}][a{i}]")
    parts.append(f"{''.join(concat_in)}concat=n={len(ranges)}:v=1:a=1[vc][ac]")

    lufs = settings().video.target_lufs
    if captions:
        parts.append(f"[vc]ass={captions}:fontsdir=fonts[vout]")
    else:
        parts.append("[vc]null[vout]")
    parts.append(f"[ac]loudnorm=I={lufs}:TP=-1.5:LRA=11,aresample=48000[aout]")
    return inputs, ";\n".join(parts)


def render(job: Job, clips: list[Clip], ranges: list[Range], quality: str = "preview",
           captions_file: str | None = "captions.ass", out_name: str | None = None) -> Path:
    v = settings().video
    W, H = (v.preview_width, v.preview_height) if quality == "preview" else (v.width, v.height)

    fonts = job.dir / "fonts"
    fonts.mkdir(exist_ok=True)
    font_src = Path(settings().captions.font_file)
    if font_src.exists() and not (fonts / font_src.name).exists():
        shutil.copy2(font_src, fonts / font_src.name)

    inputs, graph = build_graph(clips, ranges, W, H, v.fps, captions_file)
    graph_file = job.file(f"graph_{quality}.txt")
    graph_file.write_text(graph, encoding="utf-8")

    out_dir = job.dir / "out"
    out_dir.mkdir(exist_ok=True)
    out = out_dir / (out_name or f"{quality}.mp4")
    # Write under a hidden temp name and rename when complete, so nothing (the web UI,
    # a download) can ever pick up a half-written file.
    tmp = out_dir / f".tmp_{out.name}"
    args = [*inputs, "-/filter_complex", graph_file.name, "-map", "[vout]", "-map", "[aout]",
            *ff.video_encoder_args(quality), "-r", str(v.fps),
            "-c:a", "aac", "-b:a", v.audio_bitrate, "-movflags", "+faststart",
            tmp.relative_to(job.dir).as_posix()]
    # Run inside the job folder so the ass= filter can use a plain relative path
    # (Windows drive letters need painful escaping inside filter graphs).
    try:
        ff.run(args, cwd=job.dir)
        os.replace(tmp, out)
    finally:
        tmp.unlink(missing_ok=True)
    return out
