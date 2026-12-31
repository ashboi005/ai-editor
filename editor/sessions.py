"""Clips mode: one long recording (a Discord session, a stream, a podcast) becomes several Shorts.

The recording is transcribed once and stays as it was uploaded. The AI groups everything said
about one topic, however far apart, and only those stretches are cut out of the recording. Every
clip becomes a job of its own that goes through the normal pipeline with its own brief.
"""

from __future__ import annotations

import logging
import re
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from pydantic import BaseModel, Field

from editor import agy, ff, ingest, library, llm
from editor.brief import Brief
from editor.config import settings
from editor.job import Job
from editor.models import Clip, Role, Transcript, Word
from editor.roman import romanize_words
from editor.transcribe import transcribe_long

log = logging.getLogger(__name__)

MAX_CLIPS = 10
AUTO_CLIPS = 5          # "AI decides": at most this many are made right away, the rest are offered
MAX_PIECES = 12         # stretches per clip: every one is an input file of the render
PAD = 0.6               # seconds kept around a stretch
JOIN = 4.0              # stretches closer than this are cut out as one


class Want(BaseModel):
    """One filled-in line of the form: "Clip 2 is about ___, about ___ long"."""
    topic: str = Field("", max_length=300)
    seconds: int | None = Field(None, ge=10, le=1800)   # None = the default length


class Request(BaseModel):
    count: int = Field(0, ge=0, le=MAX_CLIPS)           # 0 = the AI decides
    seconds: int | None = Field(60, ge=10, le=1800)     # default length; None = as long as it needs
    wants: list[Want] = Field(default_factory=list, max_length=MAX_CLIPS)
    brief: Brief = Field(default_factory=Brief)         # look, pace, zooms, images, music, free-form prompt


class Topic(BaseModel):
    id: str
    title: str
    about: str = ""
    why: str = ""
    spans: list[tuple[int, int]]     # word ids, inclusive, in the order they'll be shown
    seconds: float = 0.0             # speech found, before the edit
    target: int | None = None        # wanted length of the finished clip
    job: str | None = None           # the video made from it
    asked: bool = False              # waiting to be cut out


class Session(BaseModel):
    request: Request
    topics: list[Topic] = Field(default_factory=list)
    summary: str = ""
    notes: list[str] = Field(default_factory=list)


def is_session(job: Job) -> bool:
    return job.has("session.json")


def load(job: Job) -> Session:
    return job.load("session.json", Session)


# ---- lines ---------------------------------------------------------------------------------
def lines(words: list[Word]) -> list[list[Word]]:
    """The transcript in lines the AI can point at: a sentence or a breath, at most ~40 words."""
    out: list[list[Word]] = []
    for w in words:
        cur = out[-1] if out else None
        if (cur is None or cur[-1].clip != w.clip or w.start - cur[-1].end > 0.7 or len(cur) >= 40
                or (len(cur) >= 6 and re.search(r"[.?!।]$", cur[-1].text.strip()))):
            out.append([w])
        else:
            cur.append(w)
    return out


def clock(t: float) -> str:
    t = int(t)
    return f"{t // 3600}:{t // 60 % 60:02d}:{t % 60:02d}" if t >= 3600 else f"{t // 60}:{t % 60:02d}"


# ---- finding topics ------------------------------------------------------------------------
_CLIP = {
    "type": "object",
    "properties": {
        "title": {"type": "string"}, "about": {"type": "string"}, "why": {"type": "string"},
        "wanted": {"type": "integer"},
        "spans": {"type": "array", "items": {
            "type": "object", "properties": {"from_line": {"type": "integer"}, "to_line": {"type": "integer"}},
            "required": ["from_line", "to_line"], "additionalProperties": False}},
    },
    "required": ["title", "about", "why", "wanted", "spans"], "additionalProperties": False,
}
SCHEMA = {
    "type": "object",
    "properties": {"clips": {"type": "array", "items": _CLIP}, "others": {"type": "array", "items": _CLIP},
                   "missing": {"type": "array", "items": {"type": "string"}}, "summary": {"type": "string"}},
    "required": ["clips", "others", "missing", "summary"], "additionalProperties": False,
}

