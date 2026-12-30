"""Less echo: it works on a made-up room, keeps the timing, and only the voice changes."""

import subprocess

import numpy as np
import pytest

from editor import ai_edit, dereverb, edits, history, pipeline, render
from editor.brief import Brief
from editor.job import Job
from editor.models import Clip, EditPlan, Range, Role, Word

SR = dereverb.RATE


def talk(seconds: float, rng) -> np.ndarray:
    """Something speech-like: short voiced syllables with pauses."""
    t, out = np.arange(int(seconds * SR)) / SR, np.zeros(int(seconds * SR))
    at = 0.1
    while at < seconds - 0.4:
        d, f = rng.uniform(.08, .22), rng.uniform(110, 190)
        m = (t >= at) & (t < at + d)
        x = t[m] - at
        out[m] = sum(np.sin(2 * np.pi * f * k * (1 + .1 * x) * x + k) / k for k in range(1, 25)) * np.sin(np.pi * x / d) ** 2 * .1
        at += d + rng.uniform(.03, .3)
    return out


@pytest.fixture(scope="module")
def room():
    rng = np.random.default_rng(3)
    dry = talk(14, rng)
    n, both = int(.6 * SR), []
    for c in range(2):
        h = rng.normal(size=n) * np.exp(-6.9 * np.arange(n) / SR / .6)
        h[:int(.004 * SR)] = 0
        h *= np.sqrt(.8 / (h ** 2).sum())
        h[c * 9] = 1
        both.append(np.fft.irfft(np.fft.rfft(dry, 2 ** 20) * np.fft.rfft(h, 2 ** 20))[:len(dry)])
    return dry, np.array(both, dtype=np.float32)


def closeness(clean, x):
    s = clean * (clean @ x) / (clean @ clean)
    return 10 * np.log10((s ** 2).sum() / ((x - s) ** 2).sum())


def test_takes_echo_out_and_keeps_the_timing(room, monkeypatch):
    dry, wet = room
    whole = dereverb.clean(wet)
    assert whole.shape == wet.shape and closeness(dry, whole[0]) > closeness(dry, wet[0]) + 3
    lag = np.argmax(np.fft.irfft(np.fft.rfft(whole[0], 2 ** 20) * np.fft.rfft(dry, 2 ** 20).conj()))
    assert lag == 0
    monkeypatch.setattr(dereverb, "BLOCK", 5.0)         # long recordings are done in pieces: no gaps or bumps
    pieces = dereverb.clean(wet)
    assert closeness(dry, pieces[0]) > closeness(dry, wet[0]) + 2


def test_speech_keeps_its_level(room):
    """Or the music would come out louder: the final step brings the mix to a fixed loudness."""
    out = dereverb.clean(room[1])
    assert abs(20 * np.log10(dereverb._speech_level(out) / dereverb._speech_level(room[1]))) < 0.3 and np.abs(out).max() <= 1


def test_late_sound_stays_late(tmp_path, room):
    """Phones and converters often start the sound a little after the picture."""
    src, dest = tmp_path / "late.mp4", tmp_path / "late.dry.m4a"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=gray:s=64x64:r=30:d=6", "-itsoffset", "0.25", "-f", "f32le",
                    "-ar", str(SR), "-ac", "2", "-i", "-", "-t", "6", "-c:v", "libx264", "-c:a", "aac", "-b:a", "256k", str(src)],
                   input=room[1][:, :5 * SR].T.astype("<f4").tobytes(), check=True)
    dereverb.clean_file(src, dest)
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(dest), "-ac", "1", "-ar", str(SR), "-f", "f32le", "-"], capture_output=True, check=True).stdout
    made = np.frombuffer(raw, "<f4")
    lag = np.argmax(np.fft.irfft(np.fft.rfft(made, 2 ** 20) * np.fft.rfft(room[0][:5 * SR], 2 ** 20).conj()))
    assert abs(lag - .25 * SR) <= 50


def test_silence_and_short_clips_survive():
    assert not dereverb.clean(np.zeros((2, SR * 2), np.float32)).any()
    assert dereverb.clean(np.ones((1, 500), np.float32) * .1).shape == (1, 500)


@pytest.fixture
def job(tmp_path, monkeypatch, room):
    monkeypatch.setenv("EDITOR_JOBS_DIR", str(tmp_path))
    j = Job.create("echo")
    j.media_dir.mkdir(exist_ok=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=gray:s=270x480:r=30:d=14", "-f", "f32le", "-ar", str(SR), "-ac", "2", "-i", "-",
                    "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-b:a", "256k", str(j.media_dir / "c1.mp4")],
                   input=room[1].T.astype("<f4").tobytes(), check=True)
    j.save("clips.json", [Clip(id="c1", src="a.mp4", role=Role.talk, media="media/c1.mp4", duration=14, width=270, height=480, has_audio=True)])
    j.save("words.json", [Word(id=0, clip="c1", text="haan", start=1, end=5)])
    j.save("plan.json", EditPlan(ranges=[Range(clip="c1", start=1, end=5)], captions=[[0]]))
    j.set_status("ready")
    return j


def graph(job):
    plan = job.load("plan.json", EditPlan)
    return render.build_graph(job, job.load("clips.json", list[Clip]), plan, job.load("words.json", list[Word]), 270, 480, 30, None)


def test_switch_on_off_and_undo(job, room):
    def seen():
        return pipeline.looks(job, job.load("clips.json", list[Clip]), job.load("words.json", list[Word]), job.load("plan.json", EditPlan))
    before, original = seen(), (job.media_dir / "c1.mp4").read_bytes()
    assert "dry" not in str(graph(job).inputs)
    edits.set_dry(job, True)
    assert "media/c1.dry.m4a" in str(graph(job).inputs) and seen() != before
    assert (job.media_dir / "c1.mp4").read_bytes() == original
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(job.media_dir / "c1.dry.m4a"), "-ac", "2", "-ar", str(SR), "-f", "f32le", "-"],
                         capture_output=True, check=True).stdout
    made = np.frombuffer(raw, "<f4").reshape(-1, 2).T[0]
    n = min(len(made), len(room[0]))
    lag = np.argmax(np.fft.irfft(np.fft.rfft(made[:n], 2 ** 20) * np.fft.rfft(room[0][:n], 2 ** 20).conj()))
    assert min(lag, 2 ** 20 - lag) <= 2          # lips stay in sync
    assert job.load("brief.json", Brief).reduce_echo
    history.undo(job)
    assert seen() == before and "dry" not in str(graph(job).inputs)


def test_missing_file_falls_back_to_the_recording(job):
    plan = job.load("plan.json", EditPlan)
    plan.dry = True
    job.save("plan.json", plan)
    assert "dry" not in str(graph(job).inputs)


def test_ai_box_can_switch_it(job, monkeypatch):
    said = []
    monkeypatch.setattr(edits, "set_dry", lambda j, on: said.append(on))
    ai_edit._apply_one(job, {"op": "echo", "text": "on"})
    assert said == [True] and "- echo:" in ai_edit.SYSTEM
