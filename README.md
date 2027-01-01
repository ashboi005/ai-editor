# ai-editor

Auto-edits Hinglish tech/gaming Shorts:
- cuts fillers, retakes and silences
- burns in active-word captions
- mixes layouts: full-screen screenshots, split screen, face bubble, punch-in zoom
- pops up logo and photo cards and adds ducked background music
- has a stronger AI (Antigravity CLI or Gemini) review the result
- renders 1080×1920 with NVENC

See [PLAN.md](PLAN.md) for the design.

**Status:** built and used on real recordings. The tests use synthetic clips and mocked APIs.

## Setup (Windows)

1. Get the code. Either of these works:
   - On GitHub press **Code → Download ZIP**, then right-click the file → **Extract All**, for example to `C:\ShortsEditor`.
   - Or with Git: `git clone https://github.com/ashboi005/ai-editor.git C:\ShortsEditor`
2. Double-click **Setup.cmd** in that folder. If Windows shows a blue warning, choose **More info → Run anyway**.
3. Answer its questions. It installs FFmpeg, Python and the packages, and opens the page for each API key: copy the key there, go back and press Enter. It can also install Google's Antigravity and puts **Shorts Editor** on the desktop.
4. Double-click **Shorts Editor** on the desktop. Keep its black window open while you work.

Running Setup.cmd again is safe: it keeps saved keys and only does what's missing. Avoid folders that OneDrive syncs.

