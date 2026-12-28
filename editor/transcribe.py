"""Transcription: Deepgram (primary) or Groq Whisper (fallback), normalized to one word list.

Each talk clip is transcribed separately; word timestamps stay relative to their own clip.
Words get global ids in clip order, so later stages see one continuous speech track.
"""

from __future__ import annotations

import logging

import json
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import numpy as np

from editor import ff, loudness
from editor.config import read_list, secret, settings
from editor.job import Job
from editor.models import Clip, Role, Transcript, Word
from editor.roman import romanize


log = logging.getLogger(__name__)


class TranscribeError(RuntimeError):
    pass


def _listen(audio: Path, params: list[tuple[str, str]]) -> list[dict]:
    key = secret("DEEPGRAM_API_KEY")
    if not key:
        raise TranscribeError("DEEPGRAM_API_KEY is not set")
    t = settings().transcribe
    params = [("model", t.deepgram_model), ("language", t.language), ("smart_format", "true"), ("filler_words", "true"), *params]
    with open(audio, "rb") as f:
        r = httpx.post("https://api.deepgram.com/v1/listen", params=params, content=f.read(),
                       headers={"Authorization": f"Token {key}", "Content-Type": "audio/flac"},
                       timeout=300)
    if r.status_code != 200:
        raise TranscribeError(f"Deepgram {r.status_code}: {r.text[:300]}")
    return r.json()["results"]["channels"][0]["alternatives"][0].get("words", [])


def deepgram(audio: Path, keyterms: list[str]) -> list[dict]:
    return [{"text": w.get("punctuated_word") or w["word"], "start": w["start"], "end": w["end"],
             "conf": w.get("confidence", 1.0)}
            for w in _listen(audio, [("utterances", "true"), *(("keyterm", k) for k in keyterms[:50])])]


def speakers(audio: Path) -> list[tuple[float, float, int]]:
    """(start, end, number of the voice) for every word heard."""
    return [(w["start"], w["end"], int(w.get("speaker") or 0)) for w in _listen(audio, [("diarize", "true")])]


def groq_whisper(audio: Path, keyterms: list[str]) -> list[dict]:
    key = secret("GROQ_API_KEY")
    if not key:
        raise TranscribeError("GROQ_API_KEY is not set")
    t = settings().transcribe
    # httpx wants a dict for form fields (a list value repeats the field).
    data: dict = {"model": t.groq_whisper_model, "response_format": "verbose_json",
                  "timestamp_granularities[]": ["word", "segment"]}
    if keyterms:
        # Whisper has no keyterm feature; a prompt with the terms nudges spelling.
        data["prompt"] = ", ".join(keyterms[:40])
    with open(audio, "rb") as f:
        r = httpx.post("https://api.groq.com/openai/v1/audio/transcriptions",
                       headers={"Authorization": f"Bearer {key}"}, data=data,
                       files={"file": (audio.name, f, "audio/flac")}, timeout=300)
    if r.status_code != 200:
        raise TranscribeError(f"Groq Whisper {r.status_code}: {r.text[:300]}")
    return [{"text": w["word"].strip(), "start": w["start"], "end": w["end"], "conf": 1.0}
            for w in r.json().get("words", []) if w["word"].strip()]


PROVIDERS = {"deepgram": deepgram, "groq": groq_whisper}


def hear_again(job: Job, clip: Clip, start: float, end: float) -> dict[str, list[dict]]:
    """What the transcribers make of a short stretch by itself (often better than within hours of
    sound). {provider: words in Roman letters, in the clip's own time}; whoever fails is left out."""
    if not clip.audio or not (job.dir / clip.audio).exists():
        return {}
    start = max(0.0, start)
    with tempfile.TemporaryDirectory(dir=job.dir) as d:
        part = Path(d) / "part.flac"
        ff.run(["-ss", f"{start:.3f}", "-t", f"{end - start:.3f}", "-i", str(job.dir / clip.audio), "-c:a", "flac", str(part)])

        def one(name: str) -> list[dict] | None:
            try:
                return [{**w, "text": romanize(w["text"]), "start": w["start"] + start, "end": w["end"] + start} for w in PROVIDERS[name](part, [])]
            except Exception as e:  # noqa: BLE001 - it's a second opinion
                log.warning("%s couldn't listen again: %s", name, e)
                return None
        with ThreadPoolExecutor(len(PROVIDERS)) as pool:
            return {n: ws for n, ws in zip(PROVIDERS, pool.map(one, PROVIDERS)) if ws}


