# ai-editor

Auto-edits Hinglish tech/gaming Shorts: cuts fillers, retakes and silences, burns in active-word captions, renders 1080×1920 with NVENC. See [PLAN.md](PLAN.md) for the full design and milestones.

**Status:** M1 (CLI) and M2 (review web app) are built and tested on synthetic clips. Real transcription and the AI edit box need API keys.

## Setup

```bash
uv sync
copy .env.example .env   # then paste your keys (see comments inside)
uv run python -m editor check
```

## Web app (review from your Mac)

On the Predator:

```bash
uv run python -m editor serve
```

It prints the address. By default it binds to the Predator's **Tailscale IP**, so only your Tailscale devices can reach it. On the Mac, open `http://<that-ip>:8000`. Windows may ask once to allow Python through the firewall: allow it for private networks.

What you can do there:

- **Upload** any number of files and set their order. Roles are auto-detected and can be overridden; notes are optional.
- **Transcript:**
  - click a word to jump the preview there;
  - drag or Shift+click to select;
  - **X** cuts, **R** restores, **E** edits the caption text, **Ctrl+Z** undoes.
- **Ask AI** in plain English or Hinglish ("price wala part hata do"). The request becomes validated edit operations, and the whole request is one undo step.
- **Per clip:** choose Fill (crop) or Fit + blur (good for screen recordings).
- **Hook text** shown at the top for the first 3 s.
- **Render final** builds the 1080×1920 version. **Download** gets the MP4, and there's an `.srt` download too.
- **Delete media** after you've uploaded the Short. It frees the disk space and keeps the small edit files.

Every edit re-renders a 540p preview in the background (about 3–5 s). Rapid edits are merged into one render.

To use it from your LAN as well: `serve --host 0.0.0.0`.

## CLI

```bash
# Files are joined in the order given. Retakes are detected across clip boundaries too.
uv run python -m editor run take1.mp4 take2.mp4 screenshot.png            # 540x960 preview
uv run python -m editor run take1.mp4 --final                              # full 1080x1920
uv run python -m editor run take1.mp4 screen.mp4 --role screen.mp4=broll   # override a role
```

Output lands in `jobs/<timestamp>/out/`. To tweak an edit by hand:

1. Edit `jobs/<id>/words.json`: set `"cut": true/false` on words, or change `"display"` to fix caption text.
2. `uv run python -m editor replan <id>` rebuilds the cuts and caption groups.
3. `uv run python -m editor render <id> [--final]` renders again (takes seconds, no API calls).

The web UI (M2) will do this from a browser.

## Tests

```bash
uv run pytest -q
```

Test without keys using a fixture transcript:

```bash
uv run python -m editor run samples/talk1_portrait.mp4 samples/talk2_landscape.mp4 --fixture tests/fixtures/sample_words.json --no-llm
```

## Tuning

Every threshold lives in `config/settings.toml`: gap tightening, retake similarity, caption font, size, colours, position, and encoder quality.

Add your recurring terms to `config/glossary.txt` and always-cut fillers to `config/fillers.txt`.
