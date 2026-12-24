"""AI director: reads the brief and the whole recording first, and decides what stays.

It only answers with word ids. Exact cut points, timings and captions stay with the rules, and
every cut it makes keeps its reason so the user can see it and bring the words back.
"""

from __future__ import annotations

import logging

from editor import agy, llm
from editor.brief import PACE_TEXT, Brief
from editor.clean import kept_ranges, split_phrases
from editor.config import settings
from editor.job import Job
from editor.models import Clip, Word
from editor.timeline import total

log = logging.getLogger(__name__)

SPAN = {"type": "object", "properties": {"from_word": {"type": "integer"}, "to_word": {"type": "integer"}},
        "required": ["from_word", "to_word"], "additionalProperties": False}
KINDS = ["retake", "asked", "repeat", "off_topic", "weak"]
SCHEMA = {
    "type": "object",
    "properties": {
        "cuts": {"type": "array", "items": {
            "type": "object",
            "properties": {**SPAN["properties"], "kind": {"type": "string", "enum": KINDS}, "why": {"type": "string"}},
            "required": ["from_word", "to_word", "kind", "why"], "additionalProperties": False}},
        "restore": {"type": "array", "items": SPAN},
        "misheard": {"type": "array", "items": {
            "type": "object", "properties": {"id": {"type": "integer"}, "right": {"type": "string"}},
            "required": ["id", "right"], "additionalProperties": False}},
        "topic": {"type": "string"},
        "summary": {"type": "string"},
    },
    "required": ["cuts", "restore", "misheard", "topic", "summary"],
    "additionalProperties": False,
}

SYSTEM = """You are the director of a short vertical video (YouTube Shorts / Reels) by a Hinglish tech, gaming and movie creator. You see everything they recorded, before any editing. Decide what stays, following their brief. Software makes the exact cuts, captions and pictures afterwards.

Input: the brief, the length now, and the recording as lines. Each line starts with its number, length in seconds and state, then every word as id:word. Words in [brackets] were already removed by simple rules (fillers, retakes).

Return:
- cuts: stretches of words to remove. from_word..to_word inclusive, kind, and why (max 10 words, plain English, shown to the creator).
  kinds: retake = an abandoned or worse attempt of a line that is said again, and any talk about recording ("dobara start karte hain", "ruko", "nahi ek kaam karo") | asked = the brief asks to leave this out | repeat = the same point made again in other words | off_topic = a detour away from the subject | weak = slow, vague or low-value next to the rest.
- restore: stretches the rules removed by mistake, e.g. the only complete take of a line. Empty if none.
- misheard: words the transcriber clearly got wrong, with what was really said, for the captions. Mostly names and tech terms written as similar-sounding nonsense: "Ojima" -> "Kojima" in a talk about games, "alvarde" -> "hell bade" after "tutorial". One entry per word id, Roman letters only, text for THAT id only. Only when sound and context leave no doubt; never improve grammar or change a number.
- topic: one sentence on what the video is about, with the correct spelling of the main names in it.
- summary: one or two sentences for the creator on what you kept and what you removed.

Rules for cutting:
- Retakes: keep the last complete take and cut the earlier ones, unless the brief names another take. A take that is cut goes completely, with its lead-in.
- Cut whole sentences or clauses. Read the result in order: every remaining sentence must be complete, each "aur", "but", "toh", "isliye" must still connect to what's before it, and nothing may refer to something you cut ("uske andar" needs its subject).
- Keep the strongest opening, the main point, the payoff and a proper ending. Never cut an explanation in half.
- The order can't change.
- Follow the length instruction exactly. When it says to keep everything, cut only retakes and what the brief asks to leave out."""


def _line_rows(words: list[Word]) -> str:
    state = {w.id: w for w in words}
    rows = []
    for n, ph in enumerate(split_phrases([w.model_copy(update={"cut": False}) for w in words], 0.6), start=1):
        ws = [state[w.id] for w in ph.words]
        gone = sum(w.cut for w in ws)
        how = "kept" if not gone else "removed" if gone == len(ws) else "partly removed"
        body = " ".join(f"[{w.id}:{w.shown}]" if w.cut else f"{w.id}:{w.shown}" for w in ws)
        rows.append(f"L{n} {ws[0].clip} {ws[-1].end - ws[0].start:.1f}s {how} | {body}")
    return "\n".join(rows)


def bounds(b: Brief, now: float) -> tuple[float, float]:
    """Shortest and longest acceptable result for a recording that is `now` seconds after cleanup."""
    if b.length == "target" and now > b.target_s * 1.05:
        return b.target_s * 0.8, b.target_s * 1.05
    if b.length == "keep":
        return 0.0, float("inf")
    return now * 0.5, float("inf")


