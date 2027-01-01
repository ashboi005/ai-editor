"""Data shapes shared by every stage. All of them round-trip through JSON in the job folder."""

from __future__ import annotations

from enum import Enum

from pydantic import BaseModel, Field

from editor.roman import romanize


class Role(str, Enum):
    talk = "talk"    # has speech: phone talking-head, or screen recording with voice-over
    broll = "broll"  # video without speech: silent screen recording, gameplay
    still = "still"  # screenshot / image


class Clip(BaseModel):
    id: str
    src: str                  # original file the user uploaded
    role: Role
    media: str | None = None  # normalized CFR proxy (relative to job dir)
    audio: str | None = None  # 16 kHz mono FLAC for transcription (relative to job dir)
    width: int = 0            # display size, rotation already applied
    height: int = 0
    duration: float = 0.0
    has_audio: bool = False
    note: str = ""
    pool: bool = False        # from the image box (pool.py): the AI may use it, but doesn't have to
    about: str = ""           # what the image shows, in the words of a vision model
    key: list[float] | None = None      # x, y, width, height (fractions) of what matters most in it: a headline, a number
    # "fill" crops to 9:16; "fitblur" letterboxes over a blurred copy (good for landscape screens);
    # "speaker" crops to whoever is talking (people.py), and is "fitblur" where nobody is known
    frame: str = "fill"
    # For b-roll recorded at the same time as a talk clip: media_time = talk_time + sync_offset.
    sync_to: str | None = None
    sync_offset: float | None = None

    @property
    def landscape(self) -> bool:
        return self.width > self.height

    @property
    def reads(self) -> bool:
        """Something to read, which is useless when it's shown small."""
        return self.role == Role.still and self.about.lower().startswith(("article", "web page", "chart", "table", "app screenshot", "social post"))

    def at(self, t: float) -> float:
        """Where in the file second t of showing it is: b-roll from the box starts over when it ends."""
        return t % self.duration if self.pool and self.duration > 0 else t

    def start_for(self, start: float, span: float) -> float:
        """The start closest to the wanted one with enough left to cover span seconds."""
        start = max(0.0, float(start or 0))
        return min(start, max(0.0, self.duration - span)) if self.pool and self.role == Role.broll else start


class Word(BaseModel):
    id: int
    clip: str
    text: str                  # as transcribed, in Roman letters
    native: str | None = None  # the transcriber's original Hindi-script word, if it was one
    start: float               # seconds, in the clip's own timeline
    end: float
    conf: float = 1.0
    display: str | None = None  # caption text after polish (Roman Hinglish, proper casing)
    cut: bool = False
    reason: str | None = None   # filler | retake | false_start | cue | manual | llm | director
    why: str | None = None      # the director's reason for a cut, shown in the transcript
    maybe: str | None = None    # ambiguous candidate the LLM should decide, e.g. "retake"
    who: str | None = None      # id of the person saying it (people.py), when that's known
    script: str = "roman"       # "hindi" = captions in Hindi script were asked for (captions-only mode)

    def letters(self, text: str) -> str:
        # romanize() is a no-op for Roman text; it is the last guard for anything typed or
        # suggested by an AI in Hindi script.
        return text if self.script == "hindi" else romanize(text)

    @property
    def shown(self) -> str:
        return self.letters(self.display if self.display is not None else self.text)


class Transcript(BaseModel):
    provider: str
    words: list[Word]


class Range(BaseModel):
    """A kept piece of a source clip, in source time."""

    clip: str
    start: float
    end: float

    @property
    def duration(self) -> float:
        return self.end - self.start


class Trim(Range):
    """A hand-made cut on the timeline: this stretch stays (keep) or goes, whatever the words say."""

    keep: bool


class Split(BaseModel):
    """Where the user split a piece in two. Only for show until one side is trimmed or deleted."""

    clip: str
    t: float


LAYOUTS = ("face", "cutaway", "split", "bubble")


ZOOM_STYLES = ("smooth", "impact", "slow_in", "slow_out", "cut")
CAPTION_STYLES = ("highlight", "plain", "single", "pop")
CAPTION_SIZES = {"xs": 0.65, "s": 0.8, "m": 1.0, "l": 1.25, "xl": 1.5}
CAPTION_OUTLINES = {"none": 0.0, "thin": 0.5, "normal": 1.0, "thick": 1.6}   # times the outline in the settings
PACES = ("relaxed", "normal", "snappy")
# Where captions sit in a finished video (captions-only mode): middle of the text, from the top.
# "" = the usual place: lower third on vertical videos, near the bottom on wide ones.
CAPTION_PLACES = {"": 0.70, "top": 0.16, "middle": 0.50, "bottom": 0.84}


