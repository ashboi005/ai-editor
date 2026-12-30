"""AI review: a stronger model looks at the whole edit (transcript, cuts, captions, layouts,
image cards and still frames of the rendered preview), lists problems and proposes fixes.

Fixes use the same validated operations as the AI edit box. Safe kinds are applied
automatically as one undo step; the rest are shown in the UI as one-click suggestions.

Backends, tried in order (settings [review].backends):
  agy    - Antigravity CLI in headless mode (`agy -p`), reading context + frames from files.
  gemini - Gemini API with the frames as images (vision), several models with retry.
  text   - the normal LLM chain (Groq first), transcript only, no images.
"""

from __future__ import annotations

import logging
import re
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path


from rapidfuzz import fuzz

from editor import agy, ai_edit, ff, history, llm, people, pool, transcribe
from editor import brief as briefs
from editor.clean import norm
from editor.config import secret, settings
from editor.edits import EditError, _load
from editor.job import Job
from editor.models import EditPlan, Role
from editor.pipeline import latest_output, load_assets
from editor.polish import aligned_displays
from editor.timeline import overlay_window, place_words, total, word_span

log = logging.getLogger(__name__)

OP_SCHEMA = ai_edit.SCHEMA["properties"]["ops"]["items"]
SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "score": {"type": "integer"},
        "issues": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "severity": {"type": "string", "enum": ["high", "medium", "low"]},
                "kind": {"type": "string", "enum": ["retake", "lost_content", "caption", "visual", "hook", "other"]},
                "t": {"type": "number"},
                "problem": {"type": "string"},
                "ops": {"type": "array", "items": OP_SCHEMA},
            },
            "required": ["severity", "kind", "t", "problem", "ops"],
            "additionalProperties": False}},
    },
    "required": ["summary", "score", "issues"],
    "additionalProperties": False,
}

SYSTEM = """You are a senior short-form video editor reviewing an automatic edit of a vertical YouTube Short / Reel (Hinglish tech, tech-news or gaming creator). Your job is to catch what the automatic pipeline got wrong and fix it with the operations below.

You get: the clip list, the full word-level transcript (every word with its id, output time, what was HEARD, what the CAPTION shows, and whether/why it was CUT), the layouts, the image cards (what was searched and what image is shown), music, the hook, and still frames of the rendered preview with their times.

The creator's brief is at the top; judge the edit against it. Words with state CUT:director were left out on purpose to follow the brief: never restore them for being good content, only when a remaining sentence is broken without them.

Look for, in priority order:
1. Lost content: real sentences cut by mistake (a retake rule removing the only good take, a cut mid-thought) -> restore.
2. Leftovers: retakes, false starts, "sorry"/"cut" cues, stutters or repeated lines still in the edit -> cut (cut the worse/earlier take, keep the final complete one).
3. Wrong captions: misheard words (the transcriber mangles Hinglish and brand names: "Humbet"->"hum baat", "Kanaya"->"ka naya", "ps five"->"PS5"), English translations of Hindi, wrong brand casing, anything in Devanagari (captions are always Roman letters) -> caption (one word id each; put merged words into one id).
4. Visual problems seen in the frames: one brand's logo while the speaker means a category ("AI tools") -> search_image with comma-separated names ("OpenAI, Claude, Gemini"); image card showing the wrong thing / a different brand than spoken / unreadable / covering the face or captions; a layout showing unrelated media; a screenshot shown at the wrong moment -> swap_image, search_image, remove_image, layout, remove_layout.
5. Hook: missing, misleading or weak -> hook.
In calls the picture follows whoever talks. A layout with show=<person> or show=all is a deliberate camera cut to someone reacting, or to the whole call: that the person shown isn't the one talking is not a mistake, never remove it for that.
Ignore the quality of the source footage itself (test patterns, lighting, camera) - judge only the editing.

Operations (fields that don't apply: ids = [], text = "", target = ""):
- cut / restore: ids = word ids.
- pause: a long pause between two words: ids = [the word before it, the word after it]. Shortens it without losing a word.
- caption: ids = [one word id], text = corrected caption for that word ("" hides it: use for stray fragments of a word the transcriber split, after putting the full word on one id).
- hook: text = new hook (3-7 words, same language style).
- layout: ids = [first, last word id], text = cutaway|split|bubble|face, target = media clip id ("" for face).
- remove_layout: target = layout id.  zoom: ids = [first, last], text = "1.2 smooth" (smooth | impact | slow_in | slow_out).  remove_zoom: ids = [first, last].
- add_image (searches the web for a new image; use it when a product, game, person, app or company is named with nothing on screen, at most 3 per review, never on words that already have a card): ids = [first, last], target = "logo" (text = brand, or comma-separated brands) | "photo" (text = image search) | screenshot clip id.
- move_image: target = card id, ids = [first, last word id] to show it on instead. When you cut a take that carries an image card, move the card to the same words in the take you keep; never remove a good image just because its line was cut.
- enlarge_image: target = card id, text = cutaway | split (landscape pictures only). For a card with something to read on it (article, headline, web page, chart, table, app screenshot): that is unreadable as a small card.
- swap_image / remove_image: target = card id; swap_image may name one of the creator's own images (i1, i2...) in text.  search_image: target = card id, text = better search query.
- music: text = mood | "next" | "off" | "on".  music_volume: text = dB like "-24".

Return:
- summary: 1-2 sentences on the overall edit.
- score: 1-10 for how ready it is to upload.
- issues: concrete problems, each with t (output seconds), severity, kind ("retake" = leftover attempts, cues, false starts and stutters ONLY; never use it for shortening or removing real content), one-line problem description, and ops that fix it (empty if it needs the creator, e.g. a re-record).
Only report real problems; an empty list is fine. Use only ids that exist."""

