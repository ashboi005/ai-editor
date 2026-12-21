# AI Shorts Editor — Build Plan

*Dated 2026-12-21. Based on the Predator's actual specs and on service limits checked on 2026-12-21.*

---

## 1. Decisions you made (grill session)

| Topic | Decision |
|---|---|
| LLM "brain" | **APIs only** (Groq primary, Gemini fallback). No local 35B model. The LLM layer is provider-agnostic, so a local model can be plugged in later. |
| Language | **Hinglish**, captions in **Roman Hinglish** ("yeh naya iPhone kaafi fast hai") |
| Footage | Phone talking-head plus screen material (screenshots, short screen recordings, phone-filmed screens) |
| Layouts | **Vary per segment.** Several layouts can appear in one video. |
| Filming | One continuous take where possible; just repeat a line when you fumble. The pipeline drops the earlier attempts. |
| Multiple uploads | **Supported.** Upload any number of talking clips, screen recordings and screenshots per video. Talking clips are joined in order, and retakes are detected across clip boundaries too. |
| AI edit box | **Yes.** Type requests like "swap the PS5 photo for a PS5 Pro one" or "calmer music". One small LLM call turns the request into edit operations, and the preview re-renders. No DaVinci needed. |
| Review | **Web UI over Tailscale + DaVinci/Premiere timeline export** (the export costs zero tokens) |
| Antigravity | **Not used in the pipeline.** Claude builds the app once; each video runs on cheap direct API calls. |
| Music | One-time **curated local library** of about 30–50 tracks, auto-tagged; the LLM picks the mood |
| Captions | **Active-word highlight**: 2–4 words on screen, current word coloured and scaled |
| Volume | Fewer than 3 Shorts a week to start |
| Privacy | Gemini free tier is OK (it trains on prompts, but the content is public anyway) |

## 2. Why APIs only, and where Antigravity fits

- **Machine:** the Predator has 35 GB free on a 512 GB SSD, 16 GB RAM and a 6 GB RTX 4050.
  - A Qwen4-35B setup through Strata or Colibrì needs about 23–38 GB of weights plus SSD headroom for streaming experts. That doesn't fit without big cleanup, and it would be slow anyway.
- **Workload:** each video needs only about 3–5 LLM calls over a 150–300-word transcript. At under 3 videos a week that is under 1% of the free-tier limits, so local inference buys nothing.
- **Antigravity:** agent tools re-write the editing code from scratch for every video. That is why YouTubers report 20–97 minutes per Reel and hit quota caps.
  - This app writes that code once, as deterministic Python.
  - The LLM only makes decisions and returns them as JSON: what to cut, which image goes where, the music mood, the layout per segment.
  - Python and FFmpeg then carry those decisions out the same way every time.
- **Update (Dec 22):** Antigravity is now used at runtime in one narrow role: the **AI review** pass.
  - After the first preview, `agy -p` (headless, your Google sign-in, Gemini Helium) gets the whole edit plus preview frames and returns fixes as validated JSON operations. One call per video, about 30 s.
  - It never writes code; the deterministic pipeline still does all the editing. Gemini API (vision) and Groq are the fallbacks.
- **Expected disk use:** about 4–6 GB in total (Python env, FFmpeg, fonts, music library, asset cache).
  - Each video's working folder takes about 0.5–1 GB and is deleted after upload.

## 3. Who does what

