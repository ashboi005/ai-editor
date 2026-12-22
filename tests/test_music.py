import subprocess

import pytest

from editor import music
from editor.models import Music


def tone(path, period, secs=30):
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    f"aevalsrc='0.8*sin(2*PI*60*t)*exp(-25*mod(t\\,{period}))':s=22050:d={secs}",
                    "-c:a", "libmp3lame", str(path)], check=True)


@pytest.fixture
def lib(tmp_path, monkeypatch):
    monkeypatch.setenv("EDITOR_MUSIC_DIR", str(tmp_path))
    (tmp_path / "hype").mkdir()
    tone(tmp_path / "hype" / "fast.mp3", 0.5)       # 120 BPM
    tone(tmp_path / "slow_chill.mp3", 0.75)         # 80 BPM
    return tmp_path


def test_scan_measures_and_keeps_edits(lib):
    tracks = {t.file: t for t in music.scan(progress=lambda m: None)}
    fast, slow = tracks["hype/fast.mp3"], tracks["slow_chill.mp3"]
    assert fast.mood == "hype" and slow.mood == "chill"
    assert abs(fast.bpm - 120) < 6 and abs(slow.bpm - 80) < 5
    assert fast.duration == pytest.approx(30, abs=0.2) and fast.lufs < 0
    music.update_track("slow_chill.mp3", mood="Tech", energy="high")
    again = {t.file: t for t in music.scan(progress=lambda m: None)}
    assert again["slow_chill.mp3"].mood == "tech" and again["slow_chill.mp3"].energy == "high"
    (lib / "hype" / "fast.mp3").unlink()
    assert [t.file for t in music.scan(progress=lambda m: None)] == ["slow_chill.mp3"]


def test_pick_matches_mood_avoids_recent_and_aligns_to_bars(lib):
    music.save_manifest([
        music.Track(file="hype/fast.mp3", mood="hype", energy="high", bpm=120, duration=30),
        music.Track(file="slow_chill.mp3", mood="chill", energy="low", bpm=80, duration=30),
    ])
    m = music.pick("chill", "low", 10, seed=1)
    assert m.track == "slow_chill.mp3"
    bar = 4 * 60 / 80
    assert abs(m.offset / bar - round(m.offset / bar)) < 1e-6
    music.mark_used("slow_chill.mp3")
    # Unknown mood: anything goes, but the recently used track is avoided.
    assert music.pick("dramatic", "medium", 10, seed=2).track == "hype/fast.mp3"
    assert music.pick("chill", "low", 10, exclude="slow_chill.mp3").track == "hype/fast.mp3"


def test_resolve_missing_track_is_none(lib):
    assert music.resolve(Music(track="nope.mp3")) is None
    assert music.resolve(Music(enabled=False, track="x")) is None


def test_new_files_are_noticed_without_a_manual_scan(lib):
    import os
    import time
    n = len(music.scan(progress=lambda m: None))
    assert n == 2
    song, broken = lib / "Dune_ Desert Chant - Hans Zimmer _ 128k.wav", lib / "broken.mp3"
    tone(song, 0.5)
    broken.write_bytes(b"not audio")
    assert len(music.refresh()) == n                        # just written: maybe still copying
    for f in (song, broken):
        os.utime(f, (time.time() - 10,) * 2)
    assert len(music.refresh()) == n + 1
    scans = []
    real, music.scan = music.scan, lambda **k: scans.append(1) or real(**k)
    try:
        music.refresh()                                     # the broken file isn't measured again and again
        assert scans == []
    finally:
        music.scan = real
    assert music.find("desert chant").file == song.name and music.find(song.name).file == song.name
    assert music.find("bollywood party") is None
    song.unlink()
    assert len(music.refresh()) == n