# Op kinds applied without asking. Everything else becomes a one-click suggestion.
DEFAULT_AUTO = ["caption", "restore", "swap_image", "enlarge_image", "search_image", "remove_image",
                "move_image", "add_image", "remove_layout", "layout", "hook", "pause"]


def cfg():
    return settings().get("review") or {}


# ---- context ---------------------------------------------------------------------------
def build_context(job: Job) -> tuple[str, list[tuple[float, str]]]:
    """Text context, plus (time, label) for frames worth looking at."""
    clips, words = _load(job)
    plan = job.load("plan.json", EditPlan)
    placed = place_words(words, plan.ranges)
    pmap = {p.word.id: p for p in placed}
    length = total(plan.ranges)
    amap = load_assets(job)

    clip_lines = "\n".join(
        f"{c.id}: {c.role.value} {'landscape' if c.landscape else 'portrait'}{pool.line(c)}" for c in clips)
    rows = []
    for w in words:
        t = f"{pmap[w.id].start:.1f}" if w.id in pmap else "-"
        cap = w.shown if not w.cut else ""
        state = f"CUT:{w.reason}" if w.cut else "kept"
        rows.append(f"{w.id}\t{t}\t{w.text}\t{cap}\t{state}")
    shots: list[tuple[float, str]] = []
    seg_lines = []
    for s in plan.segments:
        span = word_span(placed, length, s.from_word, s.to_word)
        when = f"{span[0]:.1f}-{span[1]:.1f}s" if span else "(words cut)"
        seg_lines.append(f"{s.id}: words {s.from_word}-{s.to_word} ({when}) {s.layout}"
                         + (f" media={s.media}" if s.media else "") + (f" show={s.show}" if s.show else "") + (f" zoom={s.zoom:g} {s.zoom_style}" if s.zoom > 1 else ""))
        if span:
            shots.append(((span[0] + span[1]) / 2, f"layout {s.id}"))
    ov_lines = []
    for o in plan.overlays:
        win = overlay_window(o, placed, length)
        a = amap.get(o.asset or "")
        ov_lines.append(f"{o.id}: words {o.at_word}-{o.until_word} "
                        f"({f'{win[0]:.1f}-{win[1]:.1f}s' if win else 'not shown'}) {o.kind} "
                        f"query='{o.query}' showing='{a.title[:60] if a else 'nothing'}' "
                        f"source={a.source if a else '-'} options={len(o.candidates)}")
        if win:
            shots.append(((win[0] + win[1]) / 2, f"image card {o.id}"))
    m = plan.music
    text = (
        f"{briefs.wishes(briefs.load(job))}\n\nVideo length: {length:.1f}s\n\nClips:\n{clip_lines}\n\n"
        f"Hook: {plan.hook_text or '(none)'}\n"
        f"Music: {(m.track + ' mood=' + m.mood + f' {m.volume_db:g} dB') if m and m.enabled and m.track else 'none'}\n\n"
        f"Layouts:\n{chr(10).join(seg_lines) or '(none - speaker only)'}\n\n"
        f"Image cards:\n{chr(10).join(ov_lines) or '(none)'}\n\n"
        "Transcript (id, output seconds, heard, caption, state):\n" + "\n".join(rows))
    return text, shots


