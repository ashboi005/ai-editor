"""Who is talking, and where in the picture they are.

Discord draws a green border around whoever speaks. Reading it gives both answers at once, also for
people without a camera. Recordings without that border go by their voices instead (speaker labels
of the transcriber); where each voice sits in the picture is then set once by hand.

people.json holds what was found; words.json says for every word who says it (Word.who). With a
clip's frame set to "speaker" the picture is cropped to whoever is talking (views()).
"""

from __future__ import annotations

import logging
import subprocess
import tempfile
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from statistics import median

from pydantic import BaseModel, Field

from editor import faces, ff, llm, timeline
from editor.config import settings
from editor.job import Job
from editor.models import Clip, EditPlan, Role, Segment, Word
from editor.timeline import Piece, total
from editor.zoom import SPLIT_TOP

log = logging.getLogger(__name__)

FPS = 5
HOLD_S = 1.2           # a shorter turn ("haan", "right") doesn't move the picture
SAME = 26.0            # tiles whose small pictures differ by less show the same person
SAME_PLACE = 60.0      # ... and this much is fine when the tile went on without a break
MAX_BLOWUP = 2.4       # a tile that would have to grow more than this doesn't fill the whole frame
SMALL_CROP = 1.2       # a tiny tile still loses this much of its sides, so the person in it is bigger
MAX_PEOPLE = 12
JUMP_S = 0.7           # an even framing (reframe.py) doesn't change for less than this next to a cut
THUMB = (24, 12)

Box = tuple[float, float, float, float]      # x, y, width, height as fractions of the clip's picture


class Person(BaseModel):
    id: str
    name: str = ""
    look: list[int] = Field(default_factory=list)    # tiny picture of their tile, to know them again


class Spot(BaseModel):
    """Someone's tile while they talk."""
    who: str
    start: float
    end: float
    box: Box
    face: Box | None = None                          # the face: middle x, middle y, width, height


class People(BaseModel):
    how: str = ""                                    # border | voices
    people: list[Person] = Field(default_factory=list)
    spots: dict[str, list[Spot]] = Field(default_factory=dict)          # by clip, in time order
    places: dict[str, dict[str, Box]] = Field(default_factory=dict)     # set by hand: person -> clip -> box
    heads: dict[str, dict[str, list[list[float]]]] = Field(default_factory=dict)   # clip -> person -> [time, x, y, w, h] (camera.py)

    def person(self, pid: str) -> Person | None:
        return next((p for p in self.people if p.id == pid), None)


def load(job: Job) -> People | None:
    return job.load("people.json", People) if job.has("people.json") else None


# ---- the green border ----------------------------------------------------------------------
def borders(frame) -> list[tuple[int, int, int, int]]:
    """Tiles with Discord's green speaking border in one picture (BGR), as pixel boxes."""
    import cv2
    import numpy as np
    H, W = frame.shape[:2]
    m = cv2.inRange(cv2.cvtColor(frame, cv2.COLOR_BGR2HSV), (55, 70, 55), (85, 255, 255))
    if not m.any():
        return []
    # The line is two pixels thin, and compression leaves holes in it.
    m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, np.ones((7, 7), np.uint8))
    out = []
    for c in cv2.findContours(m, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)[0]:
        x, y, w, h = cv2.boundingRect(c)
        if w < W * 0.07 or h < H * 0.07 or not 0.5 < w / h < 2.4:
            continue
        e = max(5, round(min(w, h) * 0.02))
        edge = np.concatenate([m[y:y + e, x:x + w].max(0), m[y + h - e:y + h, x:x + w].max(0),
                               m[y:y + h, x:x + e].max(1), m[y:y + h, x + w - e:x + w].max(1)])
        inside = m[y + 2 * e:y + h - 2 * e, x + 2 * e:x + w - 2 * e]
        if (edge > 0).mean() > 0.8 and inside.size and inside.mean() / 255 < 0.3:
            out.append((x, y, w, h))
    return out


def _placeholder(pic) -> bool:
    """The small tile of whoever is in the big one: darkened, with a white camera in the middle."""
    import cv2
    import numpy as np
    h, w = pic.shape[:2]
    if float(pic[:, :round(w * 0.2)].mean()) > 110:
        return False
    m = (pic.min(axis=2) > 225).astype(np.uint8)
    for x, y, bw, bh, area in cv2.connectedComponentsWithStats(m)[2][1:]:
        if (0.1 < bw / w < 0.22 and 0.13 < bh / h < 0.3 and 0.6 < area / (bw * bh) < 0.97
                and abs(x + bw / 2 - w / 2) < w * 0.04 and abs(y + bh / 2 - h / 2) < h * 0.06):
            return True
    return False


