"""Camera cuts for calls: the picture stays on whoever talks, and now and then cuts to someone
reacting, or to the whole call.

Laughing, doubling over, throwing the hands up: people who react move. So everyone's tile is
watched for more movement than is usual for them. The liveliest moments get a cut; where nothing
stands out for long, the best of what there is breaks up the shot.

Every cut is a Segment with `show` (and auto=True), so it can be moved, removed and undone like
any other edit, and mixing again replaces only these.
"""

from __future__ import annotations

import logging
import subprocess
from dataclasses import dataclass, field

from editor import people, timeline
from editor.edits import EditError, _load, change_range, edit_plan
from editor.job import Job
from editor.models import Clip, EditPlan, Range, Role, Word
from editor.people import FPS, People

log = logging.getLogger(__name__)

WIDTH = 960                 # recordings are looked at this wide
LIVELY = 3.0                # movement (in units of the person's usual ups and downs) that is worth a cut
ALONE_S = 1.2               # never leave less than this of the shot before or after a cut
START_S = 2.0               # the hook stays on whoever says it
REACTION_S, WHOLE_S = (1.3, 2.4), (1.8, 3.2)
# How long the picture stays before another cut may come, and after how long one has to.
AMOUNTS = {"some": (4.5, 9.0), "lots": (2.6, 5.5)}


@dataclass
class Seen:
    """What watching the call gave, by clip and person."""
    moves: dict[str, dict[str, dict[int, float]]] = field(default_factory=dict)      # frame number (FPS) -> liveliness
    heads: dict[str, dict[str, list[list[float]]]] = field(default_factory=dict)     # [time, x, y, width, height]


def _stretches(ranges: list[Range], clip: Clip) -> list[tuple[float, float]]:
    """The parts of the clip that are in the video, close ones joined."""
    out: list[list[float]] = []
    for r in sorted((r for r in ranges if r.clip == clip.id), key=lambda r: r.start):
        a, b = max(0.0, r.start - 1), min(clip.duration, r.end + 1)
        if out and a - out[-1][1] < 5:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [(a, b) for a, b in out]


def _head(pic, cascade) -> tuple[float, float, float, float] | None:
    """The face in a camera tile, also in the dark and with the head tilted: whoever laughs leans over."""
    import cv2
    import numpy as np
    k = 320 / pic.shape[1]
    grey = cv2.createCLAHE(3.0, (8, 8)).apply(cv2.cvtColor(cv2.resize(pic, None, fx=k, fy=k), cv2.COLOR_BGR2GRAY))
    h, w = grey.shape
    for angle in (0, 20, -20):
        turn = cv2.getRotationMatrix2D((w / 2, h / 2), angle, 1)
        found = cascade.detectMultiScale(cv2.warpAffine(grey, turn, (w, h)) if angle else grey, 1.1, 6, minSize=(40, 40))
        if len(found):
            x, y, bw, bh = max(found, key=lambda b: b[2] * b[3])
            mx, my = cv2.invertAffineTransform(turn) @ np.array([x + bw / 2, y + bh / 2, 1])
            return mx / k, my / k, bw / k, bh / k
    return None