LISTEN_SCHEMA = {
    "type": "object",
    "properties": {"words": {"type": "array", "items": {
        "type": "object", "properties": {"text": {"type": "string"}, "sure": {"type": "integer"}},
        "required": ["text", "sure"], "additionalProperties": False}}},
    "required": ["words"], "additionalProperties": False,
}
LISTEN_SYSTEM = """You transcribe one short line of informal Hinglish (Hindi and English mixed) that automatic transcribers got wrong because it is quiet, mumbled or spoken over.
Listen to every syllable. The lines before and after tell you what they are talking about: what is said has to make sense there, but write only what you really hear, never what would merely fit.
Return every word of the line in order, in Roman letters the way people text ("yeh baat", "kahan se", "nahi"), English words in English, no translation. sure = 0-100 for each word; below 60 when you are guessing."""


def listen_closely(job: Job, clip: Clip, start: float, end: float, before: str = "", after: str = "") -> tuple[list[str], list[str]]:
    """What is said in a line the transcribers can't make out, by two models that hear sound and know
    what the talk is about: one in Antigravity, one of Gemini's API. Returns (words, "" where they don't agree; what those might be)."""
    from rapidfuzz import fuzz

    from editor import agy, llm
    if not clip.audio or not (job.dir / clip.audio).exists():
        raise TranscribeError("This video has no sound of its own to listen to.")
    a, b = max(0.0, start - 0.25), end + 0.35
    with tempfile.TemporaryDirectory(dir=job.dir) as d:
        wav = Path(d) / "line.wav"
        # Quiet parts louder, hiss away, and a bit slower.
        ff.run(["-ss", f"{a:.3f}", "-t", f"{b - a:.3f}", "-i", str(job.dir / clip.audio), "-af",
                "highpass=f=90,afftdn=nr=12,atempo=0.75,dynaudnorm=f=200:g=11:m=25", "-ac", "1", "-ar", "16000", str(wav)])
        sound = wav.read_bytes()
    about = f"Said before: {before or '(nothing)'}\nSaid after: {after or '(nothing)'}\nThe line, slowed down:"
    t = settings().transcribe

    def by_agy() -> dict:
        with tempfile.TemporaryDirectory(dir=job.dir) as d:
            (Path(d) / "line.wav").write_bytes(sound)
            return agy.ask("Read instructions.md and context.md, then listen to line.wav, all in the current folder. "
                           "Answer with the JSON object described in instructions.md.", LISTEN_SYSTEM, f"{about} line.wav", LISTEN_SCHEMA,
                           Path(d), model=t.get("listen_agy_model", "gemini-helium-low"), timeout=60, urgent=True)[0]

    def by_api() -> dict:
        return llm.gemini_vision(LISTEN_SYSTEM, [(about, sound)], LISTEN_SCHEMA, "line", models=t.get("listen_models"), timeout=20)[0]

    def one(ask) -> list[tuple[str, int]] | None:
        try:
            data = ask()
            return [(t, int(w.get("sure") or 0)) for w in data.get("words", []) for t in romanize(str(w.get("text", ""))).split()]
        except llm.LLMUnavailable as e:
            log.warning("Couldn't listen closely: %s", e)
            return None
    with ThreadPoolExecutor(2) as pool:
        heard = [h for h in pool.map(one, (by_agy, by_api)) if h]
    if not heard:
        raise TranscribeError("The AI that listens isn't available right now. Try again in a few minutes.")
    first = heard[0]
    if len(heard) == 1:
        out = [t if sure >= 80 else "" for t, sure in first]
        return out, [] if all(out) else [" ".join(t for t, _ in first)]
    second = heard[1]
    same = pairs([t for t, _ in first], [t for t, _ in second], lambda x, y: fuzz.ratio(_plain(x), _plain(y)))
    out = ["" if j is None or min(first[i][1], second[j][1]) < 60 else first[i][0] for i, j in same if i is not None]
    unclear = any(not t for t in out) or any(i is None for i, _ in same)
    return out, [" ".join(t for t, _ in h) for h in heard] if unclear else []