SYSTEM = """You find Shorts in a long, unplanned recording (a Discord call, stream or podcast, spoken in Hinglish). Several people may talk in one audio track, topics come and go, and people return to an earlier topic much later. Each clip you define is edited afterwards by software and another AI, which trims it to length.

Input: what the creator wants, and the transcript as lines "L<number> <time> (<seconds>) text".

Return:
- clips: the clips to make, best first.
  * title: 3-6 words, Roman letters. about: one or two sentences on what the clip says, with names spelled right. why: max 12 words on why it works as a Short.
  * wanted: number of the creator's clip line this answers, 0 if none.
  * spans: every stretch of lines that belongs to this clip, inclusive.
- others: up to 6 further topics worth a clip that you are not making now (same format, wanted = 0). Never something the creator asked for.
- missing: one short sentence for each wanted topic that isn't really talked about in the recording. Never stretch something unrelated to fit.
- summary: one or two plain sentences for the creator on what you found. Never mention line numbers.

Every clip line that names a topic must be in clips with its number in wanted, even when other topics are stronger. Only one that really isn't talked about is left out and goes in missing.

How to choose spans:
- Search the WHOLE recording for each topic, including short returns to it long after the main part. Join all of it into one clip, and leave out the other topics in between.
- One clip = one topic. Different topics never share a clip.
- Start where the topic is set up, so a stranger understands it: whoever watches has not seen the rest. End on a conclusion, punchline or complete thought.
- Include whole exchanges: a question and its answer, a claim and the reaction. No half sentences at the edges.
- Leave out greetings, tech trouble ("can you hear me"), and dead talk.
- Together the spans should hold about 1.5 to 2.5 times the wanted length, so the editor can keep the best of it. If less was said, take all of it. If much more was said, take the strongest parts.
- Keep the spans in the order they were said, unless the creator asks for something else."""


def _named(r: Request) -> int:
    return sum(1 for w in r.wants if w.topic.strip())


def _limit(r: Request) -> int:
    """How many clips are made right away. Every topic the creator names is one of them."""
    return max(r.count or AUTO_CLIPS, _named(r))


def _wishes(r: Request, made: list[Topic]) -> str:
    def long(s: int | None) -> str:
        return f"about {s} s" if s else "as long as the topic needs"
    rows = [f"{i}. about: {w.topic.strip() or '(you choose a strong topic)'}; finished length {long(w.seconds or r.seconds)}"
            for i, w in enumerate(r.wants, start=1)]
    named = _named(r)
    n = (f"Number of clips: exactly {_limit(r)} (fewer only if the recording really doesn't have them)"
         if r.count or named >= AUTO_CLIPS
         else f"Number of clips: one for each of the {named} clip lines, plus your own picks up to {AUTO_CLIPS} in total; only good ones"
         if named else f"Number of clips: you decide, at most {AUTO_CLIPS}; only good ones")
    return (f"What the creator wants\n{n}\nFinished length unless a line says otherwise: {long(r.seconds)}\n"
            + ("Clip lines:\n" + "\n".join(rows) + "\n" if any(w.topic.strip() or w.seconds for w in r.wants) else "")
            + f"In their own words: {r.brief.prompt.strip() or '(nothing extra)'}\n"
            + ("Already made, don't repeat these unless asked:\n" + "\n".join(f"- {t.title}: {t.about}" for t in made) + "\n" if made else ""))


def _ask(job: Job, context: str) -> dict:
    c = settings().get("director") or {}
    if agy.exe():
        try:
            return agy.ask("Read instructions.md, then all of context.md (it can be long), both in the current folder. "
                           "Answer with the JSON object described in instructions.md.", SYSTEM, context, SCHEMA,
                           job.dir / "review" / "topics", model=c.get("agy_model", "gemini-helium-high"),
                           timeout=int(c.get("topics_timeout", 420)))[0]
        except llm.LLMUnavailable as e:
            log.warning("Antigravity couldn't find topics, using the API models: %s", e)
    return llm.complete_json(SYSTEM, context, SCHEMA, "topics")[0]


def _spans(raw: list[dict], ls: list[list[Word]]) -> list[tuple[int, int]]:
    """Line numbers -> word id ranges: valid, without repeats, neighbours joined."""
    used: set[int] = set()
    out: list[tuple[int, int]] = []
    for s in raw:
        a, b = s.get("from_line"), s.get("to_line")
        if not isinstance(a, int) or not isinstance(b, int) or a > b:
            continue
        for n in range(max(1, a), min(len(ls), b) + 1):
            if n in used:
                continue
            used.add(n)
            first, last = ls[n - 1][0], ls[n - 1][-1]
            if out and out[-1][1] == first.id - 1 and n > 1 and ls[n - 2][-1].clip == first.clip:
                out[-1] = (out[-1][0], last.id)
            else:
                out.append((first.id, last.id))
    return out


def _speech(spans: list[tuple[int, int]], by_id: dict[int, Word]) -> float:
    return round(sum(by_id[b].end - by_id[a].start for a, b in spans if by_id[a].clip == by_id[b].clip), 1)