| Job | Tool | Why |
|---|---|---|
| Transcription + word timestamps | **Deepgram Nova-3**, `language=multi` | Handles Hinglish code-switching; keyterm prompting for tech and gaming terms. The $200 free credit covers about 640 hours of audio. |
| Transcription fallback | **Groq whisper-large-v3-turbo** | Free, word timestamps, 2 hours of audio a day |
| Silences, fillers, retake candidates | **Deterministic Python** (rapidfuzz + gap thresholds) | Fast, free and repeatable |
| Roman transliteration, term casing, ambiguous retakes, edit plan | **Groq `gpt-oss-120b`** (strict JSON schema) | Fast and free. Budget: 10 requests/min, 100 requests/day. |
| LLM fallback + optional visual QA | **Gemini Flash-Lite** (AI Studio key) | Free; can watch a 540p preview and flag problems |
| Logos and brand icons | **Simple Icons** (CC0 SVG) → rendered to PNG | Transparent and crisp, no API key |
| News and product images | **Exa** search with `imageLinks` | About 2,500 searches a month free; good for "latest PS6 leak" style queries |
| Generic photos and B-roll | **Pexels API** | Free; 200 requests/hour |
| Background music | Local library + manifest | No free API is safe for monetized channels and automatable |
| Rendering | **FFmpeg**: libass captions, `h264_nvenc` encoding | Already installed, with NVENC |
| Editable timeline | **OpenTimelineIO** → `.otio` + FCP7 XML + `.srt` | Opens in DaVinci Resolve or Premiere |

**Core rule:** the LLM never invents timestamps. It only gets back word or segment IDs, and every time value comes from the Deepgram data. This prevents drifting cuts and captions.

## 4. Pipeline, stage by stage

Every stage reads and writes JSON in `jobs/<id>/`, so you can re-run any single stage. `edit_plan.json` is the source of truth that the UI edits.

```
upload ─► ingest ─► transcribe ─► clean ─► plan ─► assets ─► preview ─► [REVIEW UI] ─► final render ─► export ─► cleanup
            │           │           │        │        │          ▲            │
         proxy/CFR   Deepgram    rules +   Groq    Simple/Exa/   └── re-render after edits (no LLM call)
         + audio     words.json  Groq #1   #2      Pexels/user
```

### 4.1 Ingest

- Upload **any number of files** via the web UI, with an optional one-line note for each. Each file is classified automatically, and you can override the role:
  - **talk**: a video with speech. Phone talking-head, or a screen recording with your voice over it. All talk clips are joined in upload order (drag to reorder) into one speech track.
  - **broll**: a video without speech (silent screen recording, gameplay). Used as a cutaway.
  - **still**: a screenshot or image. Used as a card or a cutaway.
- Landscape talk clips default to a **fit + blurred background** frame, so a screen isn't cropped. Portrait clips fill the frame.
- Run `ffprobe` on each file. Convert variable-frame-rate phone and screen footage to **constant 30 fps** using NVENC.
  - This is required for exact cuts and for the timeline export.
- Extract 16 kHz mono audio for transcription.

### 4.2 Transcribe

- Call Deepgram with `model=nova-3, language=multi, smart_format, utterances, punctuate`.
- Pass `keyterm` values from `config/glossary.txt`: about 50 terms such as RTX, PS5, Snapdragon, GTA 6 and your channel name. You can add per-video extras in the UI.
- Save the result to `transcript.json` in a normalized form: `[{id, text, start, end, conf}]` per word.
- If Deepgram fails, fall back to Groq Whisper, saved in the same format.

### 4.3 Clean: rules first, then one LLM call

1. **Silence:** trim any gap between words longer than 0.45 s down to 0.12 s of padding on each side.
2. **Fillers:** remove "uh", "um", "hmm" and "aaa", plus a configurable Hinglish list: "matlab", "toh basically", "na" at the end of a line, and so on.
   - Deepgram's filler detection is English-only, so this list is ours to maintain.
3. **Retakes:** split the transcript into phrases at pauses or sentence ends, then compare each phrase with the next 1–3 phrases using rapidfuzz `token_set_ratio`.
   - If the score is ≥ 0.7, or an earlier phrase is a prefix of a later one, mark the earlier phrase as cut.
   - Also cut short false starts of under 4 words followed by a restart, and cue words ("sorry", "ek baar phir", "cut").
