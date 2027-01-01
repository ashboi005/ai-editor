"""AI edit box: plain-language request -> a list of allowed operations -> applied deterministically.

The LLM never writes code or timestamps. It can only pick from the operations below,
referring to existing word / clip / layout / overlay ids; everything is validated before it
is applied, and the whole request is one undo step.
"""

from __future__ import annotations

import logging
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from editor import agy, camera, cast, edits, fonts, history, llm, people, pool, reframe, sfx, transcribe
from editor import music as music_mod
from editor.clean import split_phrases
from editor.config import settings
from editor.edits import FRAMES, EditError, _load
from editor.job import Job
from editor.models import CAPTION_OUTLINES, CAPTION_PLACES, CAPTION_SIZES, CAPTION_STYLES, LAYOUTS, PACES, ZOOM_STYLES, EditPlan, Look, Role
from editor.pipeline import latest_output, load_assets, plan_from_words
from editor.timeline import place_words, total
from editor.zoom import MAX_ZOOM, parse_focus

log = logging.getLogger(__name__)

OPS = ["cut", "restore", "caption", "frame", "hook", "layout", "zoom", "remove_zoom", "remove_layout",
       "add_image", "swap_image", "enlarge_image", "search_image", "remove_image", "move_image", "music", "music_volume", "echo",
       "add_sound", "remove_sound", "reframe",
       "caption_style", "pace", "show", "who", "name", "pause", "camera", "listen", "unsupported"]
WORD_OPS = ("cut", "restore", "caption", "frame")

SCHEMA = {
    "type": "object",
    "properties": {
        "ops": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "op": {"type": "string", "enum": OPS},
                    "ids": {"type": "array", "items": {"type": "integer"}},
                    "text": {"type": "string"},
                    "target": {"type": "string"},
                },
                "required": ["op", "ids", "text", "target"],
                "additionalProperties": False,
            },
        },
        "reply": {"type": "string"},
    },
    "required": ["ops", "reply"],
    "additionalProperties": False,
}