def _plain(t: str) -> str:
    """Spellings of the same Hindi word count as one: yeh/ye, laaya/laya."""
    t = "".join(c for c in t.lower() if c.isalnum())
    for x, y in (("aa", "a"), ("ee", "i"), ("oo", "u")):
        t = t.replace(x, y)
    return t[:-1] if len(t) > 2 and t.endswith("h") else t


def pairs(a: list[str], b: list[str], like, least: float = 66) -> list[tuple[int | None, int | None]]:
    """Line up two versions of a sentence, word by word; None where the other has nothing like it."""
    n, m = len(a), len(b)
    best = [[0.0] * (m + 1) for _ in range(n + 1)]
    for i in range(n - 1, -1, -1):
        for j in range(m - 1, -1, -1):
            s = like(a[i], b[j])
            best[i][j] = max(best[i + 1][j], best[i][j + 1], best[i + 1][j + 1] + s if s >= least else 0)
    out, i, j = [], 0, 0
    while i < n or j < m:
        if i < n and j < m and like(a[i], b[j]) >= least and best[i][j] == best[i + 1][j + 1] + like(a[i], b[j]):
            out.append((i, j))
            i, j = i + 1, j + 1
        elif j >= m or i < n and best[i][j] == best[i + 1][j]:
            out.append((i, None))
            i += 1
        else:
            out.append((None, j))
            j += 1
    return out


def load_fixture(fixture: Path, talk: list[Clip]) -> dict[str, list[dict]]:
    """Fixture JSON: {"c1": [{"text":..,"start":..,"end":..}, ...], "c2": [...]}"""
    data = json.loads(fixture.read_text(encoding="utf-8"))
    missing = [c.id for c in talk if c.id not in data]
    if missing:
        raise TranscribeError(f"Fixture has no words for clips: {missing}")
    return data


def _coverage(words: list[dict], duration: float) -> float:
    return (words[-1]["end"] / duration) if words and duration > 0 else 0.0


def _robust(fn, audio: Path, duration: float, keyterms: list[str], others=()) -> list[dict]:
    """Keyterm prompting makes Deepgram's multilingual mode occasionally drop most of the
    transcript (seen live: 0, 26 or 46 words for the same clip depending on the terms).
    If the words stop well before the audio does, retry without keyterms and keep the
    longer result. Spelling of terms is fixed later by the polish pass anyway."""
    words = fn(audio, keyterms)
    if keyterms and _coverage(words, duration) < 0.8:
        log.warning("Transcript of %s ends at %.0f%% of the audio; retrying without keyterms",
                    audio.name, 100 * _coverage(words, duration))
        plain = fn(audio, [])
        if len(plain) > len(words):
            words = plain
    for other in others:
        if _coverage(words, duration) >= 0.8:
            break
        try:
            alt = other(audio, keyterms)
        except (TranscribeError, httpx.HTTPError) as e:
            log.warning("Fallback transcriber failed: %s", e)
            continue
        log.warning("Fallback transcriber covers %.0f%% (was %.0f%%)",
                    100 * _coverage(alt, duration), 100 * _coverage(words, duration))
        if _coverage(alt, duration) > _coverage(words, duration) + 0.1:
            words = alt
    return words


CHUNK_S = 600.0


