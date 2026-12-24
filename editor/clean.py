"""Deterministic cleanup: fillers, retakes, false starts, cue words, and silence tightening.

Nothing here calls an LLM. Ambiguous retakes are only *flagged* (`Word.maybe`) so the
polish pass (or the user) can decide.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from rapidfuzz import fuzz

from editor.config import Section, read_list, settings
from editor.models import Clip, Range, Word

SENTENCE_END = re.compile(r"[.?!।]$")
# Phrases that signal "I'm redoing the previous line".
CUES = ["cut", "cut cut", "sorry", "ek baar phir", "phir se", "once again", "one more time"]
# Single-word cues that can also sit mid-sentence: "iska price, sorry, iska price ..."
SPLIT_CUES = {"sorry", "cut"}
MAYBE_MAX_WORDS = 10

# Speaking about the take itself: "cancel, wapas karenge", "phir se karte hain", "let me redo that".
# A phrase made up only of REDO_WORDS with at least one strong cue discards the attempt before it.
REDO_STRONG = {"cancel", "retake", "redo", "restart", "dobara", "dubara", "wapas", "vapas", "wapis", "vapis"}
REDO_VERBS = {"karenge", "karte", "karta", "karti", "karo", "karna", "karunga", "karungi", "lete", "leta",
              "lenge", "bolta", "bolti", "bolte", "hai", "hain", "hoon", "hun", "hu"}
REDO_WORDS = REDO_STRONG | REDO_VERBS | set(
    "phir fir se again sorry ok okay let lets me ill i do it this that yeh ye ek baar bar nahi no ruko wait "
    "cut take over start one more time once main mein abhi and toh to chalo oops galat ho gaya from the top".split())
REDO_MAX_WORDS = 8
RESTART_VERBS = (REDO_VERBS - {"hai", "hain", "hoon", "hun", "hu"}) | {"start", "shuru", "record", "bolunga", "bolungi"}
RESTART_LOOKAHEAD = 6
ATTEMPT_MAX_WORDS = 40
# Small talk right after a cue, before the new take: "sorry. It's ok."
CHATTER = set("its it is ok okay all right haan han accha achha theek thik hai chalo one sec second wait "
              "no problem fine".split())
STUTTER_GAP = 0.25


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


YOU_KNOW_BEFORE = {"if", "do", "did", "what", "when", "as", "that", "should", "how", "because"}
YOU_KNOW_AFTER = {"what", "how", "that", "who", "why", "where", "the", "about"}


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
            if seq == ["you", "know"] and (
                    (i and toks[i - 1] in YOU_KNOW_BEFORE) or (i + n < len(toks) and toks[i + n] in YOU_KNOW_AFTER)):
                continue  # "if you know what you're doing" is a real sentence
            if toks[i:i + n] == seq and all(words[j].clip == words[i].clip for j in range(i, i + n)):
                for j in range(i, i + n):
                    _cut(words[j], "filler")


def split_phrases(words: list[Word], pause: float) -> list[Phrase]:
    """Split the still-kept words into phrases at pauses, sentence ends and clip boundaries."""
    phrases: list[Phrase] = []
    cur: list[Word] = []
    prev: Word | None = None
    edges = redo_edges(words)
    for w in words:
        if w.cut:
            continue
        if cur and prev is not None and (
            w.clip != prev.clip or w.start - prev.end > pause or SENTENCE_END.search(prev.text.strip())
            or _cue_edge(prev, w) or w.id in edges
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


def redo_edges(words: list[Word]) -> set[int]:
    """Word ids where a phrase must start, so an unpunctuated "... clips cancel wapas karenge so
    ..." is still split around the cue. Needs two strong cues in a row: one alone ("order
    cancel karo") is normal speech."""
    ws = [w for w in words if not w.cut and norm(w.text)]
    toks = [norm(w.text) for w in ws]
    strong = [t in REDO_STRONG or (t in ("phir", "fir") and toks[i + 1:i + 2] == ["se"])
              for i, t in enumerate(toks)]
    out: set[int] = set()
    i = 0
    while i < len(ws):
        if not strong[i]:
            i += 1
            continue
        j = last = i
        while j + 1 < len(ws) and toks[j + 1] in REDO_WORDS and ws[j + 1].clip == ws[i].clip and j - i < REDO_MAX_WORDS:
            j += 1
            if strong[j]:
                last = j
        if last > i:
            end = last + (1 if toks[last] in ("phir", "fir") else 0)
            while end + 1 < len(ws) and toks[end + 1] in REDO_VERBS:
                end += 1
            out.add(ws[i].id)
            if end + 1 < len(ws):
                out.add(ws[end + 1].id)
            i = end + 1
        else:
            i += 1
    return out


