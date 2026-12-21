# ai-editor

Auto-edits Hinglish tech/gaming Shorts: cuts fillers, retakes and silences, burns in active-word captions, renders 1080×1920 with NVENC. See [PLAN.md](PLAN.md) for the full design and milestones.

**Status:** M1 (CLI MVP) built and tested on synthetic clips. Real transcription needs API keys.

## Setup

```bash
uv sync
copy config\.env.example config\.env   # then paste your keys
uv run python -m editor check
```

## Use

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