class Look(BaseModel):
    """How the burned-in captions look."""

    # highlight: 1-3 words, the spoken one coloured | plain: 1-3 words, one colour
    # single: one big word at a time | pop: words pop in one by one as they're spoken
    style: str = "highlight"
    color: str = "#FFE100"       # the spoken word; for plain and single, all the text
    size: str = "m"              # see CAPTION_SIZES
    font: str = "arial"          # see fonts.py; captions in Hindi script use one that has its letters
    weight: int = 900            # thickness, 300 (thin) to 900; the nearest one the font has is used
    outline: str = "normal"      # see CAPTION_OUTLINES
    caps: bool = True            # ALL CAPITALS
    place: str = ""              # see CAPTION_PLACES; only used by captions-only videos


class Segment(BaseModel):
    """A layout applied over the words from_word..to_word (inclusive)."""

    id: str
    from_word: int
    to_word: int
    layout: str = "face"         # face | cutaway | split | bubble
    media: str | None = None     # clip id of the b-roll / screenshot shown (not for "face")
    media_start: float = 0.0     # where in the b-roll to start (ignored when synced)
    synced: bool = False         # follow the talk clip's cuts using Clip.sync_offset
    zoom: float = 1.0            # zoom on the main picture (1.0 = none)
    zoom_style: str = "smooth"   # smooth | impact | slow_in | slow_out | cut (see zoom.py)
    zoom_at: list[float] | None = None  # [x, y] of the point to zoom to (0-1); None = the face
    show: str | None = None      # id of the person the picture is cropped to, or "all" = the whole picture
    auto: bool = False           # a camera cut made by camera.py, replaced when the camera is mixed again


class Overlay(BaseModel):
    """An image card shown over the video while from at_word to until_word are spoken."""

    id: str
    at_word: int
    until_word: int
    kind: str = "photo"          # logo | photo | image (user-supplied)
    query: str = ""
    position: str = "top"        # top | center
    candidates: list[str] = Field(default_factory=list)  # asset ids, best first
    asset: str | None = None     # chosen asset id
    max_s: float = 5.0           # longest it stays up; raised when stretched by hand on the timeline


class Asset(BaseModel):
    id: str
    overlay: str | None = None
    source: str                  # user | simpleicons | exa | pexels | upload
    url: str = ""
    path: str                    # relative to job dir
    width: int = 0
    height: int = 0
    kind: str = "photo"          # logo | logos (several in one card) | photo | image
    title: str = ""
    credit: str = ""


class Music(BaseModel):
    enabled: bool = True
    mood: str = ""
    energy: str = "medium"       # low | medium | high
    track: str | None = None     # file name inside music/
    volume_db: float = -16.0     # how far the music sits under the voice while someone speaks
    offset: float = 0.0          # start position inside the track


class Sound(BaseModel):
    """A sound effect on a moment of a clip (sfx.py)."""

    id: str
    file: str                    # file name inside sounds/
    clip: str
    t: float                     # second of the clip its loudest point falls on
    volume_db: float = 0.0       # louder or quieter than usual


class FrameStep(BaseModel):
    """What part of a clip is shown from start to end (seconds of the clip)."""

    start: float
    end: float
    box: list[float]             # x, y, width, height (fractions of the clip)
    face: list[float]            # middle x, middle y, width, height


class Framing(BaseModel):
    """The same framing through a whole clip (reframe.py)."""

    kind: str                    # even | body | waist | head | frame | box
    steps: list[FrameStep] = Field(default_factory=list)
    closest: float = 1.0         # the strongest enlargement in it


class EditPlan(BaseModel):
    version: int = 1
    ranges: list[Range] = Field(default_factory=list)
    # Caption groups: lists of word ids shown together.
    captions: list[list[int]] = Field(default_factory=list)
    # Word ids that must stay in the same caption group (e.g. ["GTA", "6"]).
    keep_together: list[list[int]] = Field(default_factory=list)
    segments: list[Segment] = Field(default_factory=list)
    overlays: list[Overlay] = Field(default_factory=list)
    music: Music | None = None
    hook_text: str | None = None
    hook_options: list[str] = Field(default_factory=list)  # suggestions to pick from
    look: Look = Field(default_factory=Look)
    pace: str = "normal"         # how much of the pauses stays: relaxed | normal | snappy
    dry: bool = False            # the voice with less echo (dereverb.py) instead of the sound as recorded
    trims: list[Trim] = Field(default_factory=list)    # cuts made by hand on the timeline (cuts.py)
    splits: list[Split] = Field(default_factory=list)
    sounds: list[Sound] = Field(default_factory=list)
    framing: dict[str, Framing] = Field(default_factory=dict)      # clip id -> one framing for all of it
    # Set only for captions-only videos (subtitles.py): hinglish | hindi | english.
    language: str | None = None
