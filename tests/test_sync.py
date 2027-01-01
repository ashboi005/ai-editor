import subprocess

import numpy as np
import pytest

from editor import sync
from editor.job import Job
from editor.models import EditPlan, Role, Segment
from editor.pipeline import process, render_job
from tests.conftest import FIXTURE

SR = 16000


def speechlike(seed: int, secs: float) -> np.ndarray:
    rng = np.random.default_rng(seed)
    t = np.arange(int(secs * SR)) / SR
    env = np.zeros_like(t)
    pos = 0.0
    while pos < secs:
        dur = rng.uniform(0.08, 0.35)
        if rng.random() > 0.3:
            m = (t >= pos) & (t < pos + dur)
            env[m] = rng.uniform(0.3, 1.0) * np.sin(np.pi * (t[m] - pos) / dur)
        pos += dur + rng.uniform(0.02, 0.4)
    return (env * rng.normal(0, 0.3, len(t))).astype(np.float32)


def write_clip(path, audio: np.ndarray, size="320x568"):
    raw = path.with_suffix(".f32")
    raw.write_bytes(audio.astype(np.float32).tobytes())
    secs = len(audio) / SR
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "lavfi", "-i", f"testsrc=size={size}:rate=30:duration={secs}",
                    "-f", "f32le", "-ar", str(SR), "-ac", "1", "-i", str(raw),
                    "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-shortest", str(path)], check=True)
    return path


@pytest.fixture(scope="module")
def pair(tmp_path_factory):
    d = tmp_path_factory.mktemp("sync")
    voice = speechlike(1, 14)
    rng = np.random.default_rng(9)
    second = voice[3 * SR:] * 0.4 + rng.normal(0, 0.01, len(voice) - 3 * SR).astype(np.float32)
    return {"a": write_clip(d / "cam.mp4", voice),
            "b": write_clip(d / "screen.mp4", second, size="568x320"),
            "other": write_clip(d / "other.mp4", speechlike(2, 10), size="568x320")}


def test_offset_found_and_unrelated_rejected(pair):
    a, b, o = (sync.envelope(pair[k]) for k in ("a", "b", "other"))
    off, score = sync.find_offset(a, b)
    assert off == pytest.approx(-3.0, abs=0.03) and score > 0.7
    _, low = sync.find_offset(a, o)
    assert low < 0.4


def test_short_clip_lands_on_its_own_moment_not_a_louder_one():
    """An AI character swap of the first seconds keeps their sound; louder speech comes later."""
    rng = np.random.default_rng(4)
    a = np.convolve(rng.normal(0, 1, 9000), np.ones(12) / 12, "same")
    a[:3000] = a[:3000] * 0.7 - 0.5
    a[3000:] += 0.5
    a = (a - a.mean()) / a.std()
    for start in (0, 240, 1500, 6000):
        b = a[start:start + 600]
        off, score = sync.find_offset(a, (b - b.mean()) / b.std())
        assert off == pytest.approx(-start / 100, abs=0.02) and score > 0.7


def test_duplicate_recording_becomes_synced_broll_and_renders(pair, tmp_path, monkeypatch):
    monkeypatch.setenv("EDITOR_JOBS_DIR", str(tmp_path / "jobs"))
    monkeypatch.setenv("EDITOR_MUSIC_DIR", str(tmp_path / "music"))
    job = Job.create("sync")
    process(job, [pair["a"], pair["b"]], fixture=FIXTURE, use_llm=False)
    clips = {c["id"]: c for c in job.load("clips.json", list)}
    assert clips["c2"]["role"] == "broll" and clips["c2"]["sync_to"] == "c1"
    assert clips["c2"]["sync_offset"] == pytest.approx(-3.0, abs=0.03)
    words = job.load("transcript.json", dict)["words"]
    assert {w["clip"] for w in words} == {"c1"}          # not transcribed twice
    plan = job.load("plan.json", EditPlan)
    assert plan.segments and all(s.synced for s in plan.segments)   # fallback cutaway, synced
    plan.segments = [Segment(id="s1", from_word=3, to_word=8, layout="split", media="c2", synced=True)]
    job.save("plan.json", plan)
    out = render_job(job, "preview")
    assert out.exists()
    graph = (job.dir / "graph_preview.txt").read_text()
    assert "tpad=stop_mode=clone" in graph