def frame_times(length: float, shots: list[tuple[float, str]], n_even: int, cap: int) -> list[tuple[float, str]]:
    out = list(shots)
    out.append((min(1.0, length / 2), "opening (hook)"))
    for k in range(n_even):
        out.append((length * (k + 0.5) / n_even, "overview"))
    out.sort()
    picked: list[tuple[float, str]] = []
    for t, why in out:
        t = max(0.05, min(length - 0.05, t))
        if picked and t - picked[-1][0] < 0.6:
            continue
        picked.append((t, why))
    return picked[:cap]


def extract_frames(video: Path, times: list[tuple[float, str]], dest: Path, width: int) -> list[tuple[float, str, Path]]:
    shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True)

    def grab(i: int, t: float, why: str) -> tuple[float, str, Path] | None:
        p = dest / f"f{i:02d}_{t:05.1f}s.jpg"
        try:
            ff.run(["-ss", f"{t:.3f}", "-i", str(video), "-frames:v", "1",
                    "-vf", f"scale={width}:-2", "-q:v", "4", str(p)])
            return t, why, p
        except ff.FFmpegError as e:
            log.warning("frame at %.1fs failed: %s", t, e)
            return None
    with ThreadPoolExecutor(4) as pool:
        return [x for x in pool.map(lambda a: grab(a[0], *a[1]), enumerate(times)) if x]


# ---- backends ------------------------------------------------------------------------------
def _extract_json(text: str) -> dict:
    return agy.extract_json(text, SCHEMA)


def agy_exe() -> str | None:
    return agy.exe()


def run_agy(context: str, frames: list[tuple[float, str, Path]], workdir: Path) -> tuple[dict, str]:
    c = cfg()
    listing = "\n".join(f"- frames/{p.name}: t={t:.1f}s ({why})" for t, why, p in frames)
    prompt = ("You are reviewing a video edit. Read instructions.md and context.md in the current "
              f"folder, and open each of these preview frames to look at them:\n{listing}\n"
              "Then answer with the JSON object described in instructions.md.")
    return agy.ask(prompt, SYSTEM, context, SCHEMA, workdir, model=c.get("agy_model", "gemini-helium-medium"),
                   timeout=int(c.get("agy_timeout", 300)))


def run_gemini(context: str, frames: list[tuple[float, str, Path]]) -> tuple[dict, str]:
    content: list[tuple[str, bytes | None]] = [(context + "\n\nPreview frames follow.", None)]
    content += [(f"Frame at t={t:.1f}s ({why}):", p.read_bytes()) for t, why, p in frames]
    return llm.gemini_vision(SYSTEM, content, SCHEMA, "edit_review")


def run_text(context: str) -> tuple[dict, str]:
    data, prov = llm.complete_json(SYSTEM + "\n(No frames are available in this review; judge from text.)",
                                   context, SCHEMA, "edit_review")
    return data, prov


