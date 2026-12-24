"""Captions-only mode: a finished video goes in, the same video comes out with captions on it.

Nothing is cut, moved or re-timed. The speech is transcribed once; captions are then made from that
transcript in the chosen language, so switching language later needs no new upload:
  hinglish  as spoken, Hindi words in Roman letters
  hindi     as spoken, Hindi words in Hindi script (English words stay English)
  english   lines with Hindi in them are translated, English lines stay as spoken

Words the user (or the AI) hides are marked `cut`, like in a normal edit; here that only means
"no caption for this word".
"""

from __future__ import annotations

import logging
import re
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from editor import agy, ff, history, llm, polish
from editor import brief as briefs
from editor.clean import norm
from editor.config import read_list, settings
from editor.ingest import display_size
from editor.job import Job
from editor.models import Clip, EditPlan, Look, Range, Role, Transcript, Word
from editor.pipeline import plan_from_words, render_job
from editor.roman import has_deva, romanize, romanize_words
from editor.transcribe import transcribe_long

log = logging.getLogger(__name__)

FILE = "captions_only.json"
NAMES = {"hinglish": "Hinglish", "hindi": "Hindi", "english": "English"}


class Request(BaseModel):
    language: Literal["hinglish", "hindi", "english"] = "hinglish"
    look: Look = Field(default_factory=Look)
    prompt: str = Field("", max_length=2000)    # names to get right, what the video is about


def is_captions(job: Job) -> bool:
    return job.has(FILE)


def load(job: Job) -> Request:
    return job.load(FILE, Request)


# ---- AI: fix the captions ------------------------------------------------------------------
FIX_SCHEMA = {
    "type": "object",
    "properties": {
        "display": polish.SCHEMA["properties"]["display"],
        "hide": {"type": "array", "items": {"type": "integer"}},
        "keep_together": polish.SCHEMA["properties"]["keep_together"],
    },
    "required": ["display", "hide", "keep_together"],
    "additionalProperties": False,
}

FIX = """You correct the word-level transcript of a finished video (Hindi, English or a mix) for burned-in captions. The video is not edited: viewers hear every word, so captions must say exactly what is said.

Each input line is: id<TAB>word.

Return JSON with:
- display: ONLY words whose caption text should change.
  * Fix misheard words. The transcriber writes unfamiliar names and mixed speech as similar-sounding nonsense. Read the whole transcript first to learn the topic, then look for words that make no sense there and write what was really said: "Ojima" -> "Kojima" in a talk about games, "alvarde" -> "hell bade" after "tutorial". Only when the sound is close and the context leaves no doubt; otherwise leave it.
  * Fix spelling and casing of brands, products, films, games, people and tech terms (use the glossary and the creator's note): "rtx" -> "RTX", "robert pattyson" -> "Robert" "Pattinson".
  * Never change WHAT was said: no better grammar, no synonyms, no translation. Numbers stay the same number ("six" -> "6", never "5").
  * One output text per input id, describing THAT id only. Never shift text to neighbouring ids. If one id holds several merged words, put all of them in that id. If a term spans ids ("ps", "five"), each id gets its own part ("PS", "5").
  * Keep punctuation minimal.
{script}
- hide: ids that shouldn't be shown: "um"/"uh" sounds, and the broken-off or accidentally repeated half of a stutter ("the the game" -> hide the first "the"). Hindi doubles words on purpose ("alag alag", "jaldi jaldi", "bahut bahut"): never hide those. Never hide anything else.
- keep_together: groups of consecutive ids that form one term and must stay on the same caption (["GTA","6"], ["Steam","Deck"]).

Return empty arrays when nothing applies."""

SCRIPT = {
    "roman": """  * Hindi words are in Roman letters. Fix the ones spelled unlike how Indian creators type them: "yeh", "kaafi", "hai", "nahi", "bahut", "accha". Never use Hindi script.""",
    "hindi": """  * Hindi words are shown in Hindi script (Devanagari). Fix wrong spelling and matras. A Hindi word that came in Roman letters gets Hindi script ("kaafi" -> "काफ़ी").
  * English words stay in English letters: brands, games, films, tech terms and ordinary English words. If one was written in Hindi script, change it to English letters ("ग्राफिक्स" -> "graphics", "प्लेस्टेशन" -> "PlayStation"). Never replace a Hindi word with its English meaning, or the other way round.""",
}