def find_topics(job: Job, r: Request) -> tuple[list[Topic], list[Topic]]:
    """Ask the AI. Saves the session and returns (topics to make now, other topics)."""
    old = load(job) if is_session(job) else Session(request=r)
    clips, words = job.load("clips.json", list[Clip]), job.load("transcript.json", Transcript).words
    ls = lines(words)
    if not ls:
        raise ValueError("No speech was found in this recording.")
    by_id, name = {w.id: w for w in words}, {c.id: Path(c.src).name for c in clips}
    rows, last = [], None
    for n, l in enumerate(ls, start=1):
        if len(clips) > 1 and l[0].clip != last:
            rows.append(f"--- recording {name[l[0].clip]} ---")
        last = l[0].clip
        rows.append(f"L{n} {clock(l[0].start)} ({l[-1].end - l[0].start:.0f}s) {' '.join(w.shown for w in l)}")
    made = [t for t in old.topics if t.job]
    data = _ask(job, _wishes(r, made) + "\nTranscript:\n" + "\n".join(rows))

    ids = [int(t.id[1:]) for t in old.topics]
    n = max(ids, default=0)

    def topics(raw: list[dict]) -> list[tuple[int, Topic]]:
        nonlocal n
        out = []
        for c in raw:
            spans = _spans(c.get("spans", []), ls)
            sec = _speech(spans, by_id)
            if sec < 4:
                continue
            n += 1
            k = c.get("wanted") or 0
            want = r.wants[k - 1] if 0 < k <= len(r.wants) else Want()
            named = k if want.topic.strip() else 0
            out.append((named, Topic(id=f"t{n}", title=str(c.get("title") or "Clip")[:60], about=str(c.get("about", ""))[:400],
                             why=str(c.get("why", ""))[:120], spans=spans, seconds=sec, target=want.seconds or r.seconds)))
        return out
    best, others = topics(data.get("clips", [])), topics(data.get("others", []))
    # What the creator named always comes first, wherever the AI put it; the rest fills up.
    first = {}
    for k, t in best + others:
        if k:
            first.setdefault(k, t.id)
    room = _limit(r) - len(first)
    now, later = [], []
    for k, t in best:
        if t.id not in first.values():
            room -= 1
        (now if t.id in first.values() or room >= 0 else later).append(t)
    now += [t for _, t in others if t.id in first.values()]
    later += [t for _, t in others if t.id not in first.values()][:6]
    for t in now:
        t.asked = True
    missing = [str(m)[:300] for m in data.get("missing", [])]
    if not missing and len(now) < _named(r):
        missing = [f"No clip came back for \"{w.topic.strip()}\". Try it again below, in other words."
                   for k, w in enumerate(r.wants, start=1) if w.topic.strip() and k not in first][:_named(r) - len(now)]
    job.save("session.json", Session(request=r, topics=made + now + later, summary=str(data.get("summary", ""))[:600],
                                     notes=missing[:MAX_CLIPS]))
    return now, later


# ---- the recording -------------------------------------------------------------------------
def prepare(job: Job, files: list[Path], r: Request, fixture: Path | None = None) -> None:
    """Read the recording(s) and transcribe them. The video itself isn't converted."""
    job.save("session.json", Session(request=r))
    job.set_status("processing", "ingest", "Reading the recording")
    clips = []
    for i, src in enumerate(files, start=1):
        info = ff.probe(src)
        kinds = {s.get("codec_type") for s in info.get("streams", [])}
        if not {"video", "audio"} <= kinds:
            raise ValueError(f"{src.name}: clips mode needs a video with sound.")
        w, h = ingest.display_size(info)
        flac = job.media_dir / f"c{i}.flac"
        # Audio time = file time, also when the sound starts late or has holes.
        ff.run(["-i", str(src), "-map", "0:a:0", "-ac", "1", "-ar", "16000", "-af", "aresample=async=1:first_pts=0",
                "-c:a", "flac", str(flac)])
        clips.append(Clip(id=f"c{i}", src=str(src.resolve()), role=Role.talk, width=w, height=h, has_audio=True,
                          duration=float(info["format"].get("duration") or 0), audio=flac.relative_to(job.dir).as_posix()))
    job.save("clips.json", clips)
    job.set_status("processing", "transcribe", "Transcribing speech (a few minutes for a long recording)")
    t = transcribe_long(job, clips, fixture=fixture)
    romanize_words(t.words, use_llm=bool(llm.available()))      # once here, not again for every clip
    job.save("transcript.json", t)


def _pieces(spans: list[tuple[int, int]], by_id: dict[int, Word]) -> list[tuple[str, float, float, list[Word]]]:
    """(recording, start, end, words) to cut out. Close stretches come out as one."""
    ps = [[by_id[a].clip, by_id[a].start, by_id[b].end, [by_id[i] for i in range(a, b + 1)]] for a, b in spans]
    gap = JOIN
    while True:
        out: list[list] = []
        for p in ps:
            q = out[-1] if out else None
            if q and q[0] == p[0] and 0 <= p[1] - q[2] <= gap:
                q[2], q[3] = p[2], q[3] + p[3]
            else:
                out.append([p[0], p[1], p[2], list(p[3])])
        mergeable = any(a[0] == b[0] and b[1] >= a[2] for a, b in zip(out, out[1:]))
        if len(out) <= MAX_PIECES or not mergeable:
            return [tuple(p) for p in out[:MAX_PIECES]]
        gap *= 1.6


