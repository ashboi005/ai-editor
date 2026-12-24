"""LLM pass #1: Roman-Hinglish display text, term casing, and decisions on ambiguous cuts.

The LLM only ever returns word ids and replacement text. It cannot change timings,
add words or reorder anything, so a bad answer can at worst produce a wrong caption.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

from rapidfuzz import fuzz

from editor import agy, llm
from editor.clean import norm
from editor.config import read_list, settings
from editor.models import Word
from editor.roman import romanize

log = logging.getLogger(__name__)

SCHEMA = {
    "type": "object",
    "properties": {
        "display": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"id": {"type": "integer"}, "text": {"type": "string"}},
                "required": ["id", "text"],
                "additionalProperties": False,
            },
        },
        "cut": {"type": "array", "items": {"type": "integer"}},
        "restore": {"type": "array", "items": {"type": "integer"}},
        "keep_together": {"type": "array", "items": {"type": "array", "items": {"type": "integer"}}},
    },
    "required": ["display", "cut", "restore", "keep_together"],
    "additionalProperties": False,
}

SYSTEM = """You clean word-level transcripts of short Hinglish (Hindi + English) tech and gaming videos for burned-in captions.

Each input line is: id<TAB>word<TAB>flag. Flags: KEEP, CUT:<reason> (already removed by rules), MAYBE:retake (you decide).

Return JSON with:
- display: ONLY words whose caption text should change. Rules:
  * Hindi words are already in Roman letters. Only fix ones spelled unlike how Indian creators type them: "yeh", "kaafi", "hai", "nahi", "bahut", "accha".
  * Fix casing/spelling of brands, products, games and tech terms (use the glossary). Example: "rtx" -> "RTX", "ps five" -> "PS" "5".
  * Roman letters only, never Devanagari. Keep punctuation minimal. Never translate Hindi to English.
  * Fix misheard words. The transcriber writes unfamiliar names and Hinglish as similar-sounding nonsense. Read the whole transcript first to learn the topic, then look for words that make no sense there and write what was really said: "Kojima" heard as "Ojima" in a talk about games, "hell bade" heard as "alvarde" after "tutorial". Only when the sound is close and the context leaves no doubt; otherwise leave it.
  * Never change WHAT was said, only how it is written: no better grammar, no synonyms, numbers stay the same number ("six" -> "6", never "5").
  * One output text per input word id, describing THAT id only. Never shift text to neighbouring ids.
    If one id holds several merged words ("Aajhumbate"), put all of them in that one id: "aaj hum baat".
    If a term spans ids ("ps", "five"), give each id its own part ("PS", "5").
- cut: ids to remove. ONLY (a) MAYBE:retake / MAYBE:cue words that are an abandoned attempt of a later line or talk about redoing the take, and (b) pure filler uses of "matlab", "toh", "basically", "like", "na", "haan", "so", "actually", "yaar" (only when they add nothing). Never cut a word because it looks misspelled or garbled - it is real speech the transcriber misheard: fix its display text instead (e.g. "Humbet" -> "hum baat", "ISCA" -> "iska").
- restore: ids flagged CUT that clearly should stay (rare; only for obvious rule mistakes).
- keep_together: groups of consecutive ids that form one term and must stay on the same caption (e.g. ["GTA","6"], ["Steam","Deck"]).