def _ask(system: str, user: str, schema: dict, name: str, workdir: Path) -> tuple[dict, str]:
    c = settings().captions_only
    if c.get("use_agy", True) and agy.exe():
        try:
            return agy.ask("Read instructions.md, then context.md, both in the current folder. "
                           "Answer with the JSON object described in instructions.md.", system, user, schema, workdir,
                           model=c.agy_model, timeout=int(c.agy_timeout))
        except llm.LLMUnavailable as e:
            log.warning("Antigravity failed for captions, using the API models: %s", e)
    return llm.complete_json(system, user, schema, name)


def lines(words: list[Word], most: int = 16) -> list[list[Word]]:
    """Sentences, or what comes closest: split at sentence ends, pauses, and when too long."""
    out: list[list[Word]] = []
    for w in words:
        prev = out[-1][-1] if out else None
        if (prev is None or re.search(r"[.?!।]$", prev.text.strip()) or w.start - prev.end > 0.6
                or len(out[-1]) >= most + 8 or (len(out[-1]) >= most and prev.text.strip().endswith(","))):
            out.append([])
        out[-1].append(w)
    return out


def _batches(ls: list[list[Word]], size: int) -> list[list[list[Word]]]:
    out: list[list[list[Word]]] = []
    for line in ls:
        if not out or sum(map(len, out[-1])) + len(line) > size:
            out.append([])
        out[-1].append(line)
    return out


def _parallel(fn, items: list) -> list:
    with ThreadPoolExecutor(3) as pool:
        return list(pool.map(fn, items))


FILLERS = {"um", "umm", "uh", "uhh", "hmm", "hm", "mm", "er", "erm", "ah", "aa", "aaa"}


def _may_hide(words: list[Word], i: int) -> bool:
    """The AI may only hide filler sounds and stutters; everything else was really said."""
    own = norm(romanize(words[i].text))
    if own in FILLERS or not own:
        return True
    if i + 1 < len(words):
        nxt = norm(romanize(words[i + 1].text))
        return nxt == own or (len(own) >= 2 and nxt.startswith(own) and words[i].text.strip().endswith(("-", "…", "..")))
    return False


def _about(r: Request) -> str:
    names = sorted(set(briefs.prefs().names.values()))
    return (f"Glossary: {', '.join(read_list(settings().paths.glossary) + names)}\n\n"
            + (f"Note from the creator: {r.prompt.strip()}\n\n" if r.prompt.strip() else ""))


def fix(job: Job, words: list[Word], r: Request) -> tuple[list[list[int]], str | None, int]:
    """Correct the captions in place. Returns (terms to keep together, model used, parts that failed)."""
    singles = {f for f in read_list(settings().paths.fillers) if " " not in f}
    for w in words:
        if norm(romanize(w.text)) in singles:
            w.cut, w.reason = True, "filler"
    if not (llm.available() or agy.exe()):
        polish.known_names(words, briefs.prefs().names)
        return [], None, 1
    system = FIX.replace("{script}", SCRIPT["hindi" if r.language == "hindi" else "roman"])
    parts = _batches(lines(words), int(settings().captions_only.words_per_call))

    def one(n: int) -> tuple[dict | None, str | None]:
        part = parts[n]
        lead = " ".join(w.text for line in parts[n - 1][-4:] for w in line) if n else ""
        text = "\n".join(f"{w.id}\t{w.text}" for line in part for w in line)
        try:
            return _ask(system, _about(r) + (f"Said just before (context only): {lead}\n\n" if lead else "")
                        + f"Transcript:\n{text}", FIX_SCHEMA, "caption_fix", job.dir / "review" / f"captions_{n}")
        except llm.LLMUnavailable as e:
            log.warning("Captions part %d not cleaned: %s", n, e)
            return None, None
    together, used, failed = [], None, 0
    index = {w.id: i for i, w in enumerate(words)}
    for part, (data, model) in zip(parts, _parallel(one, list(range(len(parts))))):
        if data is None:
            failed += 1
            continue
        used = model
        own = [w for line in part for w in line]
        ids = {w.id for w in own}
        for wid, text in polish.aligned_displays(own, data.get("display", [])).items():
            words[index[wid]].display = text
        for wid in data.get("hide", []):
            if wid in ids and _may_hide(words, index[wid]):
                words[index[wid]].cut, words[index[wid]].reason = True, "llm"
        together += polish._valid_groups(data.get("keep_together", []), own)
    polish.known_names(words, briefs.prefs().names)
    return together, used, failed


# ---- AI: English captions for Hindi speech ---------------------------------------------------
TRANSLATE_SCHEMA = {
    "type": "object",
    "properties": {"lines": {"type": "array", "items": {
        "type": "object",
        "properties": {"line": {"type": "integer"}, "english": {"type": "string"}},
        "required": ["line", "english"], "additionalProperties": False}}},
    "required": ["lines"], "additionalProperties": False,
}