def _big_tile(frame) -> tuple[int, int, int, int] | None:
    """The tile in focus: the largest lit-up rectangle on Discord's black background."""
    import cv2
    import numpy as np
    H, W = frame.shape[:2]
    small = cv2.resize(frame, (W // 4, H // 4), interpolation=cv2.INTER_AREA).max(axis=2)
    m = cv2.morphologyEx((small > 14).astype(np.uint8), cv2.MORPH_OPEN, np.ones((9, 9), np.uint8))
    found = [cv2.boundingRect(c) for c in cv2.findContours(m, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)[0]]
    x, y, w, h = max(found, key=lambda b: b[2] * b[3], default=(0, 0, 0, 0))
    return (x * 4, y * 4, w * 4, h * 4) if w * 4 > W * 0.35 and h and 1.5 < w / h < 1.95 else None


def _plain(small):
    """The background colour of an avatar's tile; None for a camera."""
    import numpy as np
    edge = np.concatenate([small[0], small[:, 0], small[:, 1], small[:, -1], small[:, -2]])
    return np.median(edge, axis=0) if float(edge.std(axis=0).max()) < 7 else None


def _differ(a, b) -> float:
    """How different two tiles look; people with the same plain background differ in the middle."""
    import numpy as np
    d, p, q = np.abs(a - b), _plain(a), _plain(b)
    if (p is None) != (q is None) or (p is not None and float(np.abs(p - q).max()) > 8):
        return 999.0
    return float(d.mean()) if p is None else max(float(d.mean()), float(d[2:-2, 9:-9].mean()))


@dataclass
class _Tile:
    clip: str
    t: float
    box: tuple[int, int, int, int]
    size: tuple[int, int]
    small: object            # tiny picture
    group: int = -1
    face: Box | None = None


@dataclass
class _Group:
    looks: list
    picture: object = None
    area: int = 0
    labels: list = field(default_factory=list)       # (score, time, strip) that most likely show the name


def _tiles(job: Job, clips: list[Clip]) -> tuple[list[_Tile], list[_Group]]:
    import cv2
    import numpy as np
    cascade = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
    tiles: list[_Tile] = []
    groups: list[_Group] = []
    for clip in clips:
        W, H = clip.width, clip.height
        p = subprocess.Popen(["ffmpeg", "-hide_banner", "-v", "error", "-nostdin", "-i", str(job.dir / clip.media), "-map", "0:v:0",
                              "-vf", f"fps={FPS},scale={W}:{H}", "-f", "rawvideo", "-pix_fmt", "bgr24", "-"], stdout=subprocess.PIPE)
        before: list[_Tile] = []
        n = 0
        try:
            while len(raw := p.stdout.read(W * H * 3)) == W * H * 3:
                f, t = np.frombuffer(raw, np.uint8).reshape(H, W, 3), n / FPS
                n += 1
                now = []
                for x, y, w, h in borders(f):
                    if _placeholder(f[y + 4:y + h - 4, x + 4:x + w - 4]):
                        x, y, w, h = _big_tile(f) or (x, y, w, h)
                    e = max(4, round(h * 0.03))
                    pic = f[y + e:y + h - e, x + e:x + w - e]
                    # The bottom of a tile holds the name label, which comes and goes.
                    small = cv2.resize(pic[:round(pic.shape[0] * 0.8)], THUMB, interpolation=cv2.INTER_AREA).astype(np.float32)
                    tile = _Tile(clip.id, t, (x, y, w, h), (W, H), small)
                    _assign(tile, groups, before)
                    g = groups[tile.group]
                    if w * h > g.area * 1.25:
                        g.area, g.picture = w * h, pic.copy()
                    strip = _label_strip(pic)
                    if (score := _label_score(strip)) > 0 and (len(g.labels) < 3 or score > g.labels[-1][0]):
                        near = [r for r in g.labels if abs(r[1] - t) < 1]     # not three times the same moment
                        if not near or score > near[0][0]:
                            g.labels = sorted([r for r in g.labels if r not in near] + [(score, t, strip.copy())], key=lambda r: -r[0])[:3]
                    if n % FPS == 1 and (head := _head(pic, small, cascade)):
                        tile.face = ((x + e + head[0]) / W, (y + e + head[1]) / H, head[2] / W, head[3] / H)
                    now.append(tile)
                tiles += now
                before = [b for b in before if t - b.t < 1.0 and not any(_same_box(b, a) for a in now)] + now
        finally:
            p.stdout.close()
            p.kill()
            p.wait()
    return tiles, groups


def _head(pic, small, cascade) -> tuple[float, float, float, float] | None:
    """The face, or the round avatar of someone without a camera: middle x, middle y, width, height."""
    import cv2
    import numpy as np
    h, w = pic.shape[:2]
    if (plain := _plain(small)) is None:
        k = 320 / w
        found = cascade.detectMultiScale(cv2.cvtColor(cv2.resize(pic, None, fx=k, fy=k), cv2.COLOR_BGR2GRAY), 1.1, 6, minSize=(36, 36))
        if not len(found):
            return None
        x, y, bw, bh = max(found, key=lambda b: b[2] * b[3])
        return (x + bw / 2) / k, (y + bh / 2) / k, bw / k, bh / k
    off = np.abs(pic.astype(np.float32) - plain).max(axis=2) > 25
    off[round(h * 0.78):, :round(w * 0.45)] = False            # the name label
    ys, xs = np.nonzero(off)
    if len(xs) < 50:
        return None
    (x0, x1), (y0, y1) = np.percentile(xs, (1, 99)), np.percentile(ys, (1, 99))
    if abs((x0 + x1) / 2 - w / 2) > w * 0.12 or x1 - x0 > w * 0.8:
        return None
    return (x0 + x1) / 2, (y0 + y1) / 2, x1 - x0, y1 - y0


def _same_box(a: _Tile, b: _Tile) -> bool:
    return a.clip == b.clip and all(abs(i - j) <= 8 for i, j in zip(a.box, b.box))


def _label_strip(pic):
    """Where Discord prints the name: always the same size in pixels, however big the tile is."""
    h, w = pic.shape[:2]
    return pic[max(0, h - 50):h - 2, 0:min(w // 2 + 40, 300)]


def _label_score(strip) -> float:
    """How likely this strip shows a name: small bright letters with sharp edges on something dark,
    right in the corner."""
    import numpy as np
    part = strip[-38:-8, 8:80].max(axis=2).astype(np.int16)
    if part.shape[0] < 20 or part.shape[1] < 40:
        return 0.0
    bright, dark = (part > 165).mean(), (part < 105).mean()
    edges = (np.abs(np.diff(part, axis=1)) > 45).mean()
    return float(edges * dark) if 0.03 < bright < 0.4 and dark > 0.4 else 0.0


def _assign(tile: _Tile, groups: list[_Group], before: list[_Tile]) -> None:
    def far(g: _Group) -> float:
        return min(_differ(tile.small, s) for s in g.looks)
    last = next((b for b in before if _same_box(b, tile)), None)
    if last is not None and far(groups[last.group]) < SAME_PLACE:
        tile.group = last.group
    else:
        d = [far(g) for g in groups]
        if d and min(d) < SAME:
            tile.group = d.index(min(d))
        else:
            groups.append(_Group([tile.small]))
            tile.group = len(groups) - 1
    g = groups[tile.group]
    if len(g.looks) < 12 and far(g) > SAME * 0.5:       # they move, lean back, turn the light on
        g.looks.append(tile.small)


NAME_SCHEMA = {
    "type": "object",
    "properties": {"tiles": {"type": "array", "items": {
        "type": "object", "properties": {"number": {"type": "integer"}, "label": {"type": "string"}, "same_as": {"type": "integer"}},
        "required": ["number", "label", "same_as"], "additionalProperties": False}}},
    "required": ["tiles"], "additionalProperties": False,
}
NAME_SYSTEM = """You see numbered tiles cut from ONE video call recording. Each tile shows one participant: their camera, or their avatar when the camera is off.
For every number return:
- label: the user name printed in the small label at the bottom left of the tile, exactly as written (that corner, enlarged and at other moments, is repeated below the magenta lines). "" if no label is printed. Only read printed text; never guess a name from how someone looks.
- same_as: the lowest number whose tile clearly is the same participant's tile (same room and same person, or the same avatar, or the same printed label); its own number if there is none. When unsure, use its own number."""


def _read_labels(pictures: dict[int, tuple[object, list]]) -> dict[int, tuple[str, int]]:
    """{group: (picture, strips that may show the name)} -> {group: (printed name, group it is the same person as)}"""
    import cv2
    import numpy as np
    content, order = [], list(pictures)
    for n, g in enumerate(order, start=1):
        pic, strips = pictures[g]
        rows = [cv2.resize(pic, (600, round(pic.shape[0] * 600 / pic.shape[1])))]
        for strip in strips or [_label_strip(pic)]:      # enlarged: the label is tiny in a big tile
            z = min(2.5, 600 / strip.shape[1])
            strip = cv2.resize(strip, None, fx=z, fy=z, interpolation=cv2.INTER_CUBIC)
            rows.append(cv2.copyMakeBorder(strip, 12, 0, 0, 600 - strip.shape[1], cv2.BORDER_CONSTANT, value=(255, 0, 255)))
        content.append((f"Tile {n}:", cv2.imencode(".jpg", np.vstack(rows), [cv2.IMWRITE_JPEG_QUALITY, 90])[1].tobytes()))
    data, _ = llm.gemini_vision(NAME_SYSTEM, content, NAME_SCHEMA, "tiles")
    out = {}
    for t in data.get("tiles", []):
        n, same = t.get("number"), t.get("same_as")
        if isinstance(n, int) and 1 <= n <= len(order):
            same = same if isinstance(same, int) and 1 <= same <= n else n
            out[order[n - 1]] = (str(t.get("label") or "").strip()[:40], order[same - 1])
    return out


def _by_border(job: Job, clips: list[Clip]) -> tuple[People, dict[str, object]] | None:
    """People found by the green border, and a picture of each. None if there's no such border."""
    tiles, groups = _tiles(job, clips)
    if len(tiles) < FPS * 2:
        return None
    into = {g: g for g in range(len(groups))}

    def root(g: int) -> int:
        while into[g] != g:
            g = into[g]
        return g
    # In the focus view the person in the big tile also has a small one: both light up together.
    lit: dict[int, set] = {}
    for x in tiles:
        lit.setdefault(x.group, set()).add((x.clip, x.t))
    for a in lit:
        for b in lit:
            if a < b and len(lit[a] & lit[b]) > 0.8 * min(len(lit[a]), len(lit[b])) and min(len(lit[a]), len(lit[b])) >= 2 * FPS \
                    and len(lit[a] & lit[b]) > 0.5 * max(len(lit[a]), len(lit[b])):
                into[root(b)] = root(a)
    seen = Counter(root(x.group) for x in tiles)
    names: dict[int, str] = {}
    main = {r: [g for g in range(len(groups)) if root(g) == r] for r, n in seen.items() if n >= FPS * 0.6}
    if main:
        order = [r for r, _ in seen.most_common(MAX_PEOPLE * 2) if r in main]
        shown = {r: (max((groups[g] for g in main[r]), key=lambda g: g.area).picture,
                     [x[2] for x in sorted((x for g in main[r] for x in groups[g].labels), key=lambda x: -x[0])[:3]]) for r in order}
        try:
            for r, (label, same) in _read_labels(shown).items():
                into[root(r)] = root(same)
                if label:
                    names.setdefault(root(same), label)
        except llm.LLMUnavailable as e:
            log.warning("Names in the call weren't read: %s", e)
    seen = Counter(root(x.group) for x in tiles)
    order = [r for r, n in seen.most_common(MAX_PEOPLE) if n >= FPS * 0.6]
    pid = {r: f"p{n}" for n, r in enumerate(order, start=1)}
    out, pictures = People(how="border"), {}
    for r in order:
        g = max((g for i, g in enumerate(groups) if root(i) == r), key=lambda g: g.area)
        out.people.append(Person(id=pid[r], name=next((v for k, v in names.items() if root(k) == r), ""),
                                 look=[int(v) for v in g.looks[0].flatten()]))
        pictures[pid[r]] = g.picture
    for c in clips:
        out.spots[c.id] = _spots([x for x in tiles if x.clip == c.id and root(x.group) in pid], lambda x: pid[root(x.group)])
    return out, pictures


def _spots(tiles: list[_Tile], who) -> list[Spot]:
    """Runs of the same person in the same tile. Lit twice (big and small tile): the big one counts."""
    best: dict[tuple[float, str], _Tile] = {}
    for x in tiles:
        k = (x.t, who(x))
        if k not in best or x.box[2] * x.box[3] > best[k].box[2] * best[k].box[3]:
            best[k] = x
    runs: list[list] = []
    for (t, w), x in sorted(best.items(), key=lambda kv: kv[0][0]):
        run = next((r for r in reversed(runs[-8:]) if r[0] == w and t - r[1][-1].t <= 1.0 and _same_box(r[1][-1], x)), None)
        if run:
            run[1].append(x)
        else:
            runs.append([w, [x]])
    out = []
    for w, xs in runs:
        W, H = xs[0].size
        x, y, bw, bh = (median(v.box[i] for v in xs) for i in range(4))
        f = [v.face for v in xs if v.face]
        face = tuple(round(float(median(v[i] for v in f)), 4) for i in range(4)) if f else None
        out.append(Spot(who=w, start=round(xs[0].t, 2), end=round(xs[-1].t + 1 / FPS, 2), face=face,
                        box=(round(x / W, 4), round(y / H, 4), round(bw / W, 4), round(bh / H, 4))))
    return out


def by_spots(words: list[Word], spots: dict[str, list[Spot]]) -> dict[int, str]:
    """Who says each word: whose border was lit while it was said (it lights up a little late and
    stays on a little longer). Two at once: whoever was talking already goes on."""
    out: dict[int, str] = {}
    last: dict[str, tuple[str, float]] = {}
    for w in sorted(words, key=lambda w: (w.clip, w.start)):
        a, b = w.start - 0.05, w.end + 0.3
        score: Counter = Counter()
        near: tuple[float, str] | None = None
        for s in spots.get(w.clip, []):
            cover = min(b, s.end) - max(a, s.start)
            if cover > 0:
                score[s.who] += cover
            elif near is None or -cover < near[0]:
                near = (-cover, s.who)
        before = last.get(w.clip)
        if score:
            if before and w.start - before[1] < 1.5 and before[0] in score:
                score[before[0]] += 0.25 * (b - a)
            out[w.id] = score.most_common(1)[0][0]
        elif near and near[0] < 1.5:
            out[w.id] = near[1]
        elif before and w.start - before[1] < 3:
            out[w.id] = before[0]
        else:
            continue
        last[w.clip] = (out[w.id], w.end)
    return out


# ---- voices --------------------------------------------------------------------------------
def _by_voice(job: Job, clips: list[Clip], words: list[Word]) -> tuple[People, dict[int, str]] | None:
    """Speaker labels from Deepgram. All clips go in as one sound, so a voice keeps its number."""
    from editor import transcribe
    clips = [c for c in clips if c.audio and (job.dir / c.audio).exists()]
    if not clips:
        return None
    with tempfile.TemporaryDirectory(dir=job.dir) as d:
        joined = Path(d) / "all.flac"
        args = [a for c in clips for a in ("-i", str(job.dir / c.audio))]
        ff.run([*args, "-filter_complex", "".join(f"[{i}:a]" for i in range(len(clips))) + f"concat=n={len(clips)}:v=0:a=1[a]",
                "-map", "[a]", "-c:a", "flac", str(joined)])
        heard = transcribe.speakers(joined)
    who, t0 = {}, 0.0
    for c in clips:
        for w in words:
            if w.clip != c.id:
                continue
            a, b = w.start + t0, w.end + t0
            hit = max(heard, key=lambda h: min(b, h[1]) - max(a, h[0]), default=None)
            if hit and min(b, hit[1]) - max(a, hit[0]) > -1.0:
                who[w.id] = f"p{hit[2] + 1}"
        t0 += c.duration
    order = [p for p, _ in Counter(who.values()).most_common(MAX_PEOPLE)]
    new = {p: f"p{n}" for n, p in enumerate(order, start=1)}
    return People(how="voices", people=[Person(id=p) for p in new.values()]), {i: new[p] for i, p in who.items() if p in new}


# ---- finding -------------------------------------------------------------------------------
def find(job: Job, clips: list[Clip], words: list[Word], voices: bool = True) -> tuple[People, dict[int, str]] | None:
    """Look for the people in the talk clips. Returns what was found and who says which word.
    voices=False: only when the call's green border shows it, which costs nothing."""
    import cv2
    talk = [c for c in clips if c.role == Role.talk and c.media and (job.dir / c.media).exists()]
    wide = [c for c in talk if c.landscape]
    found = _by_border(job, wide) if wide else None
    if found is not None:
        people, pictures = found
        who = by_spots(words, people.spots)
        folder = job.dir / "people"
        folder.mkdir(exist_ok=True)
        for pid, pic in pictures.items():
            k = min(1.0, 320 / pic.shape[1])
            cv2.imencode(".jpg", cv2.resize(pic, None, fx=k, fy=k, interpolation=cv2.INTER_AREA))[1].tofile(folder / f"{pid}.jpg")
        said = Counter(who.values())
        people.people = [p for p in people.people if said[p.id] or sum(s.end - s.start for v in people.spots.values() for s in v if s.who == p.id) > 2]
        for p in people.people:
            remember(job, p)
        _known(job, people)
        return people, who
    return _by_voice(job, talk, words) if voices else None


def apply(job: Job, clips: list[Clip], words: list[Word], found: People, who: dict[int, str]) -> None:
    """Save what was found. Calls are cropped to whoever is talking from now on."""
    for w in words:
        w.who = who.get(w.id)
    for c in clips:
        if c.role == Role.talk and c.frame == "fitblur" and found.spots.get(c.id) and (settings().get("people") or {}).get("follow", True):
            c.frame = "speaker"
    from editor import pool  # late import: it builds on edits, which gets here through the pipeline
    job.save("people.json", found)
    pool.save_clips(job, clips)
    job.save("words.json", words)


_scans = threading.Semaphore(2)      # every one decodes a whole video


def prepare(job: Job, clips: list[Clip], words: list[Word]):
    """Start looking for a call's people in the background. Returns a function that waits for the
    answer: (people, who says which word), or None."""
    if not (settings().get("people") or {}).get("find", True):
        return lambda: None
    if (known := load(job)) is not None:        # the edit is being made again: names and places stay
        return lambda: (known, by_spots(words, known.spots) if known.how == "border" else {w.id: w.who for w in job.load("words.json", list[Word]) if w.who})
    words = [w.model_copy() for w in words]     # the caller goes on changing its own

    def work():
        try:
            with _scans:
                return find(job, clips, words, voices=False)
        except Exception as e:  # noqa: BLE001 - the edit is fine without it, and it can be tried again on the page
            log.warning("Looking for people failed: %s", e)
            return None
    pool = ThreadPoolExecutor(1, thread_name_prefix="people")
    job_ = pool.submit(work)
    pool.shutdown(wait=False)
    return job_.result


def keep_names(new: People, old: People) -> dict[str, str]:
    """After looking again: whoever looks like someone from before keeps the name and place they
    had. Returns {old id: new id}."""
    ids: dict[str, str] = {}
    voices = new.how == old.how == "voices"
    for p in new.people:
        same = [(0.0, q) for q in old.people if voices and q.id == p.id] or [
            (d, q) for q in old.people if p.look and len(p.look) == len(q.look) and q.id not in ids and (d := _far(p.look, q.look)) < SAME]
        if same:
            q = min(same, key=lambda x: x[0])[1]
            ids[q.id] = p.id
            p.name = q.name or p.name
            if old.places.get(q.id):
                new.places[p.id] = old.places[q.id]
    return ids


def ui(job: Job, found: People, words: list[Word]) -> dict:
    said = Counter(w.who for w in words if w.who and not w.cut)
    called = names(job, found)
    # Discord's border was read, or their place was marked, for at least one clip.
    placed = {s.who for v in found.spots.values() for s in v} | {p for p, v in found.places.items() if v}

    def picture(pid: str) -> str | None:
        f = job.dir / "people" / f"{pid}.jpg"
        return f"/jobs/{job.id}/people/{pid}.jpg?v={int(f.stat().st_mtime)}" if f.exists() and found.how == "border" else None
    return {"how": found.how, "list": [{"id": p.id, "name": called[p.id], "named": called[p.id] != f"Person {p.id[1:]}", "words": said[p.id],
                                        "picture": picture(p.id), "placed": p.id in placed} for p in found.people]}


# Clips cut from the same recording show the same people: a name given in one of them is
# remembered next to the recording and used in the others.
def _book(job: Job) -> Job | None:
    parent = job.status().get("parent")
    try:
        return Job.open(parent) if parent else None
    except FileNotFoundError:
        return None


def _far(a: list[int], b: list[int]) -> float:
    import numpy as np
    return _differ(*(np.array(v, np.float32).reshape(THUMB[1], THUMB[0], 3) for v in (a, b)))


def _known(job: Job, people: People) -> bool:
    """Fill in missing names from other clips of the same recording."""
    book = _book(job)
    if book is None or not book.has("names.json"):
        return False
    rows, changed = book.load("names.json", list), False
    for p in people.people:
        if p.name or not p.look:
            continue
        d = [(_far(p.look, r["look"]), r["name"]) for r in rows if len(r["look"]) == len(p.look)]
        if d and min(d)[0] < SAME:
            p.name, changed = min(d)[1], True
    return changed


def remember(job: Job, person: Person) -> None:
    book = _book(job)
    if book is None or not person.look or not person.name:
        return
    with book.lock:
        rows = book.load("names.json", list) if book.has("names.json") else []
        rows = [r for r in rows if r["look"] != person.look]
        book.save("names.json", [*rows, {"name": person.name, "look": person.look}][-60:])


def names(job: Job, people: People) -> dict[str, str]:
    """What to call everyone: their name, else "Person 2"."""
    filled = people.model_copy(deep=True)
    _known(job, filled)
    return {p.id: p.name or f"Person {p.id[1:]}" for p in filled.people}


# ---- the picture ---------------------------------------------------------------------------
@dataclass(frozen=True)
class View:
    """The part of a clip's picture that is shown instead of all of it."""
    box: Box
    face: Box | None = None
    always: bool = field(default=False, repr=False)      # fills the frame, however much it's blown up (reframe.py)

    def crop(self, clip: Clip, w: float, h: float, W: float) -> tuple[tuple[int, int, int, int], str]:
        """Pixels to cut out of the clip for a w x h area of a frame W wide, and how they go in:
        "fill", or "fitblur" when the tile is too small to be blown up that far. Then as much of
        the area is filled as looks alright, around the face."""
        x, y = self.box[0] * clip.width, self.box[1] * clip.height
        bw, bh = self.box[2] * clip.width, self.box[3] * clip.height
        fill = max(w / bw, h / bh)
        k = fill if self.always else min(fill, max(MAX_BLOWUP * W / 1080, SMALL_CROP * w / bw))
        cw, ch = min(bw, w / k), min(bh, h / k)
        fx, fy = (self.face[0] * clip.width, self.face[1] * clip.height) if self.face else (x + bw / 2, y + bh / 2)
        x, y = min(max(fx - cw / 2, x), x + bw - cw), min(max(fy - ch / 2, y), y + bh - ch)
        x0, y0 = int(max(0, x)) // 2 * 2, int(max(0, y)) // 2 * 2
        size = max(16, int(min(cw, clip.width - x0)) // 2 * 2), max(16, int(min(ch, clip.height - y0)) // 2 * 2)
        return (x0, y0, *size), "fill" if k >= fill * 0.999 else "fitblur"

    def has(self, at: list[float], clip: Clip) -> bool:
        """Is this spot in the frame? At its very edge doesn't count: half of the thing is cropped away there."""
        x, y, w, h = self.crop(clip, 1080, 1920, 1080)[0]
        return (x + w * 0.08 <= at[0] * clip.width <= x + w * 0.92
                and y + h * 0.08 <= at[1] * clip.height <= y + h * 0.92)


def _inset(b: Box) -> Box:
    """Without the green border, which is equally thick on tiles of any size."""
    dx, dy = max(b[2] * 0.012, 0.0035), max(b[3] * 0.02, 0.0065)
    return b[0] + dx, b[1] + dy, b[2] - 2 * dx, b[3] - 2 * dy


def view_of(people: People | None, pid: str | None, clip: str, t: float) -> View | None:
    """Where this person is at this moment: the place set by hand, else their tile when they
    (last or next) talked."""
    if people is None or not pid:
        return None
    if by_hand := people.places.get(pid, {}).get(clip):
        return View(by_hand, _head_near(people, pid, clip, t, by_hand))
    mine = [s for s in people.spots.get(clip, []) if s.who == pid]
    if not mine:
        return None
    s = min(mine, key=lambda s: (max(0.0, s.start - t, t - s.end), -s.box[2] * s.box[3]))
    return View(_inset(s.box), _head_near(people, pid, clip, t, s.box) or s.face)


def _head_near(people: People, pid: str, clip: str, t: float, box: Box) -> Box | None:
    """Where their head is around this moment; people lean in, sit back and move over."""
    mine = [h for h in people.heads.get(clip, {}).get(pid, []) if -2.0 <= h[0] - t <= 4.0
            and box[0] <= h[1] <= box[0] + box[2] and box[1] <= h[2] <= box[1] + box[3]]
    near = [h[1:] for h in mine if -0.3 <= h[0] - t <= 2.0]
    near = near if len(near) > 1 else [h[1:] for h in mine]
    return tuple(round(float(median(v)), 4) for v in zip(*near)) if len(near) > 1 else None


@dataclass
class Shot:
    """From this frame of the edit to that one, one view is shown (None = the whole picture)."""
    start: int
    end: int
    view: View | None
    who: str | None = None


def views(job: Job, clips: list[Clip], segments: list[Segment], placed, length: float, fps: int) -> list[Shot]:
    """What part of the picture shows when. Empty when nothing is cropped to a person.

    Changes fall between words, like all layout changes; turns shorter than HOLD_S don't count."""
    follow = {c.id for c in clips if c.role == Role.talk and c.frame == "speaker"}
    fixed = [s for s in segments if s.show]
    if not placed or not (follow or fixed) or (people := load(job)) is None:
        return []
    by_id = {c.id: c for c in clips}
    span = timeline._bounds(placed, length)
    rows = []           # [start, end, clip, who, decided by hand, source time]
    for p in placed:
        w = p.word
        seg = next((s for s in fixed if s.from_word <= w.id <= s.to_word), None)
        who = (seg.show if seg.show != "all" else None) if seg else w.who if w.clip in follow else None
        rows.append([*span[w.id], w.clip, who, seg is not None or w.clip not in follow, w.start, w.id, w.start - p.start])
    # A zoom to a spot outside of what's shown needs the whole picture.
    whole: set[int] = set()
    for s in segments:
        if s.zoom > 1.001 and s.zoom_at and s.layout == "face":
            mine = [r for r in rows if s.from_word <= r[6] <= s.to_word]
            if any((v := view_of(people, r[3], r[2], r[5])) is not None and not v.has(s.zoom_at, by_id[r[2]]) for r in mine):
                whole |= {r[6] for r in mine}
    turns: list[list] = []
    for r in rows:
        if turns and turns[-1][2:5] == r[2:5]:
            turns[-1][1] = r[1]
        else:
            turns.append(list(r))

    # Short turns join the longer neighbour, words nobody was heard saying join whoever is on.
    def weak(t) -> bool:
        return not t[4] and (t[3] is None or t[1] - t[0] < HOLD_S)
    while True:
        short = [i for i, t in enumerate(turns) if weak(t)]
        done = True
        for i in sorted(short, key=lambda i: turns[i][1] - turns[i][0]):
            t = turns[i]
            beside = [turns[j] for j in (i - 1, i + 1) if 0 <= j < len(turns) and turns[j][2] == t[2] and not turns[j][4] and turns[j][3]]
            if not beside:
                continue
            n = max(beside, key=lambda x: x[1] - x[0])
            n[0], n[1] = min(n[0], t[0]), max(n[1], t[1])
            del turns[i]
            joined = [turns[0]]
            for x in turns[1:]:
                if joined[-1][2:5] == x[2:5]:
                    joined[-1][1] = x[1]
                else:
                    joined.append(x)
            turns, done = joined, False
            break
        if done:
            break

    # Tiles move when people join or leave: within a turn, follow the tile too.
    out: list[Shot] = []
    for a, b, clip, who, *_ in turns:
        inside = [r for r in rows if r[2] == clip and a - 1e-6 <= r[0] and r[1] <= b + 1e-6] or [[a, b, clip, who, False, 0.0, -1, 0.0]]
        steps: list[list] = []
        before = inside[0][7]
        for r in inside:
            v = None if r[6] in whole else view_of(people, who, clip, r[5])
            cut, before = abs(r[7] - before) > 0.05, r[7]        # something was cut out right before this word
            if steps and _close(steps[-1][2], v) and not (cut and people.heads and _moved(steps[-1][2], v)):
                steps[-1][1] = r[1]
            else:
                steps.append([r[0], r[1], v])
        steps[0][0], steps[-1][1] = a, b
        for s, e, v in steps:
            fs, fe = round(s * fps), round(e * fps)
            if fe > fs:
                out.append(Shot(fs, fe, v, who))
    return out


def pieces(job: Job, clips: list[Clip], plan: EditPlan, placed: list, fps: int) -> list[Piece]:
    """timeline.pieces() with the views in it: what every render, preview and export goes by."""
    length = round(total(plan.ranges) * fps) / fps
    shots = views(job, clips, plan.segments, placed, length, fps)
    if plan.framing:
        shots = _framed(clips, plan, placed, shots, fps)
    return _small(job, clips, timeline.pieces(plan.ranges, plan.segments, placed, fps, shots))


BUBBLE_FACE = 2.7       # the bubble is this many faces wide


def _small(job: Job, clips: list[Clip], ps: list[Piece]) -> list[Piece]:
    """In a bubble or the half of a split, the middle of the picture often has the chest in it instead
    of the face: cut out what's around the face."""
    by_id = {c.id: c for c in clips}
    for p in ps:
        lay, clip = p.seg.layout if p.seg and p.seg.media in by_id else "face", by_id.get(p.clip)
        if lay not in ("bubble", "split") or clip is None or clip.role != Role.talk or (p.view and not p.view.always):
            continue
        face = p.view.face if p.view else _usual_face(job, clip, p.src_start, p.src_start + p.duration)
        if not face:
            continue
        fx, fy, fw, fh = face[0] * clip.width, face[1] * clip.height, face[2] * clip.width, face[3] * clip.height
        shape = 1.0 if lay == "bubble" else 9 / (16 * (1 - SPLIT_TOP))       # width by height
        w = min(clip.width, clip.height * shape)
        if lay == "bubble":
            w = min(w, max(fw * BUBBLE_FACE, w * 0.45))
        h = w / shape
        x, y = min(max(0.0, fx - w / 2), clip.width - w), min(max(0.0, fy + fh * 0.12 - h / 2), clip.height - h)
        p.view = View((x / clip.width, y / clip.height, w / clip.width, h / clip.height), face, always=True)
    return ps


def _usual_face(job: Job, clip: Clip, a: float, b: float) -> Box | None:
    """Middle and size of the face (fractions of the clip) around a piece of it."""
    seen = sorted((max(a - t, t - b, 0.0), f) for t, f in faces.track(job, clip))
    near = [f for d, f in seen if d <= 30][:15]
    if len(near) < 3:
        return None
    x0, y0, x1, y1 = (median(f[i] for f in near) for i in range(4))
    return (x0 + x1) / 2, (y0 + y1) / 2, x1 - x0, y1 - y0


def _framed(clips: list[Clip], plan: EditPlan, placed: list, shots: list[Shot], fps: int) -> list[Shot]:
    """The views with the even framing of a clip (reframe.py) wherever nobody in particular is shown."""
    by_id, out, acc = {c.id: c for c in clips}, [], 0
    taken = [(s.start, s.end) for s in shots if s.view]
    spans = timeline.segment_spans([s for s in plan.segments if s.zoom > 1.001 and s.zoom_at and s.layout == "face"],
                                   placed, total(plan.ranges), fps)
    for r in plan.ranges:
        first, n = acc, round(r.duration * fps)
        acc += n
        framing = plan.framing.get(r.clip)
        if framing is None or not n or r.clip not in by_id:
            continue
        marks = [(max(0, round((s.start - r.start) * fps)), min(n, round((s.end - r.start) * fps)), s) for s in framing.steps]
        marks = [m for m in marks if m[1] > m[0]]
        # A change right after or before a cut belongs on the cut: one jump instead of two.
        while len(marks) > 1 and (i := next((i for i, m in enumerate(marks) if m[1] - m[0] < JUMP_S * fps), None)) is not None:
            j = i + 1 if i + 1 < len(marks) else i - 1
            marks[j] = (min(marks[i][0], marks[j][0]), max(marks[i][1], marks[j][1]), marks[j][2])
            del marks[i]
        for a, b, step in marks:
            view = View(tuple(step.box), tuple(step.face), always=True)
            # Where a person is shown, or a zoom goes to a spot outside of this, that stays.
            free = [(first + a, first + b)]
            for x, y in taken + [(x, y) for s, x, y in spans if not view.has(s.zoom_at, by_id[r.clip])]:
                free = [p for u, v in free for p in ((u, min(v, x)), (max(u, y), v)) if p[1] > p[0]]
            out += [Shot(u, v, view) for u, v in free]
    return sorted([s for s in shots if s.view] + out, key=lambda s: s.start)


def _moved(a: View | None, b: View | None) -> bool:
    """They sit somewhere else now. Where the video jumps anyway, the crop can move with them."""
    return bool(a and b and a.face and b.face and abs(a.face[0] - b.face[0]) > 0.3 * a.face[2])


def _close(a: View | None, b: View | None) -> bool:
    if a is None or b is None:
        return a is b
    return all(abs(x - y) < 0.01 for x, y in zip(a.box, b.box))
