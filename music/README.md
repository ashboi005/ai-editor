# Music library

Put royalty-free background tracks here (mp3, m4a, wav, flac, ogg, opus), or upload them
from the home page of the web app. Sub-folders become moods: `music/hype/track.mp3`.

Then measure them (duration, loudness, tempo):

    uv run python -m editor music scan

Set or fix each track's mood and energy on the home page. The AI picks a track by mood,
avoids your last 5 picks, starts on a bar line and ducks it under your voice.

Where to get music you're allowed to use in Shorts/Reels:
- YouTube Studio -> Audio Library (filter "no attribution required")
- Pixabay Music (free license)
- Anything you've bought a license for

Audio files and manifest.json are not committed to git.