def _length_rule(b: Brief, now: float) -> str:
    if b.length == "target" and now > b.target_s * 1.05:
        return (f"The finished video must be about {b.target_s} s: between {b.target_s * 0.85:.0f} and {b.target_s:.0f} s. "
                f"It is {now:.0f} s now, so about {now - b.target_s * 0.95:.0f} s of speech has to go. Add up the seconds of the "
                "lines you cut. Keep the parts that make the best video on its own.")
    if b.length == "keep":
        return "Keep everything they say. Cut only retakes (and what the brief asks to leave out)."
    return ("Tighten it: remove rambling, repetition and weak detours, keep every real point. Typically 10-35% goes. "
            "Don't cut good content just to be shorter.")


def _ask(job: Job, context: str) -> tuple[dict, str]:
    c = settings().get("director") or {}
    if c.get("use_agy", True) and agy.exe():
        try:
            return agy.ask("Read instructions.md, then context.md, both in the current folder. "
                           "Answer with the JSON object described in instructions.md.",
                           SYSTEM, context, SCHEMA, job.dir / "review" / "director",
                           model=c.get("agy_model", "gemini-helium-high"), timeout=int(c.get("agy_timeout", 240)))
        except llm.LLMUnavailable as e:
            log.warning("Antigravity director failed, using the API models: %s", e)
    return llm.complete_json(SYSTEM, context, SCHEMA, "director")


def _apply(words: list[Word], data: dict, b: Brief) -> None:
    pos = {w.id: i for i, w in enumerate(words)}

    def span(o: dict) -> list[Word]:
        a, z = pos.get(o.get("from_word")), pos.get(o.get("to_word"))
        return [] if a is None or z is None or a > z else words[a:z + 1]
    for o in data.get("restore", []):
        for w in span(o):
            if w.cut and w.reason != "filler":
                w.cut, w.reason, w.why = False, None, None
    for o in data.get("cuts", []):
        if b.length == "keep" and o.get("kind") not in ("retake", "asked"):
            continue
        for w in span(o):
            if not w.cut:
                w.cut, w.reason, w.why = True, "director", str(o.get("why") or o.get("kind") or "")[:100]
            w.maybe = None


def direct(job: Job, clips: list[Clip], words: list[Word], b: Brief, loud: dict) -> dict:
    """Cut `words` (in place) to the brief. Returns {topic, summary, misheard, provider, seconds}.
    Raises LLMUnavailable if no model answered."""
    def seconds() -> float:
        return total(kept_ranges(words, clips, loud, b.pace))

    def state() -> list[tuple]:
        return [(w.cut, w.reason, w.why, w.maybe) for w in words]

    def back(s: list[tuple]) -> None:
        for w, (cut, reason, why, maybe) in zip(words, s):
            w.cut, w.reason, w.why, w.maybe = cut, reason, why, maybe
    start, now = state(), seconds()
    low, high = bounds(b, now)

    def context(extra: str = "") -> str:
        return (f"Brief\n- Length: {_length_rule(b, now)}\n- Pace: {PACE_TEXT[b.pace]}\n"
                f"- In their own words: {b.prompt.strip() or '(nothing extra)'}\n\n{extra}"
                f"Length now: {seconds():.0f} s\n\nRecording:\n{_line_rows(words)}")
    data, provider = _ask(job, context())
    _apply(words, data, b)
    got = seconds()
    if not low <= got <= high:
        # Its adding-up was off: tell it the measured length and let it correct itself once.
        log.info("Director's cut is %.0f s, wanted %.0f-%.0f s; asking once more", got, low, high)
        first = state()
        ask = (f"cut about {got - high * 0.95:.0f} s more" if got > high else
               f"bring back about {low * 1.1 - got:.0f} s of the best removed lines with restore")
        try:
            more, _ = _ask(job, context(f"Your first cut is already applied below. It came out at {got:.0f} s instead of "
                                        f"{low:.0f}-{high:.0f} s: {ask}. Return only the changes; lines you removed "
                                        "are in [brackets].\n\n"))
            _apply(words, {**more, "restore": more.get("restore", [])}, b)
            if _off(seconds(), low, high) > _off(got, low, high):
                back(first)
            else:
                data["summary"] = more.get("summary") or data["summary"]
        except llm.LLMUnavailable as e:
            log.warning("Director's second pass skipped: %s", e)
    got = seconds()
    if got < min(4.0, now * 0.5) or got < low * 0.5:
        log.warning("Director cut far too much (%.0f of %.0f s left); keeping the uncut version", got, now)
        back(start)
        data["summary"] = "The AI's cut removed too much, so nothing was cut to length. Ask AI can shorten it."
    ids = {w.id for w in words}
    return {"topic": str(data.get("topic", ""))[:400], "summary": str(data.get("summary", ""))[:600], "provider": provider,
            "misheard": {m["id"]: str(m["right"]).strip() for m in data.get("misheard", [])
                         if m.get("id") in ids and str(m.get("right", "")).strip()},
            "seconds": round(seconds(), 1), "seconds_before": round(now, 1)}


def _off(s: float, low: float, high: float) -> float:
    return max(low - s, s - high, 0.0)