4. **LLM call #1 (Groq):** send the word list with the rule-based cut flags. It returns:
   - Roman-script display text for each word: Devanagari becomes Roman, and terms get proper casing ("rtx 4050" becomes "RTX 4050").
   - Keep or drop decisions for the *ambiguous* cut candidates only.
   - Caption grouping: 2–4 words per caption, never splitting a brand name.

### 4.4 Plan: LLM call #2 (Groq)

The input is the cleaned transcript, the list of user-supplied media (filename, note, and an optional Gemini one-line caption of each screenshot) and the layout presets. The output is **`edit_plan.json`**:

```json
{
  "segments": [{"from_word": 12, "to_word": 40, "layout": "face"},
               {"from_word": 41, "to_word": 63, "layout": "cutaway", "media": "user:screen1.mp4"}],
  "overlays": [{"at_word": 18, "until_word": 25, "kind": "logo", "query": "playstation"},
               {"at_word": 30, "until_word": 38, "kind": "photo", "query": "PS6 leaked render 2026"}],
  "punch_ins": [{"at_word": 52, "scale": 1.12}],
  "music": {"mood": "upbeat-tech", "energy": "medium"},
  "hook_text": "PS6 is closer than you think"
}
```

**Layout presets**, chosen per segment and switchable in the UI:

| Preset | What it looks like |
|---|---|
| `face` | Full 9:16 talking head, with a smart crop if the source is 16:9 |
| `face+card` | Talking head with an image or logo card (rounded corners, drop shadow) in the upper third. Card-styled photos don't need a transparent PNG. |
| `cutaway` | A screenshot or screen clip fills the frame over a blurred copy of itself; your voice continues underneath. Also covers phone-filmed screens, with an optional crop. |
| `split` | Screen on the top 55%, face below |
| `bubble` | Screen full frame with a circular face overlay in a lower corner |

`split` and `bubble` need the face and screen recordings in sync:
- They are aligned automatically by audio cross-correlation when both have audio.
- Otherwise the UI shows an offset slider.

### 4.5 Assets

For each overlay, sources are tried in this order and the first valid result wins:

1. **User upload:** anything you supplied that the plan matched.
2. **Simple Icons:** when `kind=logo` and the slug exists (e.g. playstation, nvidia, apple). The SVG is rendered to a 512 px PNG.
3. **Exa:** for news and product images. Run a `lite` search, request `imageLinks`, and collect candidates.
4. **Pexels:** for generic photos.

Each candidate is validated before use:
- download with a timeout;
- check the content type;
- open it with Pillow;
- require at least 600 px on the short side;
- reject duplicates by perceptual hash.

Keep the **top 4 candidates** per overlay, so swapping one in the UI is a single click with no new search.

Use only sources that allow downloading. Brandfetch forbids programmatic use, so it is excluded.

### 4.6 Music

- `music/manifest.json` comes from a one-time `python -m editor.music analyze` run, which computes BPM, loudness (EBU R128) and length. You add a mood tag and the source and license for each track.
- The picker matches mood and energy, avoids reusing a track within the last 5 videos, and starts at a random offset on a phrase boundary.
- **Ducking:** FFmpeg `sidechaincompress` keyed on your voice; music sits at about −22 dB beneath speech.
- Final loudness is normalized to −14 LUFS for Shorts and Reels.
- Use only Pixabay tracks *without* the Content ID shield, or the no-attribution tracks from the YouTube Audio Library.

### 4.7 Render (one FFmpeg command generated from `edit_plan.json`)

- Trim and join the kept ranges, with **20–30 ms audio crossfades** at each jump cut so there are no clicks.
- Build each layout with a filter graph. Image overlays fade in over 150 ms; punch-in zooms are simple scale steps, not motion graphics.
- Generate captions as **ASS** in Python and burn them in with libass:
  - one Dialogue line per word-state, with the active word coloured and scaled to 110%;
  - a bold font from `assets/fonts/`, passed with `fontsdir=`.