Be conservative: when unsure, do not cut. Return empty arrays when nothing applies."""


LLM_FILLERS = {"matlab", "toh", "to", "basically", "like", "na", "haan", "han", "so", "actually",
               "yaar", "yar", "achha", "accha", "acha", "ok", "okay", "right", "uh", "um", "hmm"}


def _flag(w: Word) -> str:
    if w.cut:
        return f"CUT:{w.reason}"
    if w.maybe:
        return f"MAYBE:{w.maybe}"
    return "KEEP"


def _ask(user: str, workdir: Path | None) -> tuple[dict, str]:
    c = settings().get("caption_ai") or {}
    if workdir is not None and c.get("use_agy", True) and agy.exe():
        try:
            return agy.ask("Read instructions.md, then context.md, both in the current folder. "
                           "Answer with the JSON object described in instructions.md.", SYSTEM, user, SCHEMA, workdir,
                           model=c.get("agy_model", "gemini-helium-low"), timeout=int(c.get("agy_timeout", 120)))
        except llm.LLMUnavailable as e:
            log.warning("Antigravity caption pass failed, using the API models: %s", e)
    return llm.complete_json(SYSTEM, user, SCHEMA, "transcript_polish")


def known_names(words: list[Word], names: dict[str, str]) -> None:
    """Names the user confirmed once are always written right ({misheard: right})."""
    for w in words:
        heard = norm(romanize(w.text))
        if heard in names:
            w.display = names[heard]


def polish(words: list[Word], workdir: Path | None = None, topic: str = "",
           misheard: dict[int, str] | None = None, names: dict[str, str] | None = None) -> tuple[list[list[int]], str]:
    """Apply LLM suggestions in place. Returns (keep_together groups, provider used).
    topic and misheard ({word id: what was really said}) come from the director."""
    glossary = read_list(settings().paths.glossary) + sorted(set((names or {}).values()))
    fixes = aligned_displays(words, [{"id": i, "text": t} for i, t in (misheard or {}).items()])
    lines = "\n".join(f"{w.id}\t{w.text}\t{_flag(w)}" for w in words)
    raw = {w.id: w.text for w in words}
    already = "\n".join(f"{i}\t{raw[i]} -> {t}" for i, t in fixes.items())
    user = (f"Glossary: {', '.join(glossary)}\n\n" + (f"Topic: {topic}\n\n" if topic else "")
            + (f"Misheard words already corrected (don't repeat these ids; use them as context):\n{already}\n\n" if fixes else "")
            + f"Transcript:\n{lines}")
    try:
        data, provider = _ask(user, workdir)
        apply(words, data)
    finally:   # the director's corrections stand even if this pass fails, and win over it
        for w in words:
            w.display = fixes.get(w.id, w.display)
        known_names(words, names or {})
    return _valid_groups(data.get("keep_together", []), words), provider


def _sim(a: str, b: str) -> float:
    a, b = norm(a).replace(" ", ""), norm(b).replace(" ", "")
    return fuzz.ratio(a, b) if a and b else 0.0


NUMBER_WORDS = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
                "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "fifteen": 15, "twenty": 20,
                "ek": 1, "do": 2, "teen": 3, "char": 4, "chaar": 4, "paanch": 5, "panch": 5, "chhe": 6,
                "saat": 7, "aath": 8, "nau": 9, "das": 10}


def _numbers(text: str) -> set[int]:
    t = norm(text)
    out = {int(n) for n in re.findall(r"\d+", t)}
    out |= {NUMBER_WORDS[w] for w in t.split() if w in NUMBER_WORDS}
    return out


def changes_number(own: str, new: str) -> bool:
    """True if a caption fix turns one number into a different one ("six" -> "5")."""
    a, b = _numbers(own), _numbers(new)
    return bool(a and b and a != b)


def aligned_displays(words: list[Word], items: list[dict]) -> dict[int, str]:
    """Keep only caption changes that belong to their own word. An LLM sometimes shifts text
    onto neighbouring ids (one fix spread over the next words), which would put every later
    caption under the wrong word. Text that matches a neighbour better than its own word is
    dropped; if many are dropped the whole response is treated as misaligned."""
    idx = {w.id: i for i, w in enumerate(words)}
    out, rejected = {}, 0
    for item in items:
        wid, text = item.get("id"), str(item.get("text", "")).strip()
        if wid not in idx or not text:
            continue
        i = idx[wid]
        # Compared by sound: Hindi script (captions-only mode) goes through its Roman spelling.
        own, new = romanize(words[i].text), romanize(text)
        if changes_number(own, new):
            rejected += 1
            continue
        if not re.search(r"[A-Za-z0-9]", own):
            out[wid] = text  # another script: can't be compared by spelling
            continue
        s_own = max(_sim(own, new), fuzz.partial_ratio(norm(new), norm(own)) if len(norm(new)) >= 3 else 0)
        s_near = max((_sim(romanize(words[j].text), new) for j in range(max(0, i - 3), min(len(words), i + 4))
                      if j != i), default=0.0)
        if s_near > s_own + 15 and s_own < 60:
            rejected += 1
            continue
        out[wid] = text
    if items and rejected >= max(2, len(items) // 4):
        log.warning("Polish captions look misaligned (%d of %d rejected); ignoring them", rejected, len(items))
        return {}
    return out


def apply(words: list[Word], data: dict) -> None:
    by_id = {w.id: w for w in words}
    for wid, text in aligned_displays(words, data.get("display", [])).items():
        by_id[wid].display = text
    for wid in data.get("cut", []):
        w = by_id.get(wid)
        # The LLM may only cut flagged retakes and known fillers; anything else is real speech.
        if w and not w.cut and (w.maybe or norm(w.text) in LLM_FILLERS):
            w.cut, w.reason = True, "llm"
    for wid in data.get("restore", []):
        w = by_id.get(wid)
        if w and w.cut and w.reason not in ("manual", "director"):
            w.cut, w.reason = False, None
    for w in words:
        w.maybe = None


def _valid_groups(groups: list[list[int]], words: list[Word]) -> list[list[int]]:
    ids = {w.id for w in words}
    out = []
    for g in groups:
        g = sorted(set(i for i in g if i in ids))
        if len(g) >= 2 and g[-1] - g[0] == len(g) - 1 and len(g) <= 4:
            out.append(g)
    return out