SYSTEM = """You are the edit assistant inside a short-form video editor. The user asks for a change in English or Hinglish; you answer ONLY with operations from this list.

Words:
- cut: remove words. ids = word ids to remove ("remove the part about X", "cut the first sentence").
- pause: shorten the pause after a word without losing a word. ids = [the word before the pause, the word after it].
- restore: bring back removed words. ids = word ids currently CUT.
- caption: change how ONE word appears in captions. ids = [word id], text = new caption text ("" hides that word's caption, e.g. stray letters of a misheard word). Audio doesn't change.
- listen: the captions of a line don't match what is said and the right words aren't known from the request ("Riya's captions are all wrong here"). ids = [first, last word id]. Software then listens to that line again and rewrites its captions; never make up the words yourself. Lines you restore are checked this way by themselves.
- caption_style: how ALL captions look. text = "<style> <#RRGGBB> <size> font=<id> weight=<number> outline=<outline> caps=<on|off>", leave out what shouldn't change. styles: highlight = 1-3 words, the spoken one coloured | plain = 1-3 words that just appear, one colour | single = one big word at a time | pop = words pop in one by one. size: xs | s | m | l | xl. {fonts} Example: "single #FFFFFF l", "font=bebas outline=thick".
- pace: how much of the pauses between words stays in the whole video. text = relaxed | normal | snappy.
- hook: set the on-screen title shown in the first seconds. text = the hook ("" removes it).
Picture:
- frame: how a talk clip is framed. target = clip id, text = "fill" (crop) | "fitblur" (whole frame over blur) | "speaker" (cropped to whoever is talking; only when People are listed). Also for b-roll and screenshots shown full screen ("make the gameplay fill the screen" = fill).
- reframe: keep the speaker equally big and in the same place through a whole clip, for recordings where the camera or the chair moved ("the framing keeps changing", "crop it so my lower half isn't visible", "zoom in for the entire video"). It is a crop for all of the clip, so never use zoom for that. target = clip id | "" (all talking clips, unless one is meant). text = even (only evens it out, as little zoom as possible) | body (down to the lap) | waist (from about the waist up, the usual choice) | head (head and shoulders) | off (as recorded).
- show: crop the picture to one person while words are spoken, whoever says them ("show Riya's reaction here"). ids = [first, last word id], target = person id | "all" (the whole picture, everyone) | "" (back to normal).
- camera: camera cuts for the whole call, chosen automatically: the picture stays on whoever talks and now and then cuts to someone reacting or to everyone ("show more reactions", "don't stay on one person the whole time", "only the speaker"). text = none | some | lots. For one certain moment use show instead.
- who: correct who says words ("this line is Riya, not Kabir"). ids = every word id, target = person id.
- name: name a person ("person 2 is Rahul"). target = person id, text = the name.
- layout: show user media while words are spoken. ids = [first word id, last word id], text = cutaway | split | bubble | face, target = media clip id (a screenshot or screen recording; "" for face). cutaway = media full screen; split = media top, speaker bottom; bubble = media full screen + speaker in a circle; face = back to just the speaker (removes layouts on those words). A video can begin at a later moment: text = "<layout> <second of the video>", e.g. "cutaway 12.5".
- zoom: zoom the picture while words are spoken. ids = [first, last word id]. text = "<factor> <style>", target = where to zoom.
  factor: 1.1 subtle, 1.2 normal, 1.35 strong, up to 2.5 to crop in on a detail. style: smooth = glides in within half a second, holds, glides out (the default: use it unless something else is asked for) | impact = fast punch-in with energy ("impact zoom", "punch in", "zoom hard on this word") | slow_in = slow push in over the words | slow_out = starts close, slowly pulls out | cut = jumps in instantly and holds (only when asked for an instant/hard zoom, and for "crop to ...").
  target: "" = the speaker's face | "find: <thing>" = anything visible in the picture, described in English so that it can't be mixed up ("find: the red car on the left"); software then looks for it and picks a fitting factor (use this whenever a thing is asked for; never say you can't see it) | a person id (p1, p2...) = that person's tile | "center" | "top left", "bottom right" etc. | "x,y" = the point to bring to the middle, as fractions of the picture itself from its top left, e.g. "0.75,0.3" (look at the preview frames to find it; blurred bars around a landscape video don't count as picture). Works on the speaker and on screenshots/recordings shown on those words; the layout stays.
  Impact zooms work best on 1-6 words, slow ones on a whole sentence. Requesting a zoom where one exists replaces it. Asked for several ("zoom on the important words"), choose the most emphatic moments, at most one every ~5 s.
- remove_zoom: take zooms away. ids = [first, last word id] of the stretch; for "remove all zooms" use the first and last word id of the transcript. Screenshots and recordings stay on screen.
- remove_layout: target = layout id (s1, s2...).
Image cards (small pictures that pop up):
- add_image: ids = [first, last word id while it shows], target = "logo" (brand logo, text = brand name only; several logos in one card: comma-separated, "OpenAI, Claude, Gemini") or "photo" (text = specific image search like "PS6 console render") or a screenshot clip id (text = "").
- swap_image: show another picture on an existing card. target = overlay id (o1, o2...), text = the clip id of one of the creator's own images (i1, i2...) or screenshots, or "" for the next already-found option.
- search_image: find different images. target = overlay id, text = new search query (for a logo card, comma-separated names show several logos).
- enlarge_image: show the picture of an existing card large instead of small ("I can't read it", "make it bigger", "full screen"). target = overlay id, text = cutaway (full screen, the default) | split (the half above the speaker; for landscape pictures only).
- remove_image: target = overlay id.
- move_image: show an existing card on other words. target = overlay id, ids = [first, last word id].
The creator's image box: clips with ids i1, i2... are images they picked by hand; "shows" says what is in each. "My images", "the photos I uploaded" or a file name mean these. Whenever pictures are to be added, changed or found, take a fitting one from the box before searching the web: swap_image with its id on the card that is there, add_image with its id as target, or, for something to read (headline, web page, chart, table, app screenshot, post), layout with its id on 2.5-5 s of words (remove_image a card on the same words). Things to read are never small cards, because nobody can read them there: cutaway, or split only for landscape ones when the face matters. If one that's already there is too small, use layout cutaway on the same words (or enlarge_image for a card). The layout op zooms in on the headline or number by itself, as far as it fits the screen, also when it is given again for a picture that's already there; so don't add zooms for that and don't promise a zoom. Only when a certain other spot is asked for, add a zoom on the same words, e.g. text "auto smooth", target "find: the $554.99 price". Each at the words it belongs to, each once; say in reply which ones fit nowhere.
The creator's b-roll: clips with ids v1, v2... are videos they added to put over their voice; they play without sound. "shows" says what happens in them and when. "The gameplay clip", "my b-roll", "the video I uploaded" or a file name mean these. Put them on screen with layout (cutaway unless split, bubble, "with me in the corner" or similar is asked for).
- From where to where: when the request says from which part up to which part ("from 'Streamer xQc' until 'reset hone ka wait'", "yahan se leke recharge tak", "from 0:12 to 0:20", "till the end", "on the whole Jio part"), ids = [the first word of the first part, the LAST word of the last part], both included. Cover all of it with one op, however long; never shorten it or stop at a sentence end before. Seconds are output seconds of the transcript. If the words occur several times, take the kept ones that fit the request. Wording is often approximate or misspelled: find the line that is meant.
- Only a beginning is given: cover that sentence or thought. No place is given: pick the words it fits best.
- Which moment of the video: if one is asked for ("the part where he wins", "from 10 seconds in"), or if one clearly fits the words better, begin there. Otherwise begin at 0. A video shorter than the words starts over by itself; that is fine when the creator asked for that range.
- Several videos over one part: one op each, right after one another without a gap. To make one that's already there longer, shorter or move it, use layout again with the new range and the same second it began at, and layout face on words it should leave.
Music:
- music: text = the exact file name of a track in the music library | a mood from the available list (switch to a track of that mood) | "next" (another track) | "off" | "on". When the user mentions music they added, or a song by name, use its file name.
- echo: text = "on" = less room echo / reverb in the voice, "off" = the voice as recorded. The music isn't touched.
- music_volume: text = level in dB under the voice, from -40 (very quiet) to -6 (loud); default is -16. "quieter" = current-4, "louder" = current+4.
Sound effects ("Sound effects library" lists them, "Sound effects in the video" those already in it):
- add_sound: ids = [the word whose beginning it plays on], target = the exact file name, text = louder or quieter than usual in dB ("" = as usual, "-6" = quieter). Asked to put them in where they fit: on pictures coming in, zooms, punchlines and reveals, about one every 8 s, going by what each one is for, never two within 1.5 s. If the one that's asked for isn't in the library, use unsupported and say it can be added on the Sounds page.
- remove_sound: target = sound id (e1, e2...).
- unsupported: the request needs something not available (changing the order of sentences, animations other than zooms, colour grading, footage that isn't among the clips, the sound of b-roll, text other than captions/hook). text = short explanation. Don't approximate it with other ops.

Takes: creators record the same line several times. "Lines as recorded" lists everything that was said in recording order, including lines that are CUT, so takes of one line sit near each other with similar wording. For "keep the second take instead of the third":
1. Find all takes of that line (count only real attempts, in recorded order; broken-off ones and "sorry"/"cancel"/"retake" remarks are not good takes, but the creator may count them, so go by their description).
2. restore EVERY cut word of the wanted take, first to last, so it plays as a complete sentence (leave out only "um"-type fillers).
3. cut EVERY kept word of the other takes of that line. The line must play exactly once.
4. Read the result with the lines before and after it: it must flow with nothing missing or said twice.
5. Image cards and layouts on words you cut disappear. If the restored take names the same thing, move_image the card there (or layout again).
6. If the restored words' captions are misheard but the other take shows the right spelling, fix them with caption.

If the request says "this", "here" or "yeh wala", it means the selected words if there are any, else what plays at the playhead. Earlier messages show what "it" or "the other one" refers to. If it's truly unclear which part is meant, change nothing and ask one short question in reply.

Transcript lines are: id<TAB>[clip, and who says it if known]<TAB>t=<output seconds or CUT><TAB>caption text. Output seconds are positions in the current edit ("first 5 seconds" = kept words with t < 5).

Write all caption and hook text in Roman letters, never Devanagari.
Fields that don't apply to an op: ids = [], text = "", target = "".
Keep edits minimal and precise; never touch things the user didn't ask about.
reply: one short sentence telling the user what you changed (same language style they used)."""