def _chunks(audio: Path, duration: float) -> list[tuple[float, float]]:
    """~10 minute pieces of a long recording, split inside a pause near each mark."""
    if duration <= CHUNK_S * 1.5:
        return [(0.0, duration)]
    loud = loudness.analyse(np.array(loudness.measure(audio), dtype=float))
    marks = [0.0]
    while duration - marks[-1] > CHUNK_S * 1.5:
        t = marks[-1] + CHUNK_S
        pauses = [(a + b) / 2 for a, b in loud.silences if t - 60 < (a + b) / 2 < t + 60]
        marks.append(min(pauses, key=lambda p: abs(p - t)) if pauses else loud.quietest(t - 1, t + 1, t))
    return list(zip(marks, marks[1:] + [duration]))


def transcribe_long(job: Job, clips: list[Clip], fixture: Path | None = None) -> Transcript:
    """Transcribe hours of audio: in pieces, a few at once, so one hiccup doesn't cost everything."""
    if fixture or all(c.duration <= CHUNK_S * 1.5 for c in clips):
        return transcribe(job, clips, fixture=fixture)
    parts: list[tuple[Clip, Clip, float]] = []
    for c in clips:
        for n, (a, b) in enumerate(_chunks(job.dir / c.audio, c.duration)):
            piece = job.media_dir / f"{c.id}_{n:03d}.flac"
            ff.run(["-ss", f"{a:.3f}", "-t", f"{b - a:.3f}", "-i", str(job.dir / c.audio), "-c:a", "flac", str(piece)])
            parts.append((c, c.model_copy(update={"id": f"{c.id}_{n:03d}", "duration": b - a,
                                                  "audio": piece.relative_to(job.dir).as_posix()}), a))

    def one(part: tuple[Clip, Clip, float]) -> Transcript:
        try:
            return _transcribe(job, [part[1]])
        except TranscribeError as e:
            log.warning("Trying %s again: %s", part[1].id, e)
            return _transcribe(job, [part[1]])
    results = []
    with ThreadPoolExecutor(5) as pool:
        for t in pool.map(one, parts):
            results.append(t)
            job.set_status("processing", "transcribe", f"Transcribing speech: {len(results)} of {len(parts)} parts done")
    words = []
    for (clip, _, offset), t in zip(parts, results):
        words += [w.model_copy(update={"id": len(words) + i, "clip": clip.id, "start": w.start + offset, "end": w.end + offset})
                  for i, w in enumerate(t.words)]
    for _, piece, _ in parts:
        job.file(piece.audio).unlink(missing_ok=True)
    out = Transcript(provider=results[0].provider, words=words)
    job.save("transcript.json", out)
    return out


def transcribe(job: Job, clips: list[Clip], fixture: Path | None = None) -> Transcript:
    transcript = _transcribe(job, clips, fixture)
    job.save("transcript.json", transcript)
    return transcript


def _transcribe(job: Job, clips: list[Clip], fixture: Path | None = None) -> Transcript:
    talk = [c for c in clips if c.role == Role.talk]
    keyterms = read_list(settings().paths.glossary)
    per_clip: dict[str, list[dict]] = {}
    provider_used = "fixture"

    if fixture:
        per_clip = load_fixture(fixture, talk)
    else:
        t = settings().transcribe
        order = [t.provider] + ([t.fallback] if t.fallback and t.fallback != t.provider else [])
        errors = []
        for name in order:
            try:
                with ThreadPoolExecutor(4) as pool:
                    per_clip = dict(zip([c.id for c in talk], pool.map(
                        lambda c: _robust(PROVIDERS[name], job.file(c.audio), c.duration, keyterms,
                                          [PROVIDERS[o] for o in order if o != name]), talk)))
                provider_used = name
                break
            except (TranscribeError, httpx.HTTPError) as e:
                errors.append(f"{name}: {e}")
        else:
            raise TranscribeError("All transcription providers failed:\n  " + "\n  ".join(errors))

    words: list[Word] = []
    for clip in talk:
        for w in per_clip[clip.id]:
            words.append(Word(id=len(words), clip=clip.id, text=str(w["text"]),
                              start=float(w["start"]), end=float(w["end"]),
                              conf=float(w.get("conf", 1.0))))
    return Transcript(provider=provider_used, words=words)
