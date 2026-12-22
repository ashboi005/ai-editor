"""Caption grouping plus ASS (burned-in, active-word highlight) and SRT writers."""

from __future__ import annotations

import re
from pathlib import Path

from editor.config import settings
from editor.roman import romanize
from editor.timeline import Placed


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


def write_ass(placed: list[Placed], groups: list[list[int]], out: Path, total: float,
              hook: str | None = None) -> Path:
    c = settings().captions
    v = settings().video
    W, H = v.width, v.height
    # A caption set to "" is hidden (audio stays, e.g. stray letters of a misheard word).
    by_id = {p.word.id: p for p in placed if p.word.display != ""}
    x, y = W // 2, int(H * c.position_y)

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
        f"Style: Cap,{c.font_name},{c.font_size},{c.primary_colour},{c.highlight_colour},"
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

    gps = [[by_id[i] for i in g if i in by_id] for g in groups]
    gps = [g for g in gps if g]
    for gi, g in enumerate(gps):
        # A group stays up until the next one starts (if the gap is short), so captions don't flicker.
        next_start = gps[gi + 1][0].start if gi + 1 < len(gps) else total
        g_end = next_start if next_start - g[-1].end < 0.4 else g[-1].end + 0.15
        g_end = min(g_end, total)
        for wi, p in enumerate(g):
            start = g[0].start if wi == 0 else p.start
            end = g[wi + 1].start if wi + 1 < len(g) else g_end
            if end <= start:
                continue
            parts = []
            for wj, q in enumerate(g):
                text = _caption_text(q, c.uppercase)
                if wj == wi:
                    parts.append(f"{{\\c{_bgr(c.highlight_colour)}\\fscx{c.highlight_scale}"
                                 f"\\fscy{c.highlight_scale}}}{text}{{\\r}}")
                else:
                    parts.append(text)
            body = f"{{\\an5\\pos({x},{y})}}" + " ".join(parts)
            lines.append(f"Dialogue: 0,{_ts(start)},{_ts(end)},Cap,,0,0,0,,{body}")

    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out


def _bgr(ass_colour: str) -> str:
    """'&H00BBGGRR' style -> '&HBBGGRR&' for inline \\c overrides."""
    hexpart = ass_colour.replace("&H", "").replace("&", "")
    return f"&H{hexpart[-6:]}&"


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