def available() -> list[str]:
    out = []
    for b in cfg().get("backends", ["agy", "gemini", "text"]):
        if b == "agy" and agy_exe():
            out.append(b)
        elif b == "gemini" and secret("GEMINI_API_KEY"):
            out.append(b)
        elif b == "text" and llm.available():
            out.append(b)
    return out


# ---- review + apply ------------------------------------------------------------------------
ALIASES = {"op": ("operation", "type", "action", "kind"), "ids": ("word_ids", "words", "id"),
           "target": ("clip", "card", "overlay", "layout", "media"), "text": ("value", "new_text", "caption")}


def _normalize_op(op: dict) -> dict:
    """Models without strict schemas sometimes rename fields; map the common aliases back."""
    if not isinstance(op, dict):
        return {}
    out = dict(op)
    for key, alts in ALIASES.items():
        if key not in out or out[key] in (None, ""):
            for a in alts:
                if out.get(a) not in (None, ""):
                    out[key] = out[a]
                    break
    if isinstance(out.get("ids"), int):
        out["ids"] = [out["ids"]]
    out.setdefault("ids", [])
    out.setdefault("text", "")
    out.setdefault("target", "")
    return out


def _merge_groups(words: list, ops: list[dict]) -> list[tuple[list[dict], bool]]:
    """Caption fixes that join split words: the full text on one word, its neighbours blanked
    ("20" + "26" -> "2026" + ""). Returns (ops of the group, does the text match the joined words)."""
    pos = {w.id: i for i, w in enumerate(words)}
    caps = {pos[o["ids"][0]]: o for o in ops if o["op"] == "caption" and o["ids"][0] in pos}
    runs: list[list[int]] = []
    for i in sorted(caps):
        if runs and i == runs[-1][-1] + 1:
            runs[-1].append(i)
        else:
            runs.append([i])
    out = []
    for run in runs:
        texts = [caps[i]["text"] for i in run if caps[i]["text"]]
        if len(run) < 2 or len(texts) != 1:
            continue
        joined = norm("".join(words[i].shown for i in run)).replace(" ", "")
        text = norm(texts[0]).replace(" ", "")
        same = joined == text if re.search(r"\d", joined + text) else fuzz.ratio(joined, text) >= 75
        out.append(([caps[i] for i in run], same))
    return out


def _validated(job: Job, issues: list[dict]) -> list[dict]:
    clips, words = _load(job)
    plan = job.load("plan.json", EditPlan)
    out = []
    for it in issues:
        ops, notes = ai_edit.validate(
            [_normalize_op(o) for o in it.get("ops", [])], {w.id for w in words}, {c.id for c in clips},
            media_ids={c.id for c in clips if c.role != Role.talk},
            still_ids={c.id for c in clips if c.role == Role.still},
            seg_ids={s.id for s in plan.segments}, ov_ids={o.id for o in plan.overlays},
            person_ids={p.id for p in (people.load(job) or people.People()).people})
        # Same guard as the caption pass: a "fix" that matches a neighbouring word better than
        # its own word is a misalignment, not a correction.
        groups = _merge_groups(words, ops)
        joins = [o for g, same in groups if same for o in g]
        caps = [{"id": o["ids"][0], "text": o["text"]} for o in ops
                if o["op"] == "caption" and o["text"] and o not in joins]
        ok = aligned_displays(words, caps) if caps else {}
        bad = [o for o in ops if o["op"] == "caption" and o["text"] and o not in joins
               and ok.get(o["ids"][0]) != o["text"]]
        if bad:
            # Never blank the neighbours of a fix that was dropped: that would lose words.
            bad += [o for g, _ in groups if any(o in bad for o in g) for o in g if o not in bad]
            ops = [o for o in ops if o not in bad]
            notes.append(f"Dropped {len(bad)} caption change(s) that didn't match their word.")
        # A card on a line that this issue cuts isn't a bad image: it follows the line to the kept take.
        gone = {i for o in ops if o["op"] == "cut" for i in o["ids"]} | {w.id for w in words if w.cut}
        on_cut = {o.id for o in plan.overlays if set(range(o.at_word, o.until_word + 1)) <= gone}
        if any(o["op"] == "cut" for o in ops):
            ops = [o for o in ops if not (o["op"] == "remove_image" and o["target"] in on_cut)]
        # The director's cut is deliberate: a review may mend a sentence, not undo the shortening.
        by_id = {w.id: w for w in words}
        back = [i for o in ops if o["op"] == "restore" for i in o["ids"] if by_id[i].reason == "director"]
        if len(back) > MEND_WORDS:
            ops = [o for o in ops if o["op"] != "restore"]
            notes.append("Left out on purpose to follow your brief.")
        out.append({"severity": it.get("severity", "low"), "kind": it.get("kind") or "other", "t": float(it.get("t") or 0),
                    "problem": str(it.get("problem", ""))[:300], "ops": ops,
                    "notes": notes, "applied": False})
    return out