def make_clip(session: Job, topic_id: str) -> Job:
    """Cut a topic out of the recording into a new job, ready for pipeline.process_ready()."""
    s = load(session)
    t = next((x for x in s.topics if x.id == topic_id), None)
    if t is None:
        raise KeyError(topic_id)
    sources = {c.id: c for c in session.load("clips.json", list[Clip])}
    words = session.load("transcript.json", Transcript)
    by_id = {w.id: w for w in words.words}
    child = Job.create(t.title)
    library.rename(child, t.title)
    b = s.request.brief
    child.save("brief.json", b.model_copy(update={
        "length": "target" if t.target else "tighten", "target_s": t.target or b.target_s,
        "prompt": f"This video is one topic cut from a longer recording: {t.title}. {t.about} Stay on this topic and make "
                  f"it work for someone who hasn't seen the rest.\n{b.prompt}".strip()[:2000]}))
    child.set_status("processing", "ingest", "Cutting this topic out of the recording", parent=session.id)
    try:
        new = []
        pieces = _pieces(t.spans, by_id)

        def cut(i: int, piece: tuple) -> tuple[Clip, float]:
            cid, start, end, _ = piece
            src = sources[cid]
            a, z = max(0.0, start - PAD), min(src.duration or end + PAD, end + PAD)
            dest = child.media_dir / f"c{i}.mp4"
            clip = ingest.proxy(Path(src.src), dest, Clip(
                id=f"c{i}", src=src.src, role=Role.talk, width=src.width, height=src.height, has_audio=True,
                note=f"{clock(a)} to {clock(z)} of the recording"), child, start=a, length=z - a)
            ingest.speech_audio(child, clip)
            return clip, a
        with ThreadPoolExecutor(4) as pool:
            done = list(pool.map(cut, range(1, len(pieces) + 1), pieces))
        clips = [c for c, _ in done]
        for (clip, a), (*_, ws) in zip(done, pieces):
            for w in ws:
                new.append(w.model_copy(update={"id": len(new), "clip": clip.id, "start": max(0.0, w.start - a),
                                                "end": min(clip.duration, w.end - a)}))
        child.save("clips.json", clips)
        child.save("transcript.json", Transcript(provider=words.provider, words=[w for w in new if w.end > w.start]))
    except Exception:
        shutil.rmtree(child.dir, ignore_errors=True)     # nothing usable in it; the topic can be tried again
        raise
    with session.lock:
        s = load(session)
        for x in s.topics:
            if x.id == topic_id:
                x.job, x.asked = child.id, False
        session.save("session.json", s)
    child.set_status("new")
    return child


def ask(session: Job, topic_id: str, on: bool = True) -> bool:
    """Mark a topic as waiting to be cut out (or not any more). False if nothing changed: it
    already waits, or its video exists."""
    with session.lock:
        s = load(session)
        t = next(x for x in s.topics if x.id == topic_id)
        if t.asked == on or (on and t.job and (session.dir.parent / t.job).is_dir()):
            return False
        t.asked = on
        session.save("session.json", s)
        return True


def waiting(session: Job) -> list[str]:
    return [t.id for t in load(session).topics if t.asked]


def ui(job: Job) -> dict:
    """What the session page shows."""
    s = load(job)
    words = {w.id: w for w in job.load("transcript.json", Transcript).words} if job.has("transcript.json") else {}
    clips = job.load("clips.json", list[Clip]) if job.has("clips.json") else []
    out = []
    for t in s.topics:
        child = None
        if t.job:
            try:
                j = Job.open(t.job)
                child = {"id": j.id, "status": j.status()}
            except FileNotFoundError:
                pass                      # deleted: it can be made again
        out.append({**t.model_dump(exclude={"spans", "job"}), "child": child, "waiting": t.asked and not child,
                    "times": [f"{clock(words[a].start)}–{clock(words[b].end)}" for a, b in t.spans if a in words and b in words],
                    "text": " ".join(words[i].shown for a, b in t.spans for i in range(a, b + 1) if i in words)[:600]})
    return {"topics": out, "summary": s.summary, "notes": s.notes, "request": s.request.model_dump(),
            "duration": round(sum(c.duration for c in clips)), "files": [Path(c.src).name for c in clips],
            "has_recording": bool(clips) and all(Path(c.src).exists() for c in clips)}
