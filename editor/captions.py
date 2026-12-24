"""Caption grouping plus ASS (burned-in, active-word highlight) and SRT writers."""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

from editor.config import settings
from editor.models import CAPTION_SIZES, Look
from editor.roman import romanize
from editor.timeline import Placed


SINGLE_SCALE = 1.6   # one word at a time leaves room for bigger letters


def group(placed: list[Placed], keep_together: list[list[int]]) -> list[list[int]]:
    """Split placed words into caption groups of word ids."""
    c = settings().captions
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
            too_long = (len(cur) + len(unit) > c.max_words) or (chars(cur + unit) > c.max_chars)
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
    t = re.sub(r"[,.]$", "", t)  # trailing commas/periods look noisy on screen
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
def _text_width(text: str, font_file: str) -> float:
    """Width of the text at ASS font size 1 (libass sizes fonts by line height, not em)."""
    from PIL import ImageFont
    try:
        f = ImageFont.truetype(font_file, 100)
    except OSError:
        return 0.55 * len(text)
    return f.getlength(text) / sum(f.getmetrics())


def write_ass(placed: list[Placed], groups: list[list[int]], out: Path, total: float,
              hook: str | None = None, look: Look | None = None, keep: list[list[int]] = ()) -> Path:
    c = settings().captions
    v = settings().video
    look = look or Look()
    W, H = v.width, v.height
    # A caption set to "" is hidden (audio stays, e.g. stray letters of a misheard word).
    by_id = {p.word.id: p for p in placed if p.word.display != ""}
    x, y = W // 2, int(H * c.position_y)
    size = CAPTION_SIZES.get(look.size, 1.0) * (SINGLE_SCALE if look.style == "single" else 1.0)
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
        f"Style: Cap,{c.font_name},{round(c.font_size * size)},{c.primary_colour},{c.highlight_colour},"
        f"{c.outline_colour},&H80000000,0,0,0,0,100,100,0,0,1,{c.outline},{c.shadow},5,60,60,0,1",
        # Hook: white text on a solid box near the top, shown at the start.
        f"Style: Hook,{c.font_name},{int(c.font_size * 0.8)},&H00FFFFFF,&H00FFFFFF,&H00141414,"
        f"&H00141414,0,0,0,0,100,100,0,0,3,18,0,8,80,80,{int(H * 0.12)},1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    if hook and hook.strip():
        hook_text = _escape(romanize(hook.strip()).upper() if c.uppercase else romanize(hook.strip()))
        lines.append(f"Dialogue: 1,{_ts(0)},{_ts(min(c.hook_seconds, total))},Hook,,0,0,0,,"
                     f"{{\\fad(150,250)}}{hook_text}")

    def fit(ps: list[Placed]) -> int:
        """Scale in % that keeps the line inside the frame."""
        w = _text_width(" ".join(_caption_text(p, c.uppercase) for p in ps), c.font_file) * c.font_size * size
        return min(100, int(100 * (W - 120) / w)) if w else 100

    def say(start: float, end: float, body: str) -> None:
        if end > start:
            lines.append(f"Dialogue: 0,{_ts(start)},{_ts(end)},Cap,,0,0,0,,{{\\an5\\pos({x},{y})}}{body}")

    gps = [[by_id[i] for i in g if i in by_id] for g in groups]
    gps = [g for g in gps if g]
    for gi, g in enumerate(gps):
        # A group stays up until the next one starts (if the gap is short), so captions don't flicker.
        next_start = gps[gi + 1][0].start if gi + 1 < len(gps) else total
        g_end = next_start if next_start - g[-1].end < 0.4 else g[-1].end + 0.15
        g_end = min(g_end, total)
        if look.style == "single":
            units = _units(g, keep)
            for ui, u in enumerate(units):
                k = fit(u)
                say(u[0].start, units[ui + 1][0].start if ui + 1 < len(units) else g_end,
                    f"{{\\c{colour}\\fscx{k * 0.8:.0f}\\fscy{k * 0.8:.0f}\\t(0,90,\\fscx{k}\\fscy{k})}}"
                    + " ".join(_caption_text(p, c.uppercase) for p in u))
            continue
        k = fit(g)
        if look.style == "plain":
            say(g[0].start, g_end, f"{{\\c{colour}\\fscx{k}\\fscy{k}}}"
                + " ".join(_caption_text(p, c.uppercase) for p in g))
            continue
        big = round(k * c.highlight_scale / 100)
        for wi, p in enumerate(g):
            parts = []
            for wj, q in enumerate(g):
                text = _caption_text(q, c.uppercase)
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