def review(job: Job, auto_apply: bool | None = None) -> dict:
    """Run one review of the latest preview. Returns the saved review dict."""
    video = latest_output(job, "preview")
    if video is None:
        raise EditError("Render a preview first.")
    backends = available()
    if not backends:
        raise EditError("No reviewer available: add GEMINI_API_KEY (or GROQ_API_KEY), "
                        "or install the Antigravity CLI.")
    c = cfg()
    context, shots = build_context(job)
    plan = job.load("plan.json", EditPlan)
    work = job.dir / "review"
    work.mkdir(exist_ok=True)
    frames = extract_frames(video, frame_times(total(plan.ranges), shots, int(c.get("frames", 8)),
                                               int(c.get("max_frames", 14))),
                            work / "frames", int(c.get("frame_width", 360)))
    data, used, errors = None, None, []
    for b in backends:
        try:
            if b == "agy":
                data, used = run_agy(context, frames, work)
            elif b == "gemini":
                data, used = run_gemini(context, frames)
            else:
                data, used = run_text(context)
            break
        except llm.LLMUnavailable as e:
            log.warning("Reviewer %s failed: %s", b, e)
            errors.append(f"{b}: {e}")
    if data is None:
        raise EditError("Every reviewer failed:\n" + "\n".join(errors))

    issues = _validated(job, data.get("issues", []))
    result = {"at": datetime.now().isoformat(timespec="seconds"), "backend": used,
              "plan_version": plan.version, "summary": str(data.get("summary", ""))[:600],
              "score": max(1, min(10, int(data.get("score") or 5))), "issues": issues,
              "frames": [f"review/frames/{p.name}" for _, _, p in frames]}
    if auto_apply if auto_apply is not None else c.get("auto_apply", True):
        allowed = set(c.get("auto_ops", DEFAULT_AUTO))
        cuts_ok = _safe_retake_cuts(job, issues) if c.get("auto_cut_retakes", True) else set()
        crowded = _crowding_images(plan, issues)
        if briefs.load(job).images == "none":
            crowded |= {i for i, it in enumerate(issues) if any(o["op"] == "add_image" for o in it["ops"])}
        result["auto"] = apply_issues(
            job, result, [i for i, it in enumerate(issues) if it["ops"] and i not in crowded and all(
                o["op"] in allowed or (o["op"] == "cut" and i in cuts_ok) for o in it["ops"])],
            label="AI review fixes", save=False)
        job.save("review.json", result)
        if c.get("auto_fix_notes", True) and agy.exe() and any(open_note(it) for it in issues):
            try:
                fix_notes(job, auto=True)
                result = job.load("review.json", dict)
            except (EditError, llm.LLMUnavailable) as e:
                log.warning("Notes without a fix stay open: %s", e)
    job.save("review.json", result)
    return result