# A finished video that only gets captions (subtitles.py): nothing but the captions can change.
CAPTION_OPS = ("cut", "restore", "caption", "caption_style", "unsupported")
CAPTION_SYSTEM = """You are the caption assistant for a finished video. Only its captions can change, never the video, its sound or its timing. The user asks for a change in English or Hinglish; you answer ONLY with operations from this list.

- caption: change how ONE word appears. ids = [word id], text = the new text. To fix a word everywhere, return one op per place it occurs. To change a whole line, change its words one by one; an op may hold several words if the new line is longer, and "cut" hides words it no longer needs.
- cut: hide the captions of these words (the sound stays). ids = word ids.
- restore: show hidden captions again. ids = word ids.
- caption_style: how ALL captions look. text = "<style> <#RRGGBB> <size> <place> font=<id> weight=<number> outline=<outline> caps=<on|off>", leave out what shouldn't change. styles: highlight = a few words, the spoken one coloured | plain = a few words that just appear, one colour | single = one big word at a time | pop = words pop in one by one. size: xs | s | m | l | xl. place: top | middle | bottom | usual. {fonts} Example: "single #FFFFFF l bottom".
- unsupported: anything else (cutting the video, zooms, images, music, changing the language of all captions: that one is the "Captions in" menu on the page). text = short explanation.

Transcript lines are: id<TAB>t=<seconds or HIDDEN><TAB>caption text. "this" or "here" means the selected words if there are any, else what plays at the playhead.
{script}
Fields that don't apply to an op: ids = [], text = "", target = "".
Never touch captions the user didn't ask about.
reply: one short sentence telling the user what you changed (same language style they used)."""
CAPTION_SCRIPT = {"hinglish": "Write Hindi words in Roman letters, never Devanagari.", "english": "The captions are in English.",
                  "hindi": "Write Hindi words in Hindi script (Devanagari) and English words in English letters."}


def _caption_context(job: Job, plan: EditPlan) -> str:
    _, words = _load(job)
    placed = {p.word.id: p for p in place_words(words, plan.ranges)}
    rows = "\n".join(f"{w.id}\t{'t=' + format(placed[w.id].start, '.1f') if w.id in placed else 'HIDDEN'}\t{w.shown}" for w in words)
    look = plan.look
    return f"{_look_line(look)} {look.place or 'usual'}\n\nTranscript:\n{rows}"