- Mix in the music with ducking, apply `loudnorm`, and encode:
  - **Preview:** 540×960, NVENC preset p1. Takes seconds.
  - **Final:** 1080×1920 at 30 fps, `h264_nvenc` preset p5, CQ 19, AAC 192k.
- The GPU is used for FFmpeg only, never shared with a local LLM, so VRAM contention isn't an issue.

### 4.8 Review UI (FastAPI, opened from the Mac at `http://predator:8000` over Tailscale)

- **Preview player** with a timeline strip that colours each segment by layout.
- **Transcript editor:** cut words are struck through; click to restore or cut. Edit caption text inline.
- **Per segment:** layout dropdown and media picker.
- **Per overlay:** 4 candidate thumbnails, a "search again" box (one Exa call) and an upload button.
- **Music:** shows the current track, with swap and volume controls.
- **AI edit box:** type a request in plain language, e.g. "use a PS5 Pro photo instead", "remove the part about price", "music thoda calm karo", "split screen for the benchmark part".
  - One Groq call receives the current `edit_plan.json` and the transcript. It returns a list of **allowed operations** only: `swap_asset`, `requery_asset`, `add_overlay`, `remove_overlay`, `cut_words`, `restore_words`, `set_layout`, `set_music`, `music_volume`, `edit_caption`, `set_hook`.
  - Python validates and applies the operations, then re-renders the preview.
  - Every request is a new plan version, so **Undo** is one click.
  - Cost: about 1 free-tier call per request. It never writes code, so it can't break the render.
- **Buttons:** Re-render preview (no LLM), Final render, Export timeline (`.otio` + FCP XML + `.srt`), Gemini QA (optional), and Mark uploaded → cleanup.
- Every edit changes `edit_plan.json` only. Nothing here calls an LLM except "search again" and QA.

### 4.9 Export and cleanup

- **OpenTimelineIO export:**
  - Kept ranges go on V1; screen media and overlays on V2 and V3; music on A2.
  - All media paths are absolute, and the files are the constant-frame-rate versions.
  - Captions are exported as a separate `.srt` file.
- **Mark uploaded:** deletes all media in `jobs/<id>/` and keeps the small JSON files (~50 KB) as history.
  - Once you have enough history, those files can teach the system your preferences.
- **Auto-purge:** a startup check deletes media from jobs older than 7 days and warns you if free disk space drops below 15 GB.

## 5. Quota budget per video

| Service | Calls per video | Free allowance | Usage at 3 videos a week |
|---|---|---|---|
| Deepgram | 1 (~1–3 min of audio) | $200 credit | about $0.03 a week |
| Groq | 2–4 | 100 requests/day | under 5% of one day |
| Exa | 3–8 | about 2,500 a month | about 1% |
| Pexels | 0–4 | 20,000 a month | about 0% |
| Gemini | 0–2 (fallback or QA) | about 20–500 requests/day depending on model | small |
| Groq (AI edit box) | 1 per request you type | same 100 requests/day | small |
| Claude / Antigravity | **0** | — | — |

## 6. Tech stack and repo layout

- **Stack:** Python 3.11 managed by `uv`. Libraries: FastAPI + Jinja/HTMX for the UI (no heavy JS build), httpx, pydantic (all JSON schemas), rapidfuzz, Pillow, cairosvg or resvg (SVG→PNG), pysubs2 (ASS), librosa (music analysis), opentimelineio + OpenTimelineIO-Plugins.
- **Not needed:** PyTorch, a local Whisper model, Remotion, Node or a browser renderer.
- **Background service:** the server runs on the Predator via Windows Task Scheduler at login and listens on the Tailscale interface only.

```
ai-editor/
  editor/
    ingest.py  transcribe.py  clean.py  plan.py  assets.py  music.py
    render/ (layouts.py, captions_ass.py, ffmpeg_graph.py)
    export_otio.py  llm.py (provider router + schema enforcement)  cleanup.py
    web/ (app.py, templates/, static/)
  config/  settings.toml  glossary.txt  fillers.txt  .env (API keys, gitignored)
  assets/fonts/   music/ (tracks + manifest.json)   jobs/ (gitignored)
  tests/ (golden-file tests: fixed transcript → expected cuts and plan)
```

