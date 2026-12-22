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
    # "fill" crops to 9:16; "fitblur" letterboxes over a blurred copy (good for landscape screens)
    frame: str = "fill"
    # For b-roll recorded at the same time as a talk clip: media_time = talk_time + sync_offset.
    sync_to: str | None = None
    sync_offset: float | None = None

    @property
    def landscape(self) -> bool:
        return self.width > self.height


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
    reason: str | None = None   # filler | retake | false_start | cue | manual | llm
    maybe: str | None = None    # ambiguous candidate the LLM should decide, e.g. "retake"

    @property
    def shown(self) -> str:
        # romanize() is a no-op for Roman text; it is the last guard for anything typed or
        # suggested by an AI in Hindi script.
        return romanize(self.display if self.display is not None else self.text)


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


LAYOUTS = ("face", "cutaway", "split", "bubble")


ZOOM_STYLES = ("cut", "impact", "slow_in", "slow_out")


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
    zoom_style: str = "cut"      # cut | impact | slow_in | slow_out (see zoom.py)
    zoom_at: list[float] | None = None  # [x, y] of the point to zoom to (0-1); None = the face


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