def _context(job: Job) -> str:
    clips, words = _load(job)
    plan = job.load("plan.json", EditPlan)
    placed = {p.word.id: p for p in place_words(words, plan.ranges)}
    amap = load_assets(job)
    found = people.load(job)
    folk = "\n".join(f"{i}: {n}" for i, n in people.names(job, found).items()) if found else "(not known; \"Find people\" on the page looks for them)"

    def by(w) -> str:
        return f"[{w.clip} {w.who}]" if w.who else f"[{w.clip}]"
    clip_lines = "\n".join(
        f"{c.id}: {c.role.value} frame={c.frame} {'landscape' if c.landscape else 'portrait'}"
        + pool.line(c) for c in clips)
    seg_lines = "\n".join(
        f"{s.id}: words {s.from_word}-{s.to_word} {s.layout}"
        + (f" media={s.media}" if s.media else "") + (f" beginning at second {s.media_start:.1f} of it" if s.media_start else "")
        + (f" show={s.show}{' (automatic camera cut)' if s.auto else ''}" if s.show else "")
        + (f" zoom={s.zoom:g} {s.zoom_style} at={s.zoom_at or 'face'}" if s.zoom > 1 else "")
        for s in plan.segments) or "(none)"
    ov_lines = "\n".join(
        f"{o.id}: words {o.at_word}-{o.until_word} {o.kind} query='{o.query}' "
        f"showing={(amap[o.asset].title[:50] if o.asset in amap else 'nothing')!r} "
        f"options={len(o.candidates)} position={o.position}"
        for o in plan.overlays) or "(none)"
    m = plan.music
    music_line = (f"{'on' if m.enabled else 'off'}, track={m.track}, mood={m.mood}, volume={m.volume_db:g} dB"
                  if m else "off")
    sound_lines = "\n".join(f"{p.sound.id}: {p.effect.file} at t={p.at:.1f}" for p in sfx.placed(plan)) or "(none)"
    library = "\n".join(f"- {t.file} (mood {t.mood}, energy {t.energy}, {t.duration:.0f}s)"
                        for t in music_mod.refresh()[:60]) or "(empty)"
    word_lines = "\n".join(
        f"{w.id}\t{by(w)}\t{'t=' + format(placed[w.id].start, '.1f') if w.id in placed else 'CUT'}\t{w.shown}"
        for w in words)
    # Phrases of the raw recording, cut or not: this is where alternative takes are visible.
    state = {w.id: w for w in words}
    lines = []
    for ph in split_phrases([w.model_copy(update={"cut": False}) for w in words], 0.6):
        ids = [w.id for w in ph.words]
        cut = [state[i] for i in ids if state[i].cut]
        how = ("KEPT" if not cut else f"CUT ({cut[0].reason})" if len(cut) == len(ids)
               else f"PARTLY CUT (words {', '.join(str(w.id) for w in cut)})")
        lines.append(f"words {ids[0]}-{ids[-1]} {by(ph.words[0])} {how}: {' '.join(w.shown for w in ph.words)}")
    take_lines = "\n".join(lines)
    return (f"Clips:\n{clip_lines}\n\nPeople:\n{folk}\n\nLayouts:\n{seg_lines}\n\nImage cards:\n{ov_lines}\n\n"
            f"Music: {music_line}\nAvailable music moods: {', '.join(music_mod.moods()) or '(library empty)'}\n"
            f"Music library:\n{library}\n\nSound effects library:\n{sfx.listing() or '(empty)'}\n"
            f"Sound effects in the video:\n{sound_lines}\n\n"
            f"{_look_line(plan.look)}\nPace: {plan.pace}\nEcho reduction: {'on' if plan.dry else 'off'}\n"
            f"Hook text: {plan.hook_text or '(none)'}\n\nLines as recorded:\n{take_lines}\n\n"
            f"Transcript:\n{word_lines}")