def watch(job: Job, clips: list[Clip], ranges: list[Range], found: People) -> Seen:
    """How much everyone moves, and where their head is, in the parts that are in the video."""
    import cv2
    import numpy as np
    cascade = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
    seen = Seen()
    raw: dict[str, dict[str, dict[int, float]]] = {}
    # An avatar doesn't react.
    cams = [p for p in found.people if not p.look or people._plain(np.array(p.look, np.float32).reshape(people.THUMB[1], people.THUMB[0], 3)) is None]
    for clip in clips:
        if clip.role != Role.talk or not clip.landscape or not clip.media:
            continue
        w, h = WIDTH, round(WIDTH * clip.height / clip.width / 2) * 2
        for a, b in _stretches(ranges, clip):
            p = subprocess.Popen(["ffmpeg", "-hide_banner", "-v", "error", "-nostdin", "-ss", f"{a:.3f}", "-t", f"{b - a:.3f}",
                                  "-i", str(job.dir / clip.media), "-map", "0:v:0", "-vf", f"fps={FPS},scale={w}:{h}",
                                  "-f", "rawvideo", "-pix_fmt", "bgr24", "-"], stdout=subprocess.PIPE)
            before: dict[str, tuple] = {}
            n = round(a * FPS)
            try:
                while len(data := p.stdout.read(w * h * 3)) == w * h * 3:
                    f, t = np.frombuffer(data, np.uint8).reshape(h, w, 3), n / FPS
                    for who in cams:
                        v = people.view_of(found, who.id, clip.id, t)
                        if v is None:
                            continue
                        x, y = int(v.box[0] * w), int(v.box[1] * h)
                        pic = f[y:y + int(v.box[3] * h), x:x + int(v.box[2] * w)]
                        if min(pic.shape[:2]) < 40:
                            continue
                        small = cv2.resize(pic[:round(pic.shape[0] * 0.8)], people.THUMB, interpolation=cv2.INTER_AREA)
                        if who.look and people._far([int(i) for i in small.flatten()], who.look) > people.SAME_PLACE:
                            continue            # the tiles moved: that's somebody else, or nobody
                        grey = cv2.resize(cv2.cvtColor(pic, cv2.COLOR_BGR2GRAY), (96, 54), interpolation=cv2.INTER_AREA)
                        grey = cv2.GaussianBlur(grey, (3, 3), 0).astype(np.float32)
                        old = before.get(who.id)
                        if old is not None and old[0] == v.box:
                            raw.setdefault(clip.id, {}).setdefault(who.id, {})[n] = float(np.abs(grey - old[1]).mean())
                        before[who.id] = (v.box, grey)
                        if n % 2 == 0 and (head := _head(pic, cascade)):
                            seen.heads.setdefault(clip.id, {}).setdefault(who.id, []).append(
                                [round(t, 2), *(round(float(i), 4) for i in ((x + head[0]) / w, (y + head[1]) / h, head[2] / w, head[3] / h))])
                    n += 1
            finally:
                p.stdout.close()
                p.kill()
                p.wait()
    for cid, folk in raw.items():
        for pid, by_frame in folk.items():
            smooth = {n: float(np.mean([by_frame[m] for m in range(n - 2, n + 3) if m in by_frame])) for n in by_frame}
            usual = float(np.median(list(smooth.values())))
            spread = float(np.median([abs(v - usual) for v in smooth.values()])) + 0.05 + 0.05 * usual
            seen.moves.setdefault(cid, {})[pid] = {n: (v - usual) / spread for n, v in smooth.items()}
    return seen


@dataclass
class _Cut:
    a: int              # first and last word, as positions among the placed words
    b: int
    target: str         # a person, or "all"
    score: float