def is_redo(p: Phrase) -> bool:
    """The whole phrase is about redoing the take."""
    t = p.tokens
    if not t or len(t) > REDO_MAX_WORDS or any(x not in REDO_WORDS for x in t):
        return False
    return any(x in REDO_STRONG for x in t) or any(
        a in ("phir", "fir") and b == "se" for a, b in zip(t, t[1:]))


def discard_attempt(phrases: list[Phrase], i: int, threshold: float) -> bool:
    """Cut the attempt that the redo cue at phrases[i] cancels. If the new take restarts from a
    few phrases further back, everything from there on goes. False if it's too long to be sure."""
    clip = phrases[i].words[0].clip
    before = []
    for k in range(i - 1, max(-1, i - 5), -1):
        if phrases[k].words[0].clip != clip:
            break
        if not all(w.cut for w in phrases[k].words):
            before.append(k)
    if not before:
        return True
    first = before[0]
    if i + 1 < len(phrases):
        for k in before[1:]:
            if retake_score(phrases[k], phrases[i + 1]) >= threshold:
                first = k
    doomed = [w for k in range(first, i) for w in phrases[k].words]
    if len(doomed) > ATTEMPT_MAX_WORDS:
        return False
    for w in doomed:
        _cut(w, "retake")
    return True


def mark_stutters(words: list[Word]) -> None:
    """"especially ... especially": the same word said again after a hesitation. Hindi doubling
    ("alag alag", "jaldi jaldi") is spoken without a gap and stays."""
    kept = [w for w in words if not w.cut and norm(w.text)]
    for a, b in zip(kept, kept[1:]):
        if a.clip == b.clip and norm(a.text) == norm(b.text) and len(norm(a.text)) >= 3 \
                and b.start - a.end >= STUTTER_GAP:
            _cut(a, "false_start")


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


def says_restart(p: Phrase) -> bool:
    """The phrase contains "dobara start karte hain", "wapis bolta hoon", "let me start again"...
    Also normal speech ("phone ko dobara start karo"), so only trusted between two similar takes."""
    t = p.tokens
    for i, x in enumerate(t):
        if x in REDO_STRONG or (x in ("phir", "fir") and t[i + 1:i + 2] == ["se"]):
            if any(y in RESTART_VERBS for y in t[i + 1:i + 4]):
                return True
        if x == "start" and t[i + 1:i + 2] and t[i + 1] in ("again", "over"):
            return True
    return False


def cut_restart_talk(phrases: list[Phrase], i: int, threshold: float) -> bool:
    """phrases[i] is said again after the speaker announced a restart: the first try and all the
    talk up to the new take go."""
    clip = phrases[i].words[0].clip
    cue = False
    for k in range(i + 1, min(len(phrases), i + 1 + RESTART_LOOKAHEAD)):
        if phrases[k].words[0].clip != clip:
            return False
        if cue and len(phrases[i].tokens) >= 4 and retake_score(phrases[i], phrases[k]) >= threshold:
            doomed = [w for q in phrases[i:k] for w in q.words]
            if len(doomed) > ATTEMPT_MAX_WORDS:
                return False
            for w in doomed:
                _cut(w, "retake")
            return True
        cue = cue or says_restart(phrases[k])
    return False