## 7. Build milestones (each one is usable on its own)

| # | Milestone | Done when |
|---|---|---|
| **M0** | Setup: repo, uv env, API keys, glossary, fonts; test Deepgram on a **real Hinglish sample of yours** | Keys done. Still to do: a real recording of yours (only a Windows TTS test voice has been tried so far) |
| **M1** ✅ | **CLI MVP:** multi-clip ingest → transcribe → clean → captions → render (`face` layout, fill or fit-blur) | `python -m editor run clip.mp4` gives a captioned, cut Short in a few minutes |
| **M2** ✅ | Review UI: transcript strike-through, caption edits, **AI edit box**, undo, preview and final render | You review, request changes in plain language, and render from your Mac browser over Tailscale |
| **M3** ✅ | Plan + assets: LLM edit plan, Simple Icons / Exa / Pexels, `face+card` overlays, swap UI | Logos and photos appear automatically and can be swapped |
| **M4** ✅ | Music: library analyzer, mood picker, ducking, loudness normalization | Background music added automatically |
| **M5** ✅ | Layouts: `cutaway`, `split`, `bubble`, audio-sync alignment, per-segment layout switcher | Mixed-layout videos |
| **M6** ✅ | Export + cleanup + AI review (Antigravity CLI / Gemini vision) + auto-start helper | Timeline opens in Resolve/Premiere; disk stays clean |

## 7b. Found in the first live runs (Dec 22) and fixed

- Deepgram `language=multi` plus keyterms sometimes returned only half (or none) of the transcript. The fix: retry without keyterms, then use Groq Whisper for that clip if coverage is still low.
- The Groq Whisper request was malformed and would have crashed on first use. Fixed.
- The caption LLM shifted fixes onto neighbouring words, and once changed "six" to "5". Both now have guards: wrong-word fixes are rejected, and numbers can't change.
- The LLM cut real (misheard) words. It may now only cut fillers and flagged retakes.
- A mid-sentence "sorry" now cuts just the restarted words.
- Pexels has paused new API keys. Images come from Exa, and you can paste, drop or upload your own.

## 8. Risks and things to verify early

1. **Deepgram Hinglish accuracy and script** have not been verified for your voice. M0 tests this first; if it's poor, compare Groq Whisper and Gemini Transcribe on the same clip.
2. **Groq free limits keep shrinking** (30 → 10 requests per minute in December 2026). The `llm.py` router fails over to Gemini, and Ollama `qwen3.5:4b` (3.5 GB) can be added in about an hour if both get tight.
3. **Exa image links** are sometimes hotlink-blocked or low resolution. That's why there's validation and a 4-candidate buffer.
4. **Trademarks:** logos and product shots in commentary content are normal practice, but avoid making a brand look like a sponsor.
5. **Music Content ID claims:** keep each track's source and license in the manifest so you can dispute a claim.
6. **Retake detection** will sometimes misfire. That's why the transcript editor puts every cut one click from undo.

## 9. What you need to do before M0

- [x] Create API keys: **Deepgram**, **Groq**, **Google AI Studio (Gemini)**, **Exa** (Pexels key issuance is paused, so it's optional). All are free with no card. You'll paste them into `.env` in the project root yourself.
- [ ] Record one realistic 60–90 s Hinglish test take, including a couple of deliberate retakes.
- [ ] Write the first 30–50 glossary terms you say often (brands, games, channel name).
- [ ] Download about 20 starter music tracks (moods: upbeat-tech, chill, hype-gaming, serious-news).
- [ ] Pick 1–2 bold caption fonts (e.g. Montserrat ExtraBold, Poppins Black). Both are free from Google Fonts.
