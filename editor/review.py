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

import base64
import json
import logging
import re
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path

import httpx

from editor import ai_edit, ff, history, llm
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

Look for, in priority order:
1. Lost content: real sentences cut by mistake (a retake rule removing the only good take, a cut mid-thought) -> restore.
2. Leftovers: retakes, false starts, "sorry"/"cut" cues, stutters or repeated lines still in the edit -> cut (cut the worse/earlier take, keep the final complete one).
3. Wrong captions: misheard words (the transcriber mangles Hinglish and brand names: "Humbet"->"hum baat", "Kanaya"->"ka naya", "ps five"->"PS5"), English translations of Hindi, wrong brand casing, anything in Devanagari (captions are always Roman letters) -> caption (one word id each; put merged words into one id).
4. Visual problems seen in the frames: one brand's logo while the speaker means a category ("AI tools") -> search_image with comma-separated names ("OpenAI, Claude, Gemini"); image card showing the wrong thing / a different brand than spoken / unreadable / covering the face or captions; a layout showing unrelated media; a screenshot shown at the wrong moment -> swap_image, search_image, remove_image, layout, remove_layout.
5. Hook: missing, misleading or weak -> hook.
Ignore the quality of the source footage itself (test patterns, lighting, camera) - judge only the editing.

Operations (fields that don't apply: ids = [], text = "", target = ""):
- cut / restore: ids = word ids.
- caption: ids = [one word id], text = corrected caption for that word ("" hides it: use for stray fragments of a word the transcriber split, after putting the full word on one id).
- hook: text = new hook (3-7 words, same language style).
- layout: ids = [first, last word id], text = cutaway|split|bubble|face, target = media clip id ("" for face).
- remove_layout: target = layout id.  zoom: ids = [first, last], text = "1.15".
- add_image: ids = [first, last], target = "logo" (text = brand, or comma-separated brands) | "photo" (text = image search) | screenshot clip id.
- swap_image / remove_image: target = card id.  search_image: target = card id, text = better search query.
- music: text = mood | "next" | "off" | "on".  music_volume: text = dB like "-24".

Return:
- summary: 1-2 sentences on the overall edit.
- score: 1-10 for how ready it is to upload.
- issues: concrete problems, each with t (output seconds), severity, kind ("retake" = leftover attempts, cues, false starts and stutters ONLY; never use it for shortening or removing real content), one-line problem description, and ops that fix it (empty if it needs the creator, e.g. a re-record).
Only report real problems; an empty list is fine. Use only ids that exist."""

# Op kinds applied without asking. Everything else becomes a one-click suggestion.
DEFAULT_AUTO = ["caption", "restore", "swap_image", "search_image", "remove_image",
                "remove_layout", "layout", "hook"]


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
        f"{c.id}: {c.role.value} {'landscape' if c.landscape else 'portrait'} file={Path(c.src).name}"
        + (f" note={c.note}" if c.note else "") for c in clips)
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
                         + (f" media={s.media}" if s.media else "") + (f" zoom={s.zoom:g}" if s.zoom > 1 else ""))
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
        f"Video length: {length:.1f}s\n\nClips:\n{clip_lines}\n\n"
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
    out = []
    for i, (t, why) in enumerate(times):
        p = dest / f"f{i:02d}_{t:05.1f}s.jpg"
        try:
            ff.run(["-ss", f"{t:.3f}", "-i", str(video), "-frames:v", "1",
                    "-vf", f"scale={width}:-2", "-q:v", "4", str(p)])
            out.append((t, why, p))
        except ff.FFmpegError as e:
            log.warning("frame at %.1fs failed: %s", t, e)
    return out


# ---- backends ------------------------------------------------------------------------------
def _extract_json(text: str) -> dict:
    text = text.strip()
    try:
        data = json.loads(text)
    except ValueError:
        m = re.search(r"\{.*\}", text, re.S)
        if not m:
            raise ValueError("no JSON object in reviewer output")
        data = json.loads(m.group(0))
    if isinstance(data, dict) and "issues" not in data:
        # CLI wrappers put the model's answer in a field.
        for key in ("response", "result", "text", "output", "content"):
            if isinstance(data.get(key), str):
                return _extract_json(data[key])
    llm._check_required(data, SCHEMA)
    return data


def agy_exe() -> str | None:
    """The Antigravity CLI: on PATH, or the installer's default per-user folder (a server
    started before the install doesn't see the new PATH yet)."""
    import os
    name = cfg().get("agy_command", "agy")
    found = shutil.which(name)
    if found:
        return found
    default = Path(os.environ.get("LOCALAPPDATA", "")) / "agy" / "bin" / "agy.exe"
    return str(default) if default.exists() else None


def run_agy(context: str, frames: list[tuple[float, str, Path]], workdir: Path) -> tuple[dict, str]:
    exe = agy_exe()
    if not exe:
        raise llm.LLMUnavailable("Antigravity CLI (agy) is not installed")
    c = cfg()
    (workdir / "context.md").write_text(context, encoding="utf-8")
    (workdir / "instructions.md").write_text(SYSTEM, encoding="utf-8")
    schema_file = workdir / "schema.json"
    schema_file.write_text(json.dumps(SCHEMA), encoding="utf-8")
    listing = "\n".join(f"- frames/{p.name}: t={t:.1f}s ({why})" for t, why, p in frames)
    prompt = ("You are reviewing a video edit. Read instructions.md and context.md in the current "
              f"folder, and open each of these preview frames to look at them:\n{listing}\n"
              "Then answer with the JSON object described in instructions.md. "
              "Do not edit, create or delete any files and do not run commands.")
    model = c.get("agy_model", "gemini-helium-medium")
    timeout = int(c.get("agy_timeout", 300))
    args = [exe, "-p", prompt, "--output-format", "json", "--json-schema", str(schema_file),
            "--print-timeout", f"{timeout}s", "--disable-slash-commands"]
    if model:
        args += ["--model", model]
    try:
        r = subprocess.run(args, cwd=workdir, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout + 30, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise llm.LLMUnavailable("Antigravity CLI timed out")
    if r.returncode != 0:
        raise llm.LLMUnavailable(f"Antigravity CLI exit {r.returncode}: {(r.stderr or r.stdout)[-300:]}")
    try:
        wrapper = json.loads(r.stdout)
        if isinstance(wrapper, dict) and wrapper.get("status") not in (None, "SUCCESS"):
            raise llm.LLMUnavailable(f"Antigravity CLI status {wrapper.get('status')}")
        return _extract_json(r.stdout), f"antigravity:{model or 'default'}"
    except ValueError as e:
        raise llm.LLMUnavailable(f"Antigravity CLI gave no usable JSON: {e}")


def run_gemini(context: str, frames: list[tuple[float, str, Path]]) -> tuple[dict, str]:
    key = secret("GEMINI_API_KEY")
    if not key:
        raise llm.LLMUnavailable("GEMINI_API_KEY is not set")
    content: list[dict] = [{"type": "text", "text": context + "\n\nPreview frames follow."}]
    for t, why, p in frames:
        content.append({"type": "text", "text": f"Frame at t={t:.1f}s ({why}):"})
        content.append({"type": "image_url", "image_url": {
            "url": "data:image/jpeg;base64," + base64.b64encode(p.read_bytes()).decode()}})
    errors = []
    for model in cfg().get("gemini_models", ["gemini-3-flash-preview", "gemini-flash-latest",
                                             "gemini-3.1-flash-lite"]):
        if errors and len(errors) > 1 and "timed out" in errors[-1].lower() and "timed out" in errors[-2].lower():
            break  # network trouble, not model trouble: stop burning time
        for attempt in range(2):
            try:
                r = httpx.post(
                    "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
                    headers={"Authorization": f"Bearer {key}"},
                    timeout=float(cfg().get("gemini_timeout", 90)),
                    json={"model": model, "temperature": 0.2,
                          **({"reasoning_effort": cfg().get("gemini_reasoning", "low")}
                             if cfg().get("gemini_reasoning", "low") else {}),
                          "messages": [{"role": "system", "content": SYSTEM},
                                       {"role": "user", "content": content}],
                          "response_format": {"type": "json_schema", "json_schema": {
                              "name": "edit_review", "schema": SCHEMA, "strict": False}}})
            except httpx.HTTPError as e:
                log.warning("Gemini %s failed: %r", model, e)
                errors.append(f"{model}: {e!r}")
                break
            if r.status_code in (429, 500, 503) and attempt == 0:
                time.sleep(4)
                continue
            if r.status_code != 200:
                log.warning("Gemini %s: HTTP %s %s", model, r.status_code, r.text[:150])
                errors.append(f"{model}: HTTP {r.status_code} {r.text[:150]}")
                break
            try:
                return _extract_json(r.json()["choices"][0]["message"]["content"]), f"gemini:{model}"
            except (KeyError, ValueError) as e:
                errors.append(f"{model}: {e}")
                break
    raise llm.LLMUnavailable("Gemini review failed: " + "; ".join(errors))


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


def _validated(job: Job, issues: list[dict]) -> list[dict]:
    clips, words = _load(job)
    plan = job.load("plan.json", EditPlan)
    out = []
    for it in issues:
        ops, notes = ai_edit.validate(
            [_normalize_op(o) for o in it.get("ops", [])], {w.id for w in words}, {c.id for c in clips},
            media_ids={c.id for c in clips if c.role != Role.talk},
            still_ids={c.id for c in clips if c.role == Role.still},
            seg_ids={s.id for s in plan.segments}, ov_ids={o.id for o in plan.overlays})
        # Same guard as the caption pass: a "fix" that matches a neighbouring word better than
        # its own word is a misalignment, not a correction.
        caps = [{"id": o["ids"][0], "text": o["text"]} for o in ops if o["op"] == "caption" and o["text"]]
        ok = aligned_displays(words, caps) if caps else {}
        bad = [o for o in ops if o["op"] == "caption" and o["text"] and ok.get(o["ids"][0]) != o["text"]]
        if bad:
            ops = [o for o in ops if o not in bad]
            notes.append(f"Dropped {len(bad)} caption change(s) that didn't match their word.")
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
        result["auto"] = apply_issues(
            job, result, [i for i, it in enumerate(issues) if it["ops"] and all(
                o["op"] in allowed or (o["op"] == "cut" and i in cuts_ok) for o in it["ops"])],
            label="AI review fixes", save=False)
    job.save("review.json", result)
    return result


MAX_CUT_WORDS, MAX_CUT_SHARE = 40, 0.2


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
        if len(history.entries(job)) > before:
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
