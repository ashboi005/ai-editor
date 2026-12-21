"""Deterministic cleanup: fillers, retakes, false starts, cue words, and silence tightening.

Nothing here calls an LLM. Ambiguous retakes are only *flagged* (`Word.maybe`) so the
polish pass (or the user) can decide.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from rapidfuzz import fuzz

from editor.config import read_list, settings
from editor.models import Clip, Range, Word

SENTENCE_END = re.compile(r"[.?!।]$")
# Phrases that signal "I'm redoing the previous line".
CUES = ["cut", "cut cut", "sorry", "ek baar phir", "phir se", "once again", "one more time"]
# Single-word cues that can also sit mid-sentence: "iska price, sorry, iska price ..."
SPLIT_CUES = {"sorry", "cut"}
MAYBE_MAX_WORDS = 10


def norm(text: str) -> str:
    """Lowercase and strip punctuation, keeping letters of any script (Devanagari included)."""
    return re.sub(r"[^\w\s]", "", text.lower()).strip()


@dataclass
class Phrase:
    words: list[Word]

    @property
    def tokens(self) -> list[str]:
        return [t for t in (norm(w.text) for w in self.words) if t]

    @property
    def text(self) -> str:
        return " ".join(self.tokens)


def mark_fillers(words: list[Word], fillers: list[str]) -> None:
    singles = {f for f in fillers if " " not in f}
    multis = [f.split() for f in fillers if " " in f]
    toks = [norm(w.text) for w in words]
    for i, t in enumerate(toks):
        if t in singles:
            _cut(words[i], "filler")
    for seq in multis:
        n = len(seq)
        for i in range(len(toks) - n + 1):
            if toks[i:i + n] == seq and all(words[j].clip == words[i].clip for j in range(i, i + n)):
                for j in range(i, i + n):
                    _cut(words[j], "filler")


def split_phrases(words: list[Word], pause: float) -> list[Phrase]:
    """Split the still-kept words into phrases at pauses, sentence ends and clip boundaries."""
    phrases: list[Phrase] = []
    cur: list[Word] = []
    prev: Word | None = None
    for w in words:
        if w.cut:
            continue
        if cur and prev is not None and (
            w.clip != prev.clip or w.start - prev.end > pause or SENTENCE_END.search(prev.text.strip())
            or _cue_edge(prev, w)
        ):
            phrases.append(Phrase(cur))
            cur = []
        cur.append(w)
        prev = w
    if cur:
        phrases.append(Phrase(cur))
    return phrases


def _marked(w: Word) -> bool:
    return bool(re.search(r"[,.;:!?।-]$", w.text.strip()))


def _cue_edge(prev: Word, w: Word) -> bool:
    """Split around a mid-sentence cue word set off by punctuation or a short pause."""
    if norm(w.text) in SPLIT_CUES and (_marked(prev) or w.start - prev.end > 0.25 or _marked(w)):
        return True
    if norm(prev.text) in SPLIT_CUES and (_marked(prev) or w.start - prev.end > 0.25):
        return True
    return False


def cue_kind(p: Phrase) -> tuple[str | None, int]:
    """('only' | 'end' | 'start' | None, number of cue tokens)."""
    text, n = p.text, len(p.tokens)
    for c in sorted(CUES, key=len, reverse=True):
        k = len(c.split())
        if text == c:
            return "only", k
        if n <= 6 and text.endswith(" " + c):
            return "end", k
        if text.startswith(c + " "):
            return "start", k
    return None, 0


def tail_restart(a: Phrase, b: Phrase, threshold: float) -> int:
    """Number of trailing words of `a` that are restarted at the beginning of `b` (0 if none).
    Catches '...baat karenge yeh naya phone | yeh naya phone bahut fast hai'."""
    ta, tb = a.tokens, b.tokens
    for n in range(min(len(ta) - 1, len(tb), 8), 1, -1):
        if fuzz.ratio(" ".join(ta[-n:]), " ".join(tb[:n])) >= threshold:
            return n
    return 0


def retake_score(a: Phrase, b: Phrase) -> float:
    """How strongly phrase `a` looks like an abandoned attempt at phrase `b` (0-100)."""
    ta, tb = a.tokens, b.tokens
    if len(ta) < 2 or not tb:
        return 0.0
    # Same opening: compare a against the same number of words at the start of b.
    head = " ".join(tb[:len(ta)])
    prefix = fuzz.ratio(a.text, head)
    whole = fuzz.ratio(a.text, b.text)
    # A prefix match only counts if the first words really agree (avoids "aur phir" noise).
    opening_agrees = ta[0] == tb[0] or fuzz.ratio(ta[0], tb[0]) >= 80
    return max(whole, prefix if opening_agrees else 0.0)


def mark_retakes(words: list[Word]) -> None:
    c = settings().clean
    phrases = split_phrases(words, c.phrase_pause)
    threshold, lookahead = c.retake_similarity, c.retake_lookahead
    maybe_floor = threshold - 15

    for i, p in enumerate(phrases):
        kind, k = cue_kind(p)
        spoken = [w for w in p.words if norm(w.text)]
        if kind == "only":
            # "sorry" on its own: drop it and the part before it that gets redone.
            prev = phrases[i - 1] if i > 0 else None
            nxt = phrases[i + 1] if i + 1 < len(phrases) else None
            n = tail_restart(prev, nxt, max(threshold, 85)) if prev and nxt else 0
            if n:
                # "... iska price, sorry, iska price around" -> only the restarted words go.
                for w in [w for w in prev.words if norm(w.text)][-n:]:
                    _cut(w, "retake")
            elif prev and len(prev.tokens) <= 8:
                for w in prev.words:
                    _cut(w, "retake")
            elif prev:
                # Long line before it and no clear restart: could be a real "sorry".
                for w in p.words:
                    w.maybe = "cue"
                continue
            for w in p.words:
                _cut(w, "cue")
            continue
        if kind == "end":
            # "subscribe karna mat sorry": the whole attempt plus the cue goes.
            for w in p.words:
                _cut(w, "cue")
            continue
        if kind == "start":
            # "sorry, yeh naya phone...": drop the cue words and the previous line.
            for w in spoken[:k]:
                _cut(w, "cue")
            if i > 0:
                for w in phrases[i - 1].words:
                    _cut(w, "retake")
        if all(w.cut for w in p.words):
            continue
        best = 0.0
        for nxt in phrases[i + 1:i + 1 + lookahead]:
            best = max(best, retake_score(p, nxt))
        if best >= threshold:
            reason = "false_start" if len(p.tokens) <= c.false_start_max_words else "retake"
            for w in p.words:
                _cut(w, reason)
            continue
        if i + 1 < len(phrases):
            n = tail_restart(p, phrases[i + 1], threshold + 10)
            if n:
                tail = [w for w in p.words if norm(w.text)][-n:]
                for w in tail:
                    _cut(w, "false_start")
                continue
        if best >= maybe_floor and len(p.tokens) <= MAYBE_MAX_WORDS:
            # Long phrases are never offered to the LLM as a whole: too much real content at stake.
            for w in p.words:
                w.maybe = "retake"


def _cut(w: Word, reason: str) -> None:
    if not w.cut:
        w.cut, w.reason = True, reason


def clean(words: list[Word]) -> list[Word]:
    """Apply all deterministic rules in place and return the words."""
    mark_fillers(words, [f.lower() for f in read_list(settings().paths.fillers)])
    mark_retakes(words)
    return words


def kept_ranges(words: list[Word], clips: list[Clip]) -> list[Range]:
    """Turn kept words into source ranges, tightening long pauses and removing cut words."""
    c = settings().clean
    durations = {cl.id: cl.duration for cl in clips}
    ranges: list[Range] = []
    run: list[Word] = []

    def flush():
        if not run:
            return
        start = max(0.0, run[0].start - c.pad)
        end = min(durations.get(run[0].clip, run[-1].end + c.pad), run[-1].end + c.pad)
        if ranges and ranges[-1].clip == run[0].clip and start <= ranges[-1].end:
            ranges[-1].end = max(ranges[-1].end, end)
        else:
            ranges.append(Range(clip=run[0].clip, start=start, end=end))
        run.clear()

    prev: Word | None = None
    cut_between = False
    for w in words:
        if w.cut:
            cut_between = True
            continue
        if run and prev is not None and (
            w.clip != prev.clip or cut_between or w.start - prev.end > c.max_gap
        ):
            flush()
        run.append(w)
        prev, cut_between = w, False
    flush()
    return [r for r in ranges if r.duration > 0.05]