def mark_retakes(words: list[Word]) -> None:
    c = settings().clean
    phrases = split_phrases(words, c.phrase_pause)
    threshold, lookahead = c.retake_similarity, c.retake_lookahead
    maybe_floor = threshold - 15

    for i, p in enumerate(phrases):
        if i and (all(w.cut and w.reason == "cue" for w in phrases[i - 1].words)
                  and len(p.tokens) <= 4 and all(t in CHATTER for t in p.tokens)):
            for w in p.words:
                _cut(w, "cue")
            continue
        if is_redo(p):
            if discard_attempt(phrases, i, threshold):
                for w in p.words:
                    _cut(w, "cue")
            else:
                for w in p.words:
                    w.maybe = "cue"
            continue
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
        if cut_restart_talk(phrases, i, threshold):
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
        # An abandoned attempt starts like its retake. Sharing only an ending ("X kaise karni hai
        # ... Y kaise karni hai") is two different points.
        same_start = any(q.tokens and fuzz.ratio(p.tokens[0], q.tokens[0]) >= 80
                         for q in phrases[i + 1:i + 1 + lookahead]) if p.tokens else False
        if best >= maybe_floor and same_start and len(p.tokens) <= MAYBE_MAX_WORDS:
            # Long phrases are never offered to the LLM as a whole: too much real content at stake.
            for w in p.words:
                w.maybe = "retake"


def _cut(w: Word, reason: str) -> None:
    if not w.cut:
        w.cut, w.reason = True, reason


def clean(words: list[Word]) -> list[Word]:
    """Apply all deterministic rules in place and return the words."""
    mark_fillers(words, [f.lower() for f in read_list(settings().paths.fillers)])
    mark_stutters(words)
    mark_retakes(words)
    return words


def kept_ranges(words: list[Word], clips: list[Clip], loud: dict | None = None,
                pace: str = "normal") -> list[Range]:
    """Turn kept words into source ranges, tightening long pauses and removing cut words.
    With `loud` (loudness per clip) cuts next to removed words land on the quietest instant, and
    silences the word timings don't show are tightened too."""
    c = settings().clean
    c = Section({**c, **c.get("pace", {}).get(pace, {})})   # how much of the pauses stays
    loud = loud or {}
    durations = {cl.id: cl.duration for cl in clips}
    ranges: list[Range] = []
    run: list[Word] = []
    before: Word | None = None      # removed word right before the run, if any

    def flush(after: Word | None = None):
        if not run:
            return
        first, last = run[0], run[-1]
        lv = loud.get(first.clip)
        start = max(0.0, first.start - c.pad)
        end = min(durations.get(first.clip, last.end + c.pad), last.end + c.pad)
        if lv and before is not None and before.clip == first.clip and first.start - before.end < 0.6:
            start = max(0.0, lv.quietest(max(before.start, first.start - 0.2), first.start + 0.05, first.start - 0.05))
        if lv and after is not None and after.clip == last.clip and after.start - last.end < 0.6:
            end = lv.quietest(max(last.start + 0.05, last.end - 0.15), min(end, after.start + c.pad),
                              min(last.end, after.start))
        for s, e in _without_silences(start, end, lv, c):
            if ranges and ranges[-1].clip == first.clip and s <= ranges[-1].end:
                ranges[-1].end = max(ranges[-1].end, e)
            else:
                ranges.append(Range(clip=first.clip, start=s, end=e))
        run.clear()

    prev: Word | None = None
    removed: Word | None = None
    for w in words:
        if w.cut:
            if run and removed is None:
                flush(after=w)
            removed = w
            continue
        if run and prev is not None and (w.clip != prev.clip or w.start - prev.end > c.max_gap):
            flush()
        if not run:
            before = removed
        run.append(w)
        prev, removed = w, None
    flush()
    return [r for r in ranges if r.duration > 0.05]


def _without_silences(start: float, end: float, lv, c) -> list[tuple[float, float]]:
    """Split [start, end] at silences longer than max_gap, keeping `pad` of quiet on each side."""
    out, cur = [], start
    for a, b in (lv.silences if lv else []):
        a, b = max(a, start), min(b, end)
        if b - a <= max(c.max_gap, 2 * c.pad + 0.05):
            continue
        if a + c.pad > cur:
            out.append((cur, a + c.pad))
        cur = b - c.pad
    out.append((cur, end))
    return [(s, e) for s, e in out if e - s > 0.05]