def validate(ops: list[dict], word_ids: set[int], clip_ids: set[str], *,
             media_ids: set[str] = frozenset(), still_ids: set[str] = frozenset(),
             seg_ids: set[str] = frozenset(), ov_ids: set[str] = frozenset(),
             person_ids: set[str] = frozenset()) -> tuple[list[dict], list[str]]:
    """Drop anything malformed. Returns (valid ops, notes about rejected/unsupported ones)."""
    good, notes = [], []
    for op in ops:
        kind = op.get("op")
        ids = [i for i in op.get("ids", []) if isinstance(i, int) and i in word_ids]
        text = str(op.get("text", "")).strip()
        target = str(op.get("target", "")).strip()
        if kind in ("cut", "restore") and ids:
            good.append({"op": kind, "ids": ids})
        elif kind == "caption" and len(ids) == 1:
            # Empty text hides that word's caption (the audio stays).
            good.append({"op": kind, "ids": ids, "text": text})
        elif kind == "frame" and target in clip_ids and text in FRAMES and (text != "speaker" or person_ids):
            good.append({"op": kind, "target": target, "text": text})
        elif kind == "hook":
            good.append({"op": kind, "text": text})
        elif (kind == "layout" and ids and (m := re.fullmatch(r"(\w+)(?:\s+(\d+(?:\.\d+)?)\s*s?)?", text)) and m[1] in LAYOUTS
              and (m[1] == "face" or target in media_ids)):
            good.append({"op": kind, "ids": [min(ids), max(ids)], "text": m[1], "target": target, "start": float(m[2] or 0)})
        elif kind == "listen" and ids:
            good.append({"op": kind, "ids": [min(ids), max(ids)]})
        elif kind == "pause" and len(set(ids)) > 1:
            good.append({"op": kind, "ids": [min(ids), max(ids)]})
        elif kind == "show" and ids and (target in person_ids or target in ("", "all")):
            good.append({"op": kind, "ids": [min(ids), max(ids)], "target": target})
        elif kind == "camera" and text.lower() in ("none", "some", "lots") and person_ids:
            good.append({"op": kind, "text": text.lower()})
        elif kind == "who" and ids and target in person_ids:
            good.append({"op": kind, "ids": ids, "target": target})
        elif kind == "name" and text and target in person_ids:
            good.append({"op": kind, "target": target, "text": text})
        elif kind == "zoom" and ids and (target in person_ids or re.match(r"find:\s*\S", target, re.I)):
            style = next((x for x in ZOOM_STYLES if x in text.lower().replace(" ", "_").replace("-", "_")), "smooth")
            good.append({"op": kind, "ids": [min(ids), max(ids)], "target": target, "text": f"auto {style}"})
        elif kind == "zoom" and ids:
            m = re.search(r"\d+(\.\d+)?", text)
            if not m:
                notes.append("Skipped a zoom without a number.")
                continue
            factor = float(m.group()) / (100 if float(m.group()) >= 100 else 1)   # "120%" -> 1.2
            style = next((x for x in ZOOM_STYLES if x in text.lower().replace(" ", "_").replace("-", "_")), "smooth")
            try:
                parse_focus(target)
            except ValueError:
                target = ""
            good.append({"op": kind, "ids": [min(ids), max(ids)], "target": target,
                         "text": f"{max(1.05, min(MAX_ZOOM, factor)):.2f} {style}"})
        elif kind == "remove_zoom" and ids:
            good.append({"op": kind, "ids": [min(ids), max(ids)]})
        elif kind == "remove_layout" and target in seg_ids:
            good.append({"op": kind, "target": target})
        elif kind == "add_image" and ids and ((target in ("logo", "photo") and text) or target in still_ids):
            good.append({"op": kind, "ids": [min(ids), max(ids)], "text": text, "target": target})
        elif kind == "move_image" and target in ov_ids and ids:
            good.append({"op": kind, "target": target, "ids": [min(ids), max(ids)]})
        elif kind == "swap_image" and target in ov_ids and text in still_ids:
            good.append({"op": kind, "target": target, "text": text})
        elif kind == "enlarge_image" and target in ov_ids:
            good.append({"op": kind, "target": target, "text": "split" if text == "split" else "cutaway"})
        elif kind in ("swap_image", "remove_image") and target in ov_ids:
            good.append({"op": kind, "target": target})
        elif kind == "search_image" and target in ov_ids and text:
            good.append({"op": kind, "target": target, "text": text})
        elif kind == "caption_style" and (look := _look(text)):
            good.append({"op": kind, "text": text, "look": look})
        elif kind == "pace" and text.lower() in PACES:
            good.append({"op": kind, "text": text.lower()})
        elif kind == "echo" and text.lower() in ("on", "off"):
            good.append({"op": kind, "text": text.lower()})
        elif kind == "add_sound" and ids and (effect := sfx.find(target)):
            m = re.search(r"-?\d+(\.\d+)?", text)
            good.append({"op": kind, "ids": ids[:1], "target": effect.file, "text": m.group() if m else ""})
        elif kind == "remove_sound" and target:
            good.append({"op": kind, "target": target})
        elif kind == "reframe" and text.lower() in ("off", "even", *reframe.PRESETS) and (not target or target in clip_ids):
            good.append({"op": kind, "target": target, "text": text.lower()})
        elif kind in ("music", "music_volume") and text:
            good.append({"op": kind, "text": text})
        elif kind == "unsupported":
            notes.append(text or "That isn't supported yet.")
        else:
            notes.append(f"Skipped an invalid '{kind}' operation.")
    return good, notes


def _look(text: str) -> dict:
    """"single #FFFFFF l" -> {"style": "single", "color": "#FFFFFF", "size": "l"}"""
    out = {}
    for part in text.replace(",", " ").split():
        if part.lower() in CAPTION_STYLES:
            out["style"] = part.lower()
        elif re.fullmatch(r"#[0-9A-Fa-f]{6}", part):
            out["color"] = part.upper()
        elif part.lower() in CAPTION_SIZES:
            out["size"] = part.lower()
        elif part.lower() in CAPTION_PLACES or part.lower() == "usual":
            out["place"] = part.lower().replace("usual", "")
        elif "=" in part:
            k, v = part.lower().split("=", 1)
            if k == "font" and fonts.faces(v):
                out["font"] = v
            elif k == "weight" and v.isdigit():
                out["weight"] = max(100, min(900, int(v)))
            elif k == "outline" and v in CAPTION_OUTLINES:
                out["outline"] = v
            elif k == "caps" and v in ("on", "off"):
                out["caps"] = v == "on"
    return out