# ---- notes the reviewer had no fix for -----------------------------------------------------
NOTES_SCHEMA = {
    "type": "object",
    "properties": {"fixes": {"type": "array", "items": {
        "type": "object",
        "properties": {"note": {"type": "integer"}, "ops": {"type": "array", "items": OP_SCHEMA}, "why": {"type": "string"}},
        "required": ["note", "ops", "why"], "additionalProperties": False}}},
    "required": ["fixes"], "additionalProperties": False,
}
NOTES_SYSTEM = """

THIS TIME the request is a list of notes from a reviewer who saw a problem but gave no fix. Answer with {fixes: [{note, ops, why}]}, one entry for every note number:
- ops = the operations above that solve exactly that problem, and nothing else. Change as little as possible.
- why = one short sentence to the creator, in simple English: what you changed, or why nothing needs to or can be changed.
- "Heard again" is what two transcribers made of that moment by itself. Fix a caption only if it makes sense in the sentence and at least one of them supports it, or the meaning leaves no doubt. Write it as it sounds in Roman letters, like the captions around it (caption: the right word on its id; "" hides a word that isn't said).
- Too long a pause: use pause, never cut a real word.
- The reviewer can be wrong: then ops = [] and say so. Also ops = [] for what only the creator can do (record again) and for how the picture follows the speaker (software does that)."""
NOTE_OPS = {"pause", "remove_zoom", "zoom", "show", "who"}      # fine without asking, next to the usual ones
HEAR_S = 2.5


def open_note(it: dict) -> bool:
    return not it["applied"] and not it["ops"] and not it.get("tried")


def fix_notes(job: Job, indexes: list[int] | None = None, auto: bool = False) -> dict:
    """Have the AI solve notes that came without a fix (default: all of them that weren't tried yet).
    auto: only changes that are safe without asking; others become one-click suggestions."""
    if not job.has("review.json"):
        raise EditError("No review yet.")
    issues = job.load("review.json", dict)["issues"]
    todo = [i for i, it in enumerate(issues) if (open_note(it) if indexes is None else i in indexes and not it["applied"] and not it["ops"])]
    if not todo:
        raise EditError("There's nothing left to fix in the review.")
    clips, words = _load(job)
    placed = place_words(words, job.load("plan.json", EditPlan).ranges)
    by_id = {c.id: c for c in clips}

    def describe(i: int) -> str:
        it = issues[i]
        near = [p for p in placed if abs((p.start + p.end) / 2 - it["t"]) < HEAR_S] or placed[-1:]
        text = f"Note {i} at {it['t']:.1f}s ({it['kind']}): {it['problem']}"
        if near:
            text += f"\nWords there: {near[0].word.id}-{near[-1].word.id}: \"{' '.join(p.word.shown for p in near)}\""
            same = [p.word for p in near if p.word.clip == near[0].word.clip]
            if it["kind"] != "visual":
                heard = transcribe.hear_again(job, by_id[same[0].clip], same[0].start - 0.3, min(same[-1].end, same[0].start + 12) + 0.5)
                text += "".join(f"\nHeard again ({n}): " + " ".join(f"{w['text']}[{w['start'] - same[0].start:.1f}]" for w in ws) for n, ws in heard.items())
        return text
    with ThreadPoolExecutor(3) as pool:
        listed = "\n\n".join(pool.map(describe, todo))
    data, _ = ai_edit._ask(job, f"Request: solve these notes.\n\n{listed}", NOTES_SCHEMA, "{fixes}", NOTES_SYSTEM)

    allowed = set(cfg().get("auto_ops", DEFAULT_AUTO)) | NOTE_OPS
    with job.lock:
        result = job.load("review.json", dict)
        if [it["problem"] for it in result["issues"]] != [it["problem"] for it in issues]:
            raise EditError("The review changed meanwhile. Try again.")
        clips, words = _load(job)
        plan = job.load("plan.json", EditPlan)
        now = []
        for f in data.get("fixes", []):
            i = f.get("note")
            if i not in todo:
                continue
            ops, notes = ai_edit.validate(
                [_normalize_op(o) for o in f.get("ops", [])], {w.id for w in words}, {c.id for c in clips},
                media_ids={c.id for c in clips if c.role != Role.talk}, still_ids={c.id for c in clips if c.role == Role.still},
                seg_ids={s.id for s in plan.segments}, ov_ids={o.id for o in plan.overlays},
                person_ids={p.id for p in (people.load(job) or people.People()).people})
            it = result["issues"][i]
            it.update(ops=ops, tried=True, notes=[x for x in (str(f.get("why", "")).strip()[:300], *notes) if x])
            if ops and (not auto or all(o["op"] in allowed for o in ops)):
                now.append(i)
        job.save("review.json", result)
    for i in now:           # one undo step each, so one bad fix can go without the others
        out = apply_issues(job, result, [i], label=f"AI fix: {result['issues'][i]['problem'][:50]}", save=False)
        result["issues"][i]["notes"] += out["notes"]
    done = [i for i in now if result["issues"][i]["applied"]]
    if auto and done:
        result.setdefault("auto", {"applied": [], "notes": []})["applied"] += done
    job.save("review.json", result)
    return {"applied": done, "left": [i for i in todo if i not in done]}