def choose(placed, span: dict, shown: list[str | None], shots: list[int], blocked: set[int], zoomed: set[int],
           seen: Seen, amount: str) -> list[_Cut]:
    """Where to cut away. For every placed word: who is shown without any cuts, and which shot that is."""
    gap, longest = AMOUNTS[amount]
    ids = [p.word.id for p in placed]
    starts, ends = [span[i][0] for i in ids], [span[i][1] for i in ids]

    def lively(pid: str, a: int, b: int) -> float | None:
        v = []
        for p in placed[a:b + 1]:
            track = seen.moves.get(p.word.clip, {}).get(pid, {})
            frames = range(int(p.word.start * FPS), int(p.word.end * FPS) + 2)
            got = [track[n] for n in frames if n in track]
            if len(got) < len(frames):
                return None             # not in their place the whole time
            v += [max(-1.0, min(8.0, x)) for x in got]
        return sum(v) / len(v)

    def roams(pid: str, a: int, b: int) -> float:
        """How far the head goes from side to side. The crop stands still, so far is bad."""
        t0, t1 = placed[a].word.start - 0.2, placed[b].word.end + 0.2
        x = [h[1] / h[3] for h in seen.heads.get(placed[a].word.clip, {}).get(pid, []) if t0 <= h[0] <= t1]
        return max(x) - min(x) if x else 0.0
    folk = sorted({pid for c in seen.moves.values() for pid in c})
    first_of = {s: shots.index(s) for s in set(shots)}
    last_of = {s: len(shots) - 1 - shots[::-1].index(s) for s in set(shots)}
    options: list[_Cut] = []
    for a in range(len(placed)):
        if starts[a] < START_S or a in blocked:
            continue
        for b in range(a, len(placed)):
            length = ends[b] - starts[a]
            if b in blocked or length > WHOLE_S[1] or placed[b].word.clip != placed[a].word.clip:
                break
            lead, rest = starts[a] - starts[first_of[shots[a]]], ends[last_of[shots[b]]] - ends[b]
            if 0 < lead < ALONE_S or 0 < rest < ALONE_S:
                continue
            fits = 0.3 * sum(i in zoomed for i in range(a, b + 1)) / (b - a + 1)
            if REACTION_S[0] <= length <= REACTION_S[1] and shots[a] == shots[b]:
                for pid in folk:
                    if pid != shown[a] and (v := lively(pid, a, b)) is not None:
                        options.append(_Cut(a, b, pid, v - 4 * fits - 4 * max(0.0, roams(pid, a, b) - 0.6)))
            if WHOLE_S[0] <= length and len(folk) > 1 and any(shown[a:b + 1]):
                # Good when several react at once, or when the word goes back and forth.
                all_ = [v for pid in folk if (v := lively(pid, a, b)) is not None]
                if len(all_) > 1:
                    options.append(_Cut(a, b, "all", sum(min(4.0, v) for v in all_) / len(all_) + 0.8 * (len(set(shots[a:b + 1])) - 1) + 0.5 - 4 * fits))
    cuts: list[_Cut] = []

    def free(o: _Cut, space: float) -> bool:
        return all(starts[o.a] - ends[c.b] >= space or starts[c.a] - ends[o.b] >= space for c in cuts)

    def worth(o: _Cut) -> float:
        """The same face again and again is as dull as never leaving the speaker."""
        near = sorted(cuts, key=lambda c: abs(c.a - o.a))[:2]
        return o.score - 1.5 * sum(c.target == o.target for c in near)
    while True:
        best = max((o for o in options if free(o, gap)), key=worth, default=None)
        if best is None or worth(best) < LIVELY:
            break
        cuts.append(best)
    # A long stretch on one person: something has to happen, however quiet everybody is.
    while True:
        edges = sorted({0.0, ends[-1] if ends else 0.0, *(starts[first_of[s]] for s in first_of), *(starts[c.a] for c in cuts), *(ends[c.b] for c in cuts)})
        long = [(x, y) for x, y in zip(edges, edges[1:]) if y - x > longest]
        found = None
        for x, y in long:
            inside = [o for o in options if starts[o.a] >= x + longest * 0.3 and ends[o.b] <= y - longest * 0.2 and free(o, min(gap, longest * 0.3))]
            if inside:
                found = max(inside, key=worth)
                break
        if found is None:
            break
        cuts.append(found)
    # Everyone together at least once: one of the weaker cuts makes room for it.
    if len(cuts) >= 3 and not any(c.target == "all" for c in cuts):
        for weak in sorted(cuts, key=lambda c: c.score):
            cuts.remove(weak)
            near = [o for o in options if o.target == "all" and free(o, gap) and abs(starts[o.a] - starts[weak.a]) < gap]
            if near:
                cuts.append(max(near, key=lambda o: o.score))
                break
            cuts.append(weak)
    return sorted(cuts, key=lambda c: c.a)


def _clear(plan: EditPlan, words: list[Word]) -> None:
    for s in [s for s in plan.segments if s.auto]:
        change_range(plan, words, s.from_word, s.to_word, {"show": None, "auto": False})