TRANSLATE = """You write English captions for a video whose speaker mixes Hindi and English (Hinglish).

Input lines are: line number<TAB>what is said in that line. Read everything first, then return every line that has any Hindi in it, in natural spoken English.
- Keep the speaker's tone: casual stays casual. Keep it about as short as what was said, it has to be read while it is spoken.
- Each answer covers exactly what is said in ITS line. Never merge lines or move words to a neighbouring line, even if a sentence runs over two lines.
- Names, brands, games, films and tech terms stay as they are. Numbers stay the same.
- Say what was said: add nothing, explain nothing, leave nothing out except fillers.
- Simple punctuation only, no dashes between words.
- Leave out lines that are already completely in English."""

# Unmistakably Hindi, for transcripts that came in Roman letters ("to", "main", "the" could be English).
ROMAN_HINDI = set("hai hain nahi nahin kya aur mein yeh woh tha thi kar raha rahi rahe karo karna bhi lekin kyunki "
                  "matlab accha achha bahut kaafi toh mujhe tumhe aap hum maine agar kuch koi iska uska".split())


def _hindi(line: list[Word]) -> bool:
    return any(w.native or has_deva(w.text) or norm(w.text) in ROMAN_HINDI for w in line)


def translate(job: Job, words: list[Word], together: list[list[int]], r: Request) -> tuple[list[Word], list[list[int]], str | None]:
    """New caption words in English. Lines that already are English keep their exact timing; the words
    of a translated line share the time in which the line is spoken."""
    ls = lines([w for w in words if not w.cut])
    todo = {n: line for n, line in enumerate(ls, start=1) if _hindi(line)}
    if not todo:
        return words, together, None
    numbered = list(enumerate(ls, start=1))
    size = int(settings().captions_only.words_per_call)
    parts, count = [[]], 0
    for n, line in numbered:
        if parts[-1] and count + len(line) > size:
            parts.append([])
            count = 0
        parts[-1].append((n, line))
        count += len(line)
    done: dict[int, str] = {}
    used = None

    def one(item) -> tuple[dict, str | None]:
        n, part, extra = item
        text = "\n".join(f"{i}\t{' '.join(w.shown for w in line)}" for i, line in part)
        return _ask(TRANSLATE, _about(r) + extra + f"Lines:\n{text}", TRANSLATE_SCHEMA, "caption_translate",
                    job.dir / "review" / f"english_{n}")

    def take(answers: list) -> None:
        nonlocal used
        for data, model in answers:
            used = model
            for item in data.get("lines", []):
                # "insane—the" would show as one word
                text = " ".join(re.sub(r"\s*[—–]\s*", ", ", romanize(str(item.get("english", "")))).strip(" ,").split())
                if item.get("line") in todo and text:
                    done[item["line"]] = text
    try:
        take(_parallel(one, [(n, p, "") for n, p in enumerate(parts, start=1) if any(i in todo for i, _ in p)]))
        missing = [(i, line) for i, line in todo.items() if i not in done]
        if missing:      # a short second round for lines the model skipped
            take([one((len(parts) + 1, missing, "Return every one of these lines.\n\n"))])
    except llm.LLMUnavailable as e:
        raise ValueError(f"English captions need the AI to translate, and it didn't answer. Try again in a minute, "
                         f"or choose Hinglish or Hindi. ({e})")
    left = sum(1 for i in todo if i not in done)
    if left > len(todo) * 0.1:
        raise ValueError(f"The AI left {left} of {len(todo)} lines untranslated. Try again.")

    out: list[Word] = []
    terms = {i: g for g in together for i in g}
    kept: dict[int, int] = {}
    for n, line in numbered:
        if n not in done:
            for w in line:
                kept[w.id] = len(out)
                out.append(w.model_copy(update={"id": len(out)}))
            continue
        out += spread(done[n], line, len(out))
    new_terms = [[kept[i] for i in g] for g in {tuple(g) for g in terms.values()} if all(i in kept for i in g)]
    new_terms += [[a.id, b.id] for a, b in zip(out, out[1:])      # "GTA" "6"
                  if re.fullmatch(r"[A-Z][\w-]*", a.text) and re.fullmatch(r"\d{1,4}[.,?!]?", b.text)]
    return out, new_terms, used


