"""Shared synthetic media (generated once per test session with FFmpeg)."""

import subprocess
from pathlib import Path

import pytest

FIXTURE = Path(__file__).parent / "fixtures" / "sample_words.json"


def ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True)


def make_clip(path: Path, size: str, secs: float, freq: int | None, src: str = "testsrc") -> Path:
    args = ["-f", "lavfi", "-i", f"{src}=size={size}:rate=30:duration={secs}"]
    if freq:
        args += ["-f", "lavfi", "-i", f"sine=frequency={freq}:duration={secs},volume=0.5"]
    args += ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p"]
    args += ["-c:a", "aac", "-shortest"] if freq else ["-an"]
    ffmpeg(*args, str(path))
    return path


@pytest.fixture(scope="session")
def media(tmp_path_factory):
    d = tmp_path_factory.mktemp("media")
    still = d / "shot.png"
    ffmpeg("-f", "lavfi", "-i", "smptebars=size=1280x720", "-frames:v", "1", str(still))
    logo = d / "logo.png"
    ffmpeg("-f", "lavfi", "-i", "color=c=red:size=400x400", "-frames:v", "1", str(logo))
    tone = d / "song.mp3"
    ffmpeg("-f", "lavfi", "-i", "sine=frequency=220:duration=30,volume=0.3", "-c:a", "libmp3lame", str(tone))
    return {
        "talk1": make_clip(d / "take1.mp4", "360x640", 12, 440),
        "talk2": make_clip(d / "take2.mp4", "640x360", 8, 660),
        "broll": make_clip(d / "screen.mp4", "640x360", 6, None, src="testsrc2"),
        "still": still,
        "logo": logo,
        "song": tone,
        "dir": d,
    }


@pytest.fixture(autouse=True)
def no_antigravity(monkeypatch):
    """Tests never spend the user's Antigravity quota."""
    from editor import agy
    monkeypatch.setattr(agy, "exe", lambda: None)


@pytest.fixture(autouse=True)
def no_gemini_vision(monkeypatch):
    """Nor the Gemini API's."""
    from editor import llm

    def off(*a, **k):
        raise llm.LLMUnavailable("off in tests")
    monkeypatch.setattr(llm, "gemini_vision", off)


@pytest.fixture(autouse=True)
def own_music_folder(monkeypatch, tmp_path_factory):
    """Tests never read or change the user's music library."""
    monkeypatch.setenv("EDITOR_MUSIC_DIR", str(tmp_path_factory.mktemp("no-music")))
    monkeypatch.setenv("EDITOR_SOUNDS_DIR", str(tmp_path_factory.mktemp("no-sounds")))


@pytest.fixture(autouse=True)
def own_prefs(monkeypatch, tmp_path_factory):
    """Nor their presets and defaults."""
    monkeypatch.setenv("EDITOR_PREFS", str(tmp_path_factory.mktemp("prefs") / "prefs.json"))
