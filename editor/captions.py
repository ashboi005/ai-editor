"""Caption grouping plus ASS (burned-in, active-word highlight) and SRT writers."""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from editor import fonts
from editor.config import settings
from editor.models import CAPTION_OUTLINES, CAPTION_PLACES, CAPTION_SIZES, Clip, Look
from editor.roman import romanize
from editor.timeline import Placed


SINGLE_SCALE = 1.6   # one word at a time leaves room for bigger letters


@dataclass(frozen=True)
class Canvas:
    """What captions are drawn on: the 9:16 frame of an edit, or the shape of a finished video."""
    w: int
    h: int
    font_name: str
    font_file: str
    font_index: int = 0      # which font of a .ttc collection
    bold: bool = False
    font_scale: float = 1.0
    max_words: int = 3
    max_chars: int = 16
    wide: bool = False

    def y(self, look: Look) -> int:
        if look.place == "" and self.wide:
            return int(self.h * CAPTION_PLACES["bottom"])
        return int(self.h * (settings().captions.position_y if look.place == "" else CAPTION_PLACES[look.place]))


def canvas(clip: Clip | None = None, language: str | None = None, look: Look | None = None) -> Canvas:
    """Without a clip: the normal vertical edit. With one: that video's own shape, scaled so its
    short side is 1080 and letters are as big as in a normal edit."""
    c, v = settings().captions, settings().video
    f = fonts.face(look or Look(), language == "hindi")
    font = {"font_name": f.name, "font_file": f.file, "font_index": f.index, "bold": f.bold,
            "font_scale": fonts.scale(f, language == "hindi")}
    if clip is None or not clip.width or not clip.height:
        return Canvas(v.width, v.height, **font, max_words=c.max_words, max_chars=c.max_chars)
    k = 1080 / min(clip.width, clip.height)
    wide = clip.width > clip.height * 1.2
    return Canvas(round(clip.width * k), round(clip.height * k), **font, wide=wide,
                  max_words=c.wide_max_words if wide else c.max_words, max_chars=c.wide_max_chars if wide else c.max_chars)


def group(placed: list[Placed], keep_together: list[list[int]], on: Canvas | None = None) -> list[list[int]]:
    """Split placed words into caption groups of word ids."""
    c = settings().captions
    max_words, max_chars = (on.max_words, on.max_chars) if on else (c.max_words, c.max_chars)
    term_of = {}
    for g in keep_together:
        for wid in g:
            term_of[wid] = tuple(g)

    groups: list[list[int]] = []
    cur: list[Placed] = []

    def chars(ps: list[Placed]) -> int:
        return len(" ".join(p.word.shown for p in ps))

    i = 0
    while i < len(placed):
        # Treat a keep_together term as one unit.
        unit = [placed[i]]
        term = term_of.get(placed[i].word.id)
        if term:
            while i + len(unit) < len(placed) and placed[i + len(unit)].word.id in term:
                unit.append(placed[i + len(unit)])
        if cur:
            prev = cur[-1]
            gap = unit[0].start - prev.end
            ends_sentence = bool(re.search(r"[.?!।,]$", prev.word.shown))
            too_long = (len(cur) + len(unit) > max_words) or (chars(cur + unit) > max_chars)
            if gap > c.group_pause or ends_sentence or too_long:
                groups.append([p.word.id for p in cur])
                cur = []
        cur.extend(unit)
        i += len(unit)
    if cur:
        groups.append([p.word.id for p in cur])
    return groups