def spread(text: str, line: list[Word], first_id: int) -> list[Word]:
    """Give each word of a translated line a share of the line's time, longer words more."""
    tokens = text.split()
    start, end = line[0].start, max(line[-1].end, line[0].start + 0.3)
    weights = [len(t) + 2 for t in tokens]
    out, t = [], start
    for i, (tok, k) in enumerate(zip(tokens, weights)):
        step = (end - start) * k / sum(weights)
        out.append(Word(id=first_id + i, clip=line[0].clip, text=tok, start=round(t, 3), end=round(t + step, 3)))
        t += step
    return out


# ---- the pipeline --------------------------------------------------------------------------
def ingest(job: Job, src: Path) -> Clip:
    """Keep the uploaded file exactly as it is; only the speech is pulled out for transcription."""
    info = ff.probe(src)
    kinds = {s.get("codec_type") for s in info.get("streams", [])}
    if "video" not in kinds:
        raise ValueError("That file has no picture. Upload a video.")
    if "audio" not in kinds:
        raise ValueError("This video has no sound, so there is nothing to caption.")
    dest = job.media_dir / f"c1{src.suffix.lower()}"
    shutil.move(src, dest)
    w, h = display_size(info)
    clip = Clip(id="c1", src=str(src), role=Role.talk, width=w, height=h, has_audio=True,
                duration=float(info["format"]["duration"]), media=dest.relative_to(job.dir).as_posix())
    flac = job.media_dir / "c1.flac"
    # first_pts=0: if the sound starts later than the picture, the gap stays in, so captions stay in sync.
    ff.run(["-i", str(dest), "-map", "0:a:0", "-af", "aresample=async=1:first_pts=0", "-ac", "1", "-ar", "16000",
            "-c:a", "flac", str(flac)])
    clip.audio = flac.relative_to(job.dir).as_posix()
    job.save("clips.json", [clip])
    return clip


def process(job: Job, src: Path, r: Request, fixture: Path | None = None) -> None:
    t0 = time.time()
    try:
        job.save(FILE, r)
        job.set_status("processing", "ingest", "Preparing your video")
        clip = ingest(job, src)
        job.set_status("processing", "transcribe", "Transcribing speech")
        transcribe_long(job, [clip], fixture=fixture)
        _make(job, r, t0)
    except Exception as e:
        job.set_status("error", message=str(e))
        raise


def again(job: Job, r: Request) -> None:
    """Make the captions anew from the saved transcript, e.g. in another language. One undo step."""
    had = job.has("plan.json")
    if had:
        history.snapshot(job, f"New captions in {NAMES[r.language]}")
    try:
        job.save(FILE, r)
        if not job.has("transcript.json"):      # the first try stopped before that
            job.set_status("processing", "transcribe", "Transcribing speech")
            transcribe_long(job, job.load("clips.json", list[Clip]))
        _make(job, r, time.time())
    except Exception as e:
        if had:
            history.undo(job)       # the captions from before stay usable
        job.set_status("ready" if had else "error", message=str(e), failed=str(e) if had else None)
        if not had:
            raise


def _make(job: Job, r: Request, t0: float) -> None:
    clip = job.load("clips.json", list[Clip])[0]
    transcript = job.load("transcript.json", Transcript)
    words = transcript.words
    if not words:
        raise ValueError("No speech was found in this video.")
    job.set_status("processing", "polish", "AI is correcting the captions", failed=None)
    if r.language == "hindi":
        for w in words:
            w.script = "hindi"
    else:
        romanize_words(words, use_llm=bool(llm.available()))
    together, used, failed = fix(job, words, r)
    if r.language == "english":
        job.set_status("processing", "polish", "Translating to English")
        words, together, translator = translate(job, words, together, r)
        used = translator or used
    prev = job.load("plan.json", EditPlan) if job.has("plan.json") else None
    with job.lock:
        job.save("words.json", words)
        job.save("plan.json", EditPlan(version=prev.version if prev else 0, look=r.look, language=r.language,
                                       ranges=[Range(clip=clip.id, start=0.0, end=clip.duration)]))
        plan_from_words(job, [clip], words, together)
    note = ("The AI couldn't check " + ("the captions" if used is None else "part of the captions")
            + ", so they are shown as they were heard. “Make captions again” retries.") if failed else None
    stats = {"job": str(job.dir), "transcriber": transcript.provider, "llm": used or "none", "note": note}
    job.set_status("processing", "render", "Adding the captions")
    render_job(job, "preview")
    job.save("stats.json", {**stats, "elapsed_s": round(time.time() - t0, 1)})
    job.set_status("rendering", "final", "Rendering the full-quality video")
    render_job(job, "final")
    job.save("stats.json", {**stats, "elapsed_s": round(time.time() - t0, 1)})
