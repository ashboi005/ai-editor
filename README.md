# ai-editor

Auto-edits Hinglish tech/gaming Shorts:
- cuts fillers, retakes and silences
- burns in active-word captions
- mixes layouts: full-screen screenshots, split screen, face bubble, punch-in zoom
- pops up logo and photo cards and adds ducked background music
- has a stronger AI (Antigravity CLI or Gemini) review the result
- renders 1080×1920 with NVENC

See [PLAN.md](PLAN.md) for the design.

**Status:** M1–M6 are built. There are 51 tests (synthetic clips plus mocked APIs), and the full pipeline has run end to end with real keys on a Windows-TTS test voice. It still needs a run on a real recording of yours.

## Setup

```powershell
uv sync
copy .env.example .env   # then paste your keys (see comments inside)
uv run python -m editor check
```

Optional, and recommended for the AI review: install the Antigravity CLI and sign in once with `agy`. The review, visual plan, image picks and Ask AI box then run on your Google sign-in (Gemini Helium High) instead of the API keys. `agy usage` shows your quota.

## Web app (review from your Mac)

Double-click **Start Shorts Editor.cmd** (or its desktop shortcut). It starts the server and opens the editor; if it's already running it just opens the page. Closing the window stops the server. From a terminal:

```powershell
uv run python -m editor serve
```

By default it binds to the Predator's **Tailscale IP** (it waits up to a minute for Tailscale), so only your Tailscale devices can reach it. Open `http://<that-ip>:8000` on the Mac. Allow Python through the Windows firewall for private networks if asked.

**Home page:**
- Upload any number of files in order: talking clips, screen recordings, screenshots.
- The music library: add tracks and set mood and energy.
- Your jobs.

**Processing** runs ingest → transcribe → clean → caption polish → plan (layouts, image cards, zooms, music, hook) → image search → preview → **AI review** (auto-applies safe fixes as one undo step) → re-render.

**Editor:**

- **Transcript:**
  - click = jump; drag or Shift+click = select
  - **X** cut, **R** restore, **E** edit caption, **Ctrl+Z** undo
- **With words selected:**
  - show a screenshot or recording full-screen, split, or with a face bubble
  - zoom: impact (fast punch-in), slow push in / pull out, or instant; Remove zoom takes it away
  - add a logo, a web photo, one of your screenshots, or an image from your computer
- **Your own images:** **Find ↗** opens Google Images for the line. Copy an image, select words and press **Ctrl+V**. You can also drop a file on the transcript or on a card.
- **Image cards:** a vision model looks at the found images and puts the best first. You can switch between the found options, search again, upload, top/middle, remove.
- **Layouts:** change the type and media in place.
- **Music:** on/off, track, mood, next track, level.
- **AI review:** score, notes, one-click fixes; it can cut leftover takes, move an image to the take you keep, and search for up to 3 new images by itself, "Review edit" to run again.
- **Ask AI:**
  - captions, cuts, layouts, zooms, images and music in plain English or Hinglish
  - examples: "price wala part hata do", "PS logo dikhao jab PlayStation bolu", "music thoda kam", "impact zoom on 'sabse zyada'", "crop into the bottom right corner here", "saare zooms hata do"
  - it knows every take, including the cut ones: "I said the setup line three times, keep the second one"
  - select words first to say "this part"; follow-ups like "nahi, wapas pehle jaisa" work; each request is one Undo
- **Render final** gives the 1080×1920 MP4.
- **Export for DaVinci** gives a zip with an FCP7 XML timeline, media, image cards, music, captions and a reference render. Import it in Resolve or Premiere and relink to `media/` if asked.
- **Delete media** after uploading. Media of jobs untouched for 7 days is deleted automatically (`purge_after_days`); the edit history stays.

**Audio sync:** if you record your face cam and a screen recording at the same time (mic on in both), the app matches their audio. The screen recording becomes b-roll in sync with your cuts.

## Start automatically on login (optional)

```powershell
uv run python -m editor install-service
```

This only writes `start-editor.vbs`, a hidden launcher, and prints the `schtasks` command to register it. Run that command yourself if you want autostart.

## CLI

```powershell
uv run python -m editor run take1.mp4 take2.mp4 screenshot.png     # preview
uv run python -m editor run take1.mp4 --final                       # 1080x1920
uv run python -m editor run take1.mp4 screen.mp4 --role screen.mp4=broll
uv run python -m editor render <job> [--final]
uv run python -m editor export <job>
uv run python -m editor music scan        # measure tracks in music/
```

## Tests

```powershell
uv run pytest -q
```

Without keys: `uv run python -m editor run samples/talk1_portrait.mp4 --fixture tests/fixtures/sample_words.json --no-llm`

## Tuning

Every threshold lives in `config/settings.toml`:
- cleanup: gap tightening, retake similarity
- captions: font, size, colours
- image search: per-overlay count, minimum size
- AI review: backends, models, which fixes auto-apply
- other: sync score, purge age, encoder quality

Add recurring terms to `config/glossary.txt`.