| Key | Needed? | What for |
|---|---|---|
| [Deepgram](https://console.deepgram.com/) | yes | speech to text |
| [Groq](https://console.groq.com/keys) | yes | captions, backup for speech to text |
| [Gemini](https://aistudio.google.com/apikey) | recommended | backup AI, checks the edit |
| [Exa](https://dashboard.exa.ai/api-keys) | recommended | photos for pop-up images |
| Antigravity (Google sign-in, no key) | recommended | the smart part: what to cut, images, zooms, review |

Everyone should use their own keys: they are free to start, and the limits are per account. Keys are saved in `.env`, which Git ignores.

**Update:** with Git, run `git pull`, then Setup.cmd again. With the ZIP, extract the new one over the old folder, then run Setup.cmd again; keys, videos and music stay.

By hand: `uv sync`, `copy .env.example .env`, paste the keys, `uv run python -m editor check`.

## Web app (review from your Mac)

Double-click **Start Shorts Editor.cmd** (or its desktop shortcut). It starts the server and opens the editor; if it's already running it just opens the page. Closing the window stops the server. From a terminal:

```powershell
uv run python -m editor serve
```

Without Tailscale the editor is only reachable on the PC itself. With it, it binds to the PC's **Tailscale IP** (it waits up to a minute for Tailscale), so only your Tailscale devices can reach it. Open `http://<that-ip>:8000` on the Mac. Allow Python through the Windows firewall for private networks if asked.

The pages:

- **Home:** make a new video, or carry on with a recent one. Videos being worked on show here with their progress.
- **Videos:** all of them, 12 at a time, with filters (to finish, finished, recordings) and a search by name. The "…" on a video renames or deletes it.
- **Music:** add songs, listen, set mood and energy, delete.
- **New video:** step by step. **Use my usual choices** on the first step jumps to the end, and every choice can still be changed there.

**A new video** starts with what you have:

- **Clips of me talking:** upload any number of files in order (talking clips, screen recordings, screenshots). They become one Short. Screenshots in this list are always shown.
- **A long recording:** upload a Discord call, stream or podcast (hours are fine) and get several Shorts. See [Clips mode](#clips-mode).
- **A finished video:** get the same video back with captions. See [Captions only](#captions-only).

Then come the choices the AI follows, a step at a time:

- **Cut and captions:** length, pauses, caption style (highlight, pop-in, one word, plain), font, thickness, size, outline, capitals and colour, with a sample of how it will look. "Let me check the cut first" stops after the cut, so you can fix it before images, zooms and music are added.
- **Pictures and music:** how many pop-up images and zooms, which song and how loud.
- **Your images:** drop all your images and b-roll in one go. The AI looks at each one and uses the ones that fit what you say, before it searches the web.
- **Start:** tell the AI anything else in your own words, check your choices, upload. **Always start with these** and **Save as preset** keep them for next time.

**Suggestions** appear on the home page when you make the same change in 3 videos, or correct the same name in 2. They only apply if you accept.

**Processing** runs ingest → transcribe → rule cleanup → **AI director** (reads the brief and the whole recording, decides what stays) → caption spelling (lighter model) → *optional stop to check the cut* → plan (layouts, image cards, zooms, music, 3 hooks) → image search → preview → **AI review** (auto-applies safe fixes as one undo step) → re-render.

**Several at once:** up to 7 videos are edited side by side (`parallel_videos`), sharing 5 Antigravity sessions (`agy_sessions`). Up to 2 render at once (`parallel_renders`); the second waits until 2.5 GB of memory is free (`render_free_mb`). Inside a video, images are searched and judged for several cards at a time. The director, the captions and the visual plan stay in order, because each needs the result of the one before. Renders you ask for go ahead of waiting edits.

### Clips mode

1. Say how many clips you want (or let the AI decide, up to 5) and how long. Name a topic and length per clip if you like: every topic you name is made, up to 10. Add anything else in the prompt.
2. The recording is transcribed once, in 10-minute parts. The AI reads all of it and collects everything said about each topic, even when it is spread out.
3. Each topic is cut out of the recording and becomes a video of its own, edited by the normal pipeline with your brief.
4. The recording's page lists the clips, plus other topics it found that you can make with one click; several can wait in line. **Look for more clips** searches again without uploading or transcribing again.

If the editor is closed or restarted, clips that were waiting or being edited start again by themselves.

The recording stays on disk until you delete it there, or 7 days without changes. Finished clips don't need it. Saving an upload briefly needs about twice the recording's size.

### Captions only

For a video you already edited. Nothing is cut: size, shape, frame rate, length and sound stay the same.

1. Choose the captions' language. You can speak Hindi, English or a mix:
   - **Hinglish:** as spoken, Hindi in Roman letters
   - **Hindi:** as spoken, Hindi in Hindi script, English words in English letters
   - **English:** Hindi lines are translated, English lines stay as spoken
2. Choose a style (highlight, pop-in, one word, plain), colour, size and position. Name anything the AI must spell right.
3. The AI corrects misheard words and spelling and hides "um"s and stutters. The preview and the full-quality video are both rendered.
4. On the video's page, fix or hide single words, change the style, or tell the AI box what to change. **Make captions again** switches the language from the saved transcript, without another upload. After changes, press **Render final**.

In translated lines the words share the line's time, so the highlighted word is approximate. HDR videos come out as normal 8-bit video.

**Editor:** the video and the AI box are always in view. The tabs hold the rest: **Cut and captions**, **Images and b-roll**, **Zoom and people**, **Music and voice** and **Review**. Long stretches that were cut are folded into a button ("658 words cut"); click it to see them.

- **Transcript:**
  - click = jump; drag or Shift+click = select
  - **X** cut, **R** restore, **E** edit caption, **Ctrl+Z** undo
- **With words selected:**
  - show a screenshot or recording full-screen, split, or with a face bubble
  - zoom: impact (fast punch-in), slow push in / pull out, or instant; Remove zoom takes it away
  - add a logo, a web photo, one of your screenshots, or an image from your computer
- **Your images & b-roll (the box):** upload many images and videos at once, before, during or after processing. Images added before the image step are used in it. Later, click **Let AI place them**, ask the AI box ("change the Netflix photo to mine"), or select words and click an image. Every image has a number (i4, v1). The box shows the time it appears at (click it to go there), and the same number stands in the transcript and on the timeline. The AI goes by what it sees in them and by their file names.
- **B-roll from … up to …:** tell the AI box which video goes where: "play the gameplay clip from 'Streamer xQc' until 'weekly limit'", "boss fight wala part 0:12 se 0:20 tak". It covers exactly those words, starts at the moment you ask for, and plays without its own sound. A video shorter than the words starts over. By hand: select words and click the video; under **Layouts** you can change where in it it begins.
- **Articles, charts and web pages** are shown full screen, never as small cards, and zoomed in as far as the text still fits. **⤢ Larger** does that with any card; or tell the AI box "make the articles larger".
- **Images from the web:** **Find ↗** opens Google Images for the line. Copy an image, select words and press **Ctrl+V**. You can also drop a file on the transcript or on a card.
- **Image cards:** a vision model looks at the found images and puts the best first. You can switch between the found options, search again, upload, top/middle, remove.
- **Layouts:** change the type and media in place.
- **Zooms** glide in and out by default. Impact, slow in, slow out and instant are there too.
- **People** (calls and podcasts):
  - **Find people** sees who is talking (the green border in a Discord call, otherwise the voices) and writes it next to the words. New call videos do this by themselves; without a border, press the button.
  - *Crop to whoever is talking* cuts the picture to that person's tile. Turns under about a second don't move it. Record in Discord's grid view if you can: the small tiles under a big one are blurry when enlarged. The more pixels, the sharper: in OBS set *Output (Scaled) Resolution* to 2560x1440 or more and a bitrate of 15 Mbps or higher (up to 2560 wide is kept).
  - **Cut to reactions** (Off / Some / Lots): now and then the picture leaves whoever talks for someone laughing or throwing their hands up, or for the whole call. New calls get "Some"; a new video has it as *Reactions in calls*. Each cut is on the timeline, where it can be moved or removed; pressing again replaces only the automatic ones. "Show more reactions" in the AI box works too.
  - Names are read from the tiles when they show, and shared between clips of one recording. Type one yourself, or give two people the same name to make them one.
  - Voices only: press ◎ and drag a box around each person once, so it knows where to crop.
  - With words selected: *Said by* corrects who talks, *Show* picks who is in the picture meanwhile (a reaction, or everyone).
- **Zoom on anything:** select words and write what to zoom on ("the red car"), or press **Draw a box** and drag around it. The zoom goes to one spot, it doesn't follow something that moves.
- **Reduce echo and reverb in my voice:** a tickbox when you make a video and under **Sound** (or tell the AI box "echo kam karo"). For recordings without a microphone near your mouth. It runs on this PC, takes a few seconds per minute of recording, and leaves the music alone. The original sound is kept: untick it to go back.
- **Captions & pace:** change the style, font, thickness, size, outline, colour or pace at any time, or tell the AI box ("captions in Impact, thicker outline").
- **Hook:** pick one of three, or write your own.
- **Music:** on/off, track, mood, next track, level.
- **AI review:** score, notes, one-click fixes; it can cut leftover takes, move an image to the take you keep, and search for up to 3 new images by itself, "Review edit" to run again.
  - **Listen again** (select words first): when captions don't match what is said, the AI hears that line again, knowing what it is about, and rewrites them. What stays unclear gets no caption instead of a wrong one. Lines the AI box brings back are checked like this by themselves when the first transcription was guessing.
  - Notes without a fix go to the AI once more by themselves (`auto_fix_notes`), with a second hearing of that moment. **Fix it** does that by hand; if nothing can be done it says why.
- **Ask AI:**
  - captions, cuts, layouts, zooms, images and music in plain English or Hinglish
  - examples: "price wala part hata do", "PS logo dikhao jab PlayStation bolu", "music thoda kam", "impact zoom on 'sabse zyada'", "crop into the bottom right corner here", "zoom on the red car", "yahan Riya ka reaction dikhao", "ye line Riya ne boli", "saare zooms hata do"
  - it knows every take, including the cut ones: "I said the setup line three times, keep the second one"
  - select words first to say "this part"; follow-ups like "nahi, wapas pehle jaisa" work; each request is one Undo
- Changes are saved at once but nothing renders by itself. Make as many as you like, then press **Update preview** under the video.
- **Render final** gives the 1080×1920 MP4.
- **Sound effects:** upload yours on the **Sounds** page (or add six simple ones to start with) and write next to each what it's for. The AI places them in new videos; you can also ask the AI box, add one at the playhead, and drag them on the timeline. The loudest point of a sound lands on the moment.
- **Same size all the way through:** under **Zoom and people**, "Size of you in it" keeps you equally big and in one place for a whole clip, also if the phone moved or zoomed between takes. Choose how much of you is visible, use the picture on screen now as the example, or draw the frame. It only crops, never more than 2.75x, and says so when parts can look soft.
- **Export for DaVinci** gives a zip with an FCP7 XML timeline, media, image cards, music, captions and a reference render. Import it in Resolve or Premiere and relink to `media/` if asked. Cuts where the talking person changes are in it; the crop to them and zooms are not.
- **Delete** in a video's "…" menu (on the Videos page or in the editor) removes it completely: media, renders and edit history. Your music and presets stay, and so do clips made from a long recording.
- **Delete media** on a video's page only removes the big files and keeps the edit history. Media of jobs untouched for 7 days is deleted automatically (`purge_after_days`); the edit history stays.

**Audio sync:** if you record your face cam and a screen recording at the same time (mic on in both), the app matches their audio. The screen recording becomes b-roll in sync with your cuts. The same works for an AI version of part of your take (a character swap, say) as long as it keeps the original sound.

## Timeline

Press **Timeline** at the top of a video to edit on tracks instead of in the tabs. Both show the same edit, so you can switch any time.

- **Uncut:** drag the edge of a piece. Outwards brings back what was cut, inwards cuts more, to the frame. Words, captions, zooms and images follow. Edges catch next to words; hold Shift to stop anywhere.
- **✂ marks** show where something was cut. Click one to read it, hear it or bring it all back.
- **Captions** are there line by line: click one to fix the text, or to add a zoom, image or layout on those words (Shift+click for several).
- **B-roll, split** is the row with everything that fills the screen or half of it: your images and videos, with their picture and name. **Pop-ups** are the small images on top.
- **Zooms, b-roll and images** can be dragged, stretched and removed. The shape on a zoom shows how it moves.
- **Images** can also be dropped or pasted onto the timeline.
- **Ask AI** works here too and knows what is selected and where the playhead is.

The picture is played straight from your clips with everything drawn on top, so changes show at once and nothing has to render. Pressing Render makes the real video. The first time a video is opened here, small copies for smooth playback are made (a few seconds per minute of video, about 10 MB per minute; deleted with the rest of the media).

| Key | Does |
|---|---|
| Space | play / pause |
| S | split at the playhead |
| Q / W | trim the piece to start / end at the playhead |
| Delete | remove what is selected |
| R | bring back the selected cut |
| Z / I | add a zoom / image |
| ← / → | one frame (Shift: one second) |
| Ctrl + wheel, + / - | zoom the timeline |
| Ctrl+Z | undo |

It isn't a full video editor: pieces stay in the order they were recorded, and zooms and images start and end with a word.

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
- cleanup: gap tightening per pace, retake similarity
- AI director and caption models (`[director]`, `[caption_ai]`, `[captions_only]`)
- captions: the default font, base size, colours (the fonts to choose from are listed in `editor/fonts.py`; ones that aren't on this PC are left out)
- image search: per-overlay count, minimum size
- AI review: backends, models, which fixes auto-apply
- other: sync score, purge age, encoder quality

Add recurring terms to `config/glossary.txt`.