def mix(job: Job, clips: list[Clip], words: list[Word], plan: EditPlan, amount: str, seen: Seen | None = None) -> int:
    """Put camera cuts into the plan (in place), instead of those of an earlier time. Returns how many."""
    _clear(plan, words)
    found = people.load(job)
    if amount not in AMOUNTS or found is None or not plan.ranges:
        return 0
    if seen is None:
        seen = watch(job, clips, plan.ranges, found)
    if not seen.moves:
        return 0
    placed = timeline.place_words(words, plan.ranges)
    length = timeline.total(plan.ranges)
    base = people.views(job, clips, plan.segments, placed, length, FPS * 6)
    if not base or not any(s.view for s in base):
        return 0
    span = timeline._bounds(placed, length)
    shown, shots = [], []
    for p in placed:
        mid = sum(span[p.word.id]) / 2 * FPS * 6
        i = next((i for i, s in enumerate(base) if s.start <= mid < s.end), len(base) - 1)
        shots.append(0 if not shown else shots[-1] + (shown[-1] != base[i].who))
        shown.append(base[i].who)

    def inside(test) -> set[int]:
        return {i for i, p in enumerate(placed) for s in plan.segments if test(s) and s.from_word <= p.word.id <= s.to_word}
    # What was decided on purpose stays: layouts, people shown by hand, zooms on a spot.
    blocked = inside(lambda s: s.layout != "face" or s.show or (s.zoom > 1.001 and s.zoom_at))
    cuts = choose(placed, span, shown, shots, blocked, inside(lambda s: s.zoom > 1.001), seen, amount)
    at = {p.word.id: span[p.word.id] for p in placed}
    for c in cuts:
        a, b = placed[c.a].word.id, placed[c.b].word.id
        around = [s.id for s in plan.segments if s.zoom > 1.001 and s.from_word <= b and s.to_word >= a]
        first, last = min([a, *(s.from_word for s in plan.segments if s.id in around)]), max([b, *(s.to_word for s in plan.segments if s.id in around)])
        change_range(plan, words, a, b, {"show": c.target, "zoom": 1.0, "zoom_style": "smooth", "zoom_at": None, "auto": True})

        # A zoom that is cut in two would start over; a stump of one isn't worth moving for.
        def seconds(s) -> float:
            mine = [at[i] for i in range(s.from_word, s.to_word + 1) if i in at]
            return mine[-1][1] - mine[0][0] if mine else 0.0
        parts = sorted((s for s in plan.segments if around and not s.auto and s.zoom > 1.001 and first <= s.from_word and s.to_word <= last), key=seconds)
        for k, s in enumerate(parts):
            if seconds(s) < 1.0 or k < len(parts) - 1:
                change_range(plan, words, s.from_word, s.to_word, {"zoom": 1.0, "zoom_style": "smooth", "zoom_at": None})
    return len(cuts)


def save_heads(job: Job, seen: Seen) -> None:
    """Where everyone's head was at each moment: crops go by it from now on."""
    with job.lock:
        found = people.load(job)
        if found is not None and seen.heads:
            found.heads.update(seen.heads)
            job.save("people.json", found)


def remix(job: Job, amount: str) -> EditPlan:
    """The button on the page: camera cuts for a video that's already edited, more, fewer or none."""
    if amount not in (*AMOUNTS, "none"):
        raise EditError("Use none, some or lots.")
    clips, _ = _load(job)
    plan = job.load("plan.json", EditPlan)
    seen = None
    if amount != "none":
        if (found := people.load(job)) is None or not found.people:
            raise EditError("Nobody was looked for in this video yet. Press \"Find people\" first.")
        if not any(c.role == Role.talk and c.frame == "speaker" for c in clips):
            raise EditError("The picture shows everyone the whole time. Turn on following whoever talks first.")
        seen = watch(job, clips, plan.ranges, found)        # takes seconds: not while holding the lock
        if not seen.moves:
            raise EditError("Nobody with a camera could be seen in this video.")

    def fn(plan: EditPlan) -> None:
        if not mix(job, clips, _load(job)[1], plan, amount, seen) and amount != "none":
            raise EditError("There was no good moment for a camera cut.")
    with job.lock:
        plan = edit_plan(job, "Camera: only whoever talks" if amount == "none" else f"Camera cuts: {amount}", fn)
        if seen is not None:
            save_heads(job, seen)       # after the undo step was taken, so undo takes it back too
        return plan
