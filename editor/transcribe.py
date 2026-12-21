"""Transcription: Deepgram (primary) or Groq Whisper (fallback), normalized to one word list.

Each talk clip is transcribed separately; word timestamps stay relative to their own clip.
Words get global ids in clip order, so later stages see one continuous speech track.
"""

from __future__ import annotations

import logging

import json
from pathlib import Path

import httpx

from editor.config import read_list, secret, settings
from editor.job import Job
from editor.models import Clip, Role, Transcript, Word


log = logging.getLogger(__name__)


class TranscribeError(RuntimeError):
    pass


def deepgram(audio: Path, keyterms: list[str]) -> list[dict]:
    key = secret("DEEPGRAM_API_KEY")
    if not key:
        raise TranscribeError("DEEPGRAM_API_KEY is not set")
    t = settings().transcribe
    params: list[tuple[str, str]] = [
        ("model", t.deepgram_model), ("language", t.language), ("smart_format", "true"),
        ("filler_words", "true"), ("utterances", "true"),
    ]
    params += [("keyterm", k) for k in keyterms[:50]]
    with open(audio, "rb") as f:
        r = httpx.post("https://api.deepgram.com/v1/listen", params=params, content=f.read(),
                       headers={"Authorization": f"Token {key}", "Content-Type": "audio/flac"},
                       timeout=300)
    if r.status_code != 200:
        raise TranscribeError(f"Deepgram {r.status_code}: {r.text[:300]}")
    alt = r.json()["results"]["channels"][0]["alternatives"][0]
    return [{"text": w.get("punctuated_word") or w["word"], "start": w["start"], "end": w["end"],
             "conf": w.get("confidence", 1.0)} for w in alt.get("words", [])]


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


def transcribe(job: Job, clips: list[Clip], fixture: Path | None = None) -> Transcript:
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
                per_clip = {c.id: _robust(PROVIDERS[name], job.file(c.audio), c.duration, keyterms,
                                          [PROVIDERS[o] for o in order if o != name])
                            for c in talk}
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
    transcript = Transcript(provider=provider_used, words=words)
    job.save("transcript.json", transcript)
    return transcript
