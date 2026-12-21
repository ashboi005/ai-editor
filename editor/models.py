"""Data shapes shared by every stage. All of them round-trip through JSON in the job folder."""

from __future__ import annotations

from enum import Enum

from pydantic import BaseModel, Field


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

    @property
    def landscape(self) -> bool:
        return self.width > self.height


class Word(BaseModel):
    id: int
    clip: str
    text: str                  # as transcribed
    start: float               # seconds, in the clip's own timeline
    end: float
    conf: float = 1.0
    display: str | None = None  # caption text after polish (Roman Hinglish, proper casing)
    cut: bool = False
    reason: str | None = None   # filler | retake | false_start | cue | manual | llm
    maybe: str | None = None    # ambiguous candidate the LLM should decide, e.g. "retake"

    @property
    def shown(self) -> str:
        return self.display if self.display is not None else self.text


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


class EditPlan(BaseModel):
    version: int = 1
    ranges: list[Range] = Field(default_factory=list)
    # Caption groups: lists of word ids shown together.
    captions: list[list[int]] = Field(default_factory=list)
    # Word ids that must stay in the same caption group (e.g. ["GTA", "6"]).
    keep_together: list[list[int]] = Field(default_factory=list)
    # Filled in by later milestones (M3+): overlays, layouts per segment, music, hook text.
    overlays: list[dict] = Field(default_factory=list)
    music: dict | None = None
    hook_text: str | None = None