def _font_list(hindi: bool = False) -> str:
    listed = ", ".join(f"{f['id']} ({f['name']}: {'/'.join(str(w['weight']) for w in f['weights'])})"
                       for f in fonts.listing() if f["hindi"] in (("also", "only") if hindi else ("", "also")))
    return f"Fonts, with the thicknesses each has: {listed}. outline: {' | '.join(CAPTION_OUTLINES)}. caps: ALL CAPITALS or not."


def _look_line(look: Look) -> str:
    return (f"Captions: {look.style} {look.color} {look.size} font={look.font} weight={look.weight} outline={look.outline} "
            f"caps={'on' if look.caps else 'off'}")


def _volume(text: str, current: float) -> float:
    t = text.lower()
    if any(k in t for k in ("quiet", "lower", "down", "soft")):
        return current - 4
    if any(k in t for k in ("loud", "up", "higher")):
        return current + 4
    return float(t.replace("db", "").strip())


def _apply_one(job: Job, op: dict) -> list[str] | None:
    kind, text, target = op["op"], op.get("text", ""), op.get("target", "")
    if kind == "hook":
        edits.set_hook(job, text)
    elif kind == "caption_style":
        edits.set_look(job, **op["look"])
    elif kind == "pace":
        edits.set_pace(job, text)
    elif kind == "echo":
        edits.set_dry(job, text == "on")
    elif kind == "layout":
        edits.set_layout(job, *op["ids"], text, media=target or None, media_start=op.get("start", 0.0), closeup=True)
        clips, words = _load(job)
        c = next((c for c in clips if c.id == target and c.pool and c.role == Role.broll), None)
        if c and text != "face" and (span := edits.span_of(job.load("plan.json", EditPlan), words, *op["ids"])) > c.duration + 0.3:
            return [f"{c.src} is {c.duration:.0f} s long and that part is {span:.0f} s, so the video repeats."]
    elif kind == "zoom":
        factor, style = text.split()
        if factor == "auto":
            if op.get("missing"):
                raise EditError(op["missing"])
            try:
                cast.zoom_to(job, *op["ids"], box=op.get("box"), person="" if op.get("box") else target, style=style)
            except cast.Fits:
                pass        # large enough is what was wanted
            return
        edits.set_zoom(job, *op["ids"], float(factor), style, target)
    elif kind == "remove_zoom":
        edits.set_zoom(job, *op["ids"], 1.0)
    elif kind == "pause":
        edits.tighten(job, *op["ids"], op.pop("heard", None))
    elif kind == "show":
        cast.show(job, *op["ids"], target)
    elif kind == "listen":
        if op.get("missing"):
            raise EditError(op.pop("missing"))
        return edits.recaption(job, op.pop("heard"))
    elif kind == "camera":
        camera.remix(job, text)
    elif kind == "who":
        cast.assign(job, op["ids"], target)
    elif kind == "name":
        cast.rename(job, target, text)
    elif kind == "remove_layout":
        edits.remove_segment(job, target)
    elif kind == "add_image":
        if target in ("logo", "photo"):
            edits.add_overlay(job, *op["ids"], target, query=text)
        else:
            edits.add_overlay(job, *op["ids"], "image", media=target)
    elif kind == "enlarge_image":
        pool.enlarge(job, target, text)
    elif kind == "swap_image" and text:
        edits.use_media(job, target, text)
    elif kind == "swap_image":
        edits.next_asset(job, target)
    elif kind == "search_image":
        edits.requery(job, target, text)
    elif kind == "move_image":
        edits.update_overlay(job, target, at_word=op["ids"][0], until_word=op["ids"][1])
    elif kind == "remove_image":
        edits.remove_overlay(job, target)
    elif kind == "music":
        t = text.lower()
        if t == "off":
            edits.set_music(job, enabled=False)
        elif t == "on":
            edits.set_music(job, enabled=True)
        elif t == "next":
            edits.set_music(job, next_track=True)
        elif t not in music_mod.moods() and (track := music_mod.find(text)):
            edits.set_music(job, track=track.file)
        else:
            edits.set_music(job, mood=text)
    elif kind == "add_sound":
        edits.add_sound(job, target, word=op["ids"][0], volume_db=float(text or 0))
    elif kind == "remove_sound":
        edits.remove_sound(job, target)
    elif kind == "reframe":
        edits.set_framing(job, text, clip_id=target)
    elif kind == "music_volume":
        plan = job.load("plan.json", EditPlan)
        current = plan.music.volume_db if plan.music else -16.0
        try:
            vol = _volume(text, current)
        except ValueError:
            raise EditError(f"Didn't understand volume '{text}'.")
        edits.set_music(job, volume_db=vol)