def _ts(t: float) -> str:
    cs = max(0, int(round(t * 100)))
    h, cs = divmod(cs, 360000)
    m, cs = divmod(cs, 6000)
    s, cs = divmod(cs, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("{", "(").replace("}", ")").replace("\n", " ")


def _caption_text(p: Placed, upper: bool) -> str:
    t = p.word.shown.strip()
    t = re.sub(r"[,.।]$", "", t)  # trailing commas/periods look noisy on screen
    return _escape(t.upper() if upper else t)


def _units(g: list[Placed], keep: list[list[int]]) -> list[list[Placed]]:
    """One word at a time, except terms that belong together ("GTA 6")."""
    term = {i: n for n, ids in enumerate(keep) for i in ids}
    out: list[list[Placed]] = []
    for p in g:
        t = term.get(p.word.id)
        if out and t is not None and term.get(out[-1][-1].word.id) == t:
            out[-1].append(p)
        else:
            out.append([p])
    return out


@lru_cache(maxsize=4096)
def _text_width(text: str, font_file: str, index: int = 0) -> float:
    """Width of the text at ASS font size 1 (libass sizes fonts by line height, not em)."""
    from PIL import ImageFont
    try:
        f = ImageFont.truetype(font_file, 100, index=index)
    except OSError:
        return 0.55 * len(text)
    return f.getlength(text) / 100 / fonts.height(font_file, index)


def schedule(placed: list[Placed], groups: list[list[int]], total: float) -> list[tuple[list[Placed], float]]:
    """Caption lines that are shown, each with the time it disappears."""
    # A caption set to "" is hidden (audio stays, e.g. stray letters of a misheard word).
    by_id = {p.word.id: p for p in placed if p.word.display != ""}
    gps = [g for g in ([by_id[i] for i in g if i in by_id] for g in groups) if g]
    out = []
    for gi, g in enumerate(gps):
        # A group stays up until the next one starts (if the gap is short), so captions don't flicker.
        next_start = gps[gi + 1][0].start if gi + 1 < len(gps) else total
        g_end = next_start if next_start - g[-1].end < 0.4 else g[-1].end + 0.15
        out.append((g, min(g_end, total)))
    return out


def text_size(look: Look, on: Canvas) -> float:
    return CAPTION_SIZES.get(look.size, 1.0) * (SINGLE_SCALE if look.style == "single" else 1.0) * on.font_scale


def fit(ps: list[Placed], look: Look, on: Canvas) -> int:
    """Scale in % that keeps the line inside the frame."""
    c = settings().captions
    w = _text_width(" ".join(_caption_text(p, look.caps) for p in ps), on.font_file, on.font_index) * c.font_size * text_size(look, on)
    return min(100, int(100 * (on.w - 120) / w)) if w else 100


def write_ass(placed: list[Placed], groups: list[list[int]], out: Path, total: float,
              hook: str | None = None, look: Look | None = None, keep: list[list[int]] = (),
              on: Canvas | None = None) -> Path:
    c = settings().captions
    look = look or Look()
    on = on or canvas(look=look)
    W, H = on.w, on.h
    x, y = W // 2, on.y(look)
    size = text_size(look, on)
    colour = _hex_bgr(look.color)

    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {W}",
        f"PlayResY: {H}",
        "WrapStyle: 0",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
        "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: Cap,{on.font_name},{round(c.font_size * size)},{c.primary_colour},{c.highlight_colour},"
        f"{c.outline_colour},&H80000000,{-1 if on.bold else 0},0,0,0,100,100,0,0,1,{c.outline * CAPTION_OUTLINES.get(look.outline, 1.0):g},{c.shadow},5,60,60,0,1",
        # Hook: white text on a solid box near the top, shown at the start.
        f"Style: Hook,{on.font_name},{int(c.font_size * 0.8 * on.font_scale)},&H00FFFFFF,&H00FFFFFF,&H00141414,"
        f"&H00141414,{-1 if on.bold else 0},0,0,0,100,100,0,0,3,18,0,8,80,80,{int(H * 0.12)},1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    if hook and hook.strip():
        hook_text = _escape(romanize(hook.strip()).upper() if look.caps else romanize(hook.strip()))
        lines.append(f"Dialogue: 1,{_ts(0)},{_ts(min(c.hook_seconds, total))},Hook,,0,0,0,,"
                     f"{{\\fad(150,250)}}{hook_text}")

    def say(start: float, end: float, body: str) -> None:
        if end > start:
            lines.append(f"Dialogue: 0,{_ts(start)},{_ts(end)},Cap,,0,0,0,,{{\\an5\\pos({x},{y})}}{body}")

    for g, g_end in schedule(placed, groups, total):
        if look.style == "single":
            units = _units(g, keep)
            for ui, u in enumerate(units):
                k = fit(u, look, on)
                say(u[0].start, units[ui + 1][0].start if ui + 1 < len(units) else g_end,
                    f"{{\\c{colour}\\fscx{k * 0.8:.0f}\\fscy{k * 0.8:.0f}\\t(0,90,\\fscx{k}\\fscy{k})}}"
                    + " ".join(_caption_text(p, look.caps) for p in u))
            continue
        k = fit(g, look, on)
        if look.style == "plain":
            say(g[0].start, g_end, f"{{\\c{colour}\\fscx{k}\\fscy{k}}}"
                + " ".join(_caption_text(p, look.caps) for p in g))
            continue
        big = round(k * c.highlight_scale / 100)
        for wi, p in enumerate(g):
            parts = []
            for wj, q in enumerate(g):
                text = _caption_text(q, look.caps)
                if wj == wi and look.style == "pop":
                    parts.append(f"{{\\r\\c{colour}\\fscx{k * 0.6:.0f}\\fscy{k * 0.6:.0f}"
                                 f"\\t(0,110,\\fscx{big}\\fscy{big})}}{text}")
                elif wj == wi:
                    parts.append(f"{{\\r\\c{colour}\\fscx{big}\\fscy{big}}}{text}")
                elif wj > wi and look.style == "pop":   # not said yet: keeps its place, unseen
                    parts.append(f"{{\\r\\fscx{k}\\fscy{k}\\alpha&HFF&}}{text}")
                else:
                    parts.append(f"{{\\r\\fscx{k}\\fscy{k}}}{text}")
            say(g[0].start if wi == 0 else p.start, g[wi + 1].start if wi + 1 < len(g) else g_end, " ".join(parts))

    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out


def _hex_bgr(colour: str) -> str:
    """"#RRGGBB" -> "&HBBGGRR&" for inline \\c overrides (yellow if it isn't a colour)."""
    h = colour.lstrip("#") if re.fullmatch(r"#?[0-9A-Fa-f]{6}", colour or "") else "FFE100"
    return f"&H{h[4:6]}{h[2:4]}{h[0:2]}&".upper()


def write_srt(placed: list[Placed], groups: list[list[int]], out: Path) -> Path:
    # A caption set to "" is hidden (audio stays, e.g. stray letters of a misheard word).
    by_id = {p.word.id: p for p in placed if p.word.display != ""}

    def ts(t: float) -> str:
        ms = max(0, int(round(t * 1000)))
        h, ms = divmod(ms, 3600000)
        m, ms = divmod(ms, 60000)
        s, ms = divmod(ms, 1000)
        return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

    blocks = []
    for g in groups:
        ps = [by_id[i] for i in g if i in by_id]
        if not ps:
            continue
        text = " ".join(p.word.shown for p in ps)
        blocks.append(f"{len(blocks) + 1}\n{ts(ps[0].start)} --> {ts(ps[-1].end)}\n{text}\n")
    out.write_text("\n".join(blocks), encoding="utf-8")
    return out