MAX_CUT_WORDS, MAX_CUT_SHARE = 40, 0.2
MAX_NEW_IMAGES = 3
MEND_WORDS = 8


def _crowding_images(plan: EditPlan, issues: list[dict]) -> set[int]:
    """Issues whose new images would replace an existing card or be one too many: suggestions only."""
    taken = [(o.at_word, o.until_word) for o in plan.overlays if o.asset]
    out, count = set(), 0
    for i, it in enumerate(issues):
        new = [(o["ids"][0], o["ids"][-1]) for o in it["ops"] if o["op"] == "add_image"]
        if not new:
            continue
        if count + len(new) > MAX_NEW_IMAGES or any(a <= d and c <= b for a, b in new for c, d in taken):
            out.add(i)
            continue
        count += len(new)
        taken += new
    return out


def _safe_retake_cuts(job: Job, issues: list[dict]) -> set[int]:
    """Issues whose cuts may be applied without asking: leftover takes only, each one a single
    unbroken stretch of speech, and together a small part of the video."""
    _, words = _load(job)
    kept = [w.id for w in words if not w.cut]
    pos = {wid: i for i, wid in enumerate(kept)}
    ok, total_cut = set(), 0
    for i, it in enumerate(issues):
        if it["kind"] != "retake":
            continue
        spans = [sorted(pos[x] for x in o["ids"] if x in pos) for o in it["ops"] if o["op"] == "cut"]
        n = sum(map(len, spans))
        if n > MAX_CUT_WORDS or any(s and s[-1] - s[0] + 1 != len(s) for s in spans):
            continue
        if total_cut + n > max(6, len(kept) * MAX_CUT_SHARE):
            continue
        total_cut += n
        ok.add(i)
    return ok


def apply_issues(job: Job, result: dict, indexes: list[int], label: str, save: bool = True) -> dict:
    """Apply the ops of the given issues as ONE undo step."""
    ops, applied = [], []
    for i in indexes:
        if 0 <= i < len(result["issues"]) and not result["issues"][i]["applied"]:
            ops += result["issues"][i]["ops"]
            applied.append(i)
    notes: list[str] = []
    if ops:
        before = len(history.entries(job))
        notes = ai_edit.apply_ops(job, ops, label)
        if len(history.entries(job)) > before and not (len(ops) == 1 and notes):
            for i in applied:
                result["issues"][i]["applied"] = True
    if save:
        job.save("review.json", result)
    return {"applied": [i for i in applied if result["issues"][i]["applied"]], "notes": notes}


def apply_one(job: Job, index: int) -> dict:
    if not job.has("review.json"):
        raise EditError("No review yet.")
    result = job.load("review.json", dict)
    if not (0 <= index < len(result["issues"])) or not result["issues"][index]["ops"]:
        raise EditError("That suggestion has nothing to apply.")
    out = apply_issues(job, result, [index], label=f"AI review: {result['issues'][index]['problem'][:50]}")
    if not out["applied"]:
        raise EditError("; ".join(out["notes"]) or "Couldn't apply that suggestion.")
    return out