def look_up(job: Job, ops: list[dict]) -> None:
    """Find the things zooms ask for in the picture, and listen again where a pause hides inside of
    a word, before anything is changed or locked."""
    clips, words = _load(job) if any(o["op"] in ("pause", "restore", "listen") for o in ops) else ([], [])
    # Words the AI left out never had their captions checked. Where the transcriber was guessing,
    # bringing them back would show its guess.
    typed = {i for o in ops if o["op"] == "caption" for i in o["ids"]}
    back = {i for o in ops if o["op"] == "restore" for i in o["ids"]}
    ops += [{"op": "listen", "ids": [ws[0].id, ws[-1].id], "also": True} for ws in edits.lines_of(words, back)
            if edits.shaky(ws) and not typed & {w.id for w in ws} and not any(w.display is not None for w in ws)][:3]
    for o in [o for o in ops if o["op"] == "listen"]:
        try:
            o["heard"] = edits.listen(job, [w.id for w in words if o["ids"][0] <= w.id <= o["ids"][1] and (not w.cut or w.id in back)])
        except EditError as e:
            if o.pop("also", False):        # nobody asked for it
                ops.remove(o)
            else:
                o["missing"] = str(e)
    for o in ops:
        w = next((w for w in words if o["op"] == "pause" and w.id >= o["ids"][0] and not w.cut), None)
        if w and edits.long_word(w):
            o["heard"] = transcribe.hear_again(job, next(c for c in clips if c.id == w.clip), w.start - 2, w.end + 1.5)

    def one(op: dict) -> None:
        try:
            # What this request puts on those words is what will be on screen there.
            new = next((o for o in reversed(ops) if o["op"] == "layout" and o["text"] != "face" and o["ids"][0] <= op["ids"][0] <= o["ids"][1]), {})
            op["box"] = list(cast.look_for(job, op["target"].split(":", 1)[1], *op["ids"], new.get("target", ""), new.get("start", 0.0)))
        except EditError as e:
            op["missing"] = str(e)
    with ThreadPoolExecutor(3) as pool:
        list(pool.map(one, [o for o in ops if o["op"] == "zoom" and o["target"].lower().startswith("find:")]))


def apply_ops(job: Job, ops: list[dict], label: str) -> list[str]:
    """Apply validated ops as ONE undo step. Returns notes for ops that couldn't be applied
    (e.g. no usable images found); the rest still go through."""
    notes: list[str] = []
    look_up(job, ops)
    with job.lock, history.batch(job, label):
        word_ops = [o for o in ops if o["op"] in WORD_OPS]
        if word_ops:
            clips, words = _load(job)
            by_id = {w.id: w for w in words}
            history.snapshot(job, label)
            for op in word_ops:
                if op["op"] == "cut":
                    for i in op["ids"]:
                        by_id[i].cut, by_id[i].reason = True, "manual"
                elif op["op"] == "restore":
                    for i in op["ids"]:
                        by_id[i].cut, by_id[i].reason = False, None
                elif op["op"] == "caption":
                    by_id[op["ids"][0]].display = op["text"]
                elif op["op"] == "frame":
                    next(c for c in clips if c.id == op["target"]).frame = op["text"]
            edits.forget_trims(job, words, *({i for o in word_ops if o["op"] == k for i in o["ids"]} for k in ("cut", "restore")))
            job.save("words.json", words)
            job.save("clips.json", clips)
            plan = plan_from_words(job, clips, words)
            if edits.follow_retake(plan, words, {i for o in word_ops if o["op"] == "cut" for i in o["ids"]}):
                job.save("plan.json", plan)
        for op in ops:
            if op["op"] in WORD_OPS:
                continue
            try:
                notes += _apply_one(job, op) or []
            except EditError as e:
                notes.append(str(e))
    return notes


CHAT_KEEP = 20


def chat(job: Job) -> list[dict]:
    return job.load("chat.json", list) if job.has("chat.json") else []


def _request(job: Job, prompt: str, selected: list[int], playhead: float | None) -> str:
    """The user's words plus what they're looking at and what was said before."""
    clips, words = _load(job)
    parts = []
    past = chat(job)[-6:]
    if past:
        parts.append("Earlier messages (oldest first):\n" + "\n".join(
            f"- creator: {m['prompt']}\n  you: {m['reply']}" + (f" [{m['did']}]" if m.get("did") else "") for m in past))
    by_id = {w.id: w for w in words}
    sel = [i for i in selected if i in by_id]
    if sel:
        parts.append(f"Selected words: ids {sel[0]}-{sel[-1]}: \"{' '.join(by_id[i].shown for i in sel[:60])}\"")
    if playhead is not None:
        plan = job.load("plan.json", EditPlan)
        now = [p.word for p in place_words(words, plan.ranges) if abs(p.start - playhead) < 1.5]
        if now:
            parts.append(f"Playhead: {playhead:.1f}s, around words {now[0].id}-{now[-1].id}")
    parts.append(f"Request: {prompt}")
    return "\n\n".join(parts)


def _ask(job: Job, request: str, schema: dict = SCHEMA, answer: str = "{ops, reply}", also: str = "") -> tuple[dict, str]:
    """Antigravity on the user's sign-in (it also sees preview frames), else the API models."""
    c = settings().get("ai_box") or {}
    now = job.load("plan.json", EditPlan)
    system = CAPTION_SYSTEM.replace("{script}", CAPTION_SCRIPT[now.language]) if now.language else SYSTEM
    system = system.replace("{fonts}", _font_list(now.language == "hindi"))
    system += also
    context = f"{_caption_context(job, now) if now.language else _context(job)}\n\n{request}"
    if c.get("use_agy", True) and agy.exe():
        from editor import review  # late import: review builds on this module
        work = job.dir / "review" / "ask"
        frames = []
        video = latest_output(job, "preview")
        # After edits on the timeline the preview is an older cut: its frames would mislead.
        if video is not None and not now.language and job.status().get("preview_version") in (None, now.version):
            plan = job.load("plan.json", EditPlan)
            _, shots = review.build_context(job)
            try:
                frames = review.extract_frames(video, review.frame_times(total(plan.ranges), shots, 4, 10),
                                               work / "frames", 360)
            except Exception as e:  # noqa: BLE001 - frames are a bonus
                log.warning("No preview frames for the AI box: %s", e)
        listing = "\n".join(f"- frames/{p.name}: t={t:.1f}s ({why})" for t, why, p in frames)
        try:
            data, used = agy.ask(
                "Read instructions.md, then context.md, both in the current folder. The request is at the end of "
                f"context.md. Answer with the JSON object {answer} using only the operations in instructions.md."
                + (f"\nOnly if the request is about how something looks, open the preview frames it concerns:\n{listing}"
                   if listing else ""),
                system, context, schema, work, model=c.get("agy_model", "gemini-helium-high"),
                timeout=int(c.get("agy_timeout", 240)), urgent=True)
            if "ops" in data:
                data["ops"] = [review._normalize_op(o) for o in data["ops"]]
            return data, used
        except llm.LLMUnavailable as e:
            log.warning("Antigravity failed for the AI box, using the API models: %s", e)
    return llm.complete_json(system, context, schema, "edit_ops")


def _what_changed(before: list, after: list, captions_only: bool = False) -> str:
    """Plain summary of the words that went out and came back, straight from the data."""
    old = {w.id: w for w in before}

    def quote(ws) -> str:
        text = [w.shown for w in ws if w.shown]
        return " ".join(text) if len(text) <= 16 else " ".join(text[:8]) + " … " + " ".join(text[-5:])
    out = [w for w in after if w.cut and not old[w.id].cut]
    back = [w for w in after if not w.cut and old[w.id].cut]
    bits = []
    if back:
        bits.append(f"{'Showing again' if captions_only else 'Brought back'}: “{quote(back)}”")
    if out:
        bits.append(f"{'Hidden' if captions_only else 'Cut'}: “{quote(out)}”")
    return " · ".join(bits)


def ai_edit(job: Job, prompt: str, selected: list[int] = (), playhead: float | None = None) -> dict:
    prompt = prompt.strip()
    if not prompt:
        raise EditError("Type what you want changed.")
    if not llm.available() and not agy.exe():
        raise EditError("No AI available: sign in to Antigravity, or add GROQ_API_KEY / GEMINI_API_KEY to .env.")
    _load(job)
    pool.describe(job)
    data, provider = _ask(job, _request(job, prompt, list(selected), playhead))
    # Loaded after the AI answered: other edits may have happened while it was thinking.
    clips, words = _load(job)
    plan = job.load("plan.json", EditPlan)
    ops, notes = validate(
        data.get("ops", []), {w.id for w in words}, {c.id for c in clips},
        media_ids={c.id for c in clips if c.role != Role.talk},
        still_ids={c.id for c in clips if c.role == Role.still},
        seg_ids={s.id for s in plan.segments}, ov_ids={o.id for o in plan.overlays},
        person_ids={p.id for p in (people.load(job) or people.People()).people})
    if plan.language:
        notes += ["This video only gets captions, so nothing else can change."] * any(o["op"] not in CAPTION_OPS for o in ops)
        ops = [o for o in ops if o["op"] in CAPTION_OPS]
    else:
        for o in ops:
            o.get("look", {}).pop("place", None)
    reply = str(data.get("reply", "")).strip()
    changed, did = False, ""
    if ops:
        before = len(history.entries(job))
        notes += apply_ops(job, ops, f"AI: {prompt[:60]}")
        changed = len(history.entries(job)) > before
        did = _what_changed(words, _load(job)[1], bool(plan.language))
        if did:
            notes.insert(0, did)
    elif not notes and not reply:
        notes.append("I couldn't map that to a change - try being more specific.")
    job.save("chat.json", (chat(job) + [{"at": datetime.now().isoformat(timespec="seconds"), "prompt": prompt[:1000],
                                         "reply": reply, "did": did, "notes": notes}])[-CHAT_KEEP:])
    return {"reply": reply, "ops": ops, "notes": notes, "provider": provider, "changed": changed}
