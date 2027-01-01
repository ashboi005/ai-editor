"""Sound effects: the library, where they land in a video, and that they are really heard there."""

import json
import subprocess
import wave

import numpy as np
import pytest

from editor import edits, llm, plan as planner, sfx, timeview
from editor.ai_edit import apply_ops, validate
from editor.brief import Brief
from editor.export import build_xml
from editor.job import Job
from editor.models import Clip, EditPlan, Range, Role, Sound, Word
from editor.pipeline import plan_from_words, render_job
from tests.test_edits import job  # noqa: F401 - fixture
from tests.test_web import client, clips, upload  # noqa: F401 - fixtures


def snap(path, at=0.4, length=1.0, rate=44100):
    """A click at a known moment, silence around it."""
    x = np.zeros(int(length * rate))
    n = int(0.03 * rate)
    x[int(at * rate):int(at * rate) + n] = np.sin(np.arange(n) * 2 * np.pi * 3000 / rate) * np.exp(-np.arange(n) / 300) * 0.9
    with wave.open(str(path), "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(rate)
        f.writeframes((x * 32767).astype(np.int16).tobytes())


@pytest.fixture
def library():
    snap(sfx.folder() / "snap.wav")
    sfx.refresh()
    return sfx.load()


def test_library_measures_the_hit_and_says_what_it_cant_use(library):
    e = library[0]
    assert (e.file, e.title) == ("snap.wav", "snap") and abs(e.hit - 0.4) <= 0.02 and abs(e.duration - 1) < 0.02
    (sfx.folder() / "broken.mp3").write_bytes(b"no sound")
    snap(sfx.folder() / "song.wav", length=25)
    items, bad = sfx.refresh()
    assert [x.file for x in items] == ["snap.wav"] and len(bad) == 2 and any("Music page" in b for b in bad)
    sfx.update("snap.wav", title="Finger snap", about="when I snap")
    assert sfx.find("finger snap").about == "when I snap" and "when I snap" in sfx.listing()
    snap(sfx.folder() / "snap.wav", at=0.1)
    sfx.replaced("snap.wav")
    assert abs(sfx.find("snap").hit - 0.1) <= 0.02 and sfx.find("snap").about == "when I snap"


def test_starter_sounds():
    sfx.add_starter()
    items = {e.file[:-4]: e for e in sfx.load()}
    assert set(items) == set(sfx.STARTER) and all(e.about and e.title[0].isupper() for e in items.values())
    assert items["riser"].hit > 1.3 and items["pop"].hit < 0.06        # a riser ends on the moment, a pop starts on it
    sfx.update("pop.wav", about="mine")
    sfx.add_starter()
    assert sfx.find("pop").about == "mine"


def test_a_sound_stays_on_its_moment(library):
    plan = EditPlan(ranges=[Range(clip="c1", start=1, end=3), Range(clip="c1", start=5, end=8)], sounds=[Sound(id="e1", file="snap.wav", clip="c1", t=6)])
    p = sfx.placed(plan)[0]
    assert (p.at, round(p.start, 2), p.skip) == (3.0, round(3 - library[0].hit, 2), 0)
    plan.ranges[0].end = 2
    assert sfx.placed(plan)[0].at == 2.0                    # something before it was cut
    plan.ranges[1].start = 6.2
    assert sfx.placed(plan)[0].at == 1.0                    # trimmed just past it: on the cut
    plan.ranges[1].start = 7
    assert sfx.placed(plan) == []
    plan.ranges = [Range(clip="c1", start=5.9, end=8)]
    p = sfx.placed(plan)[0]                                 # the hit stays in time even when its start doesn't fit
    assert p.start == 0 and abs(p.skip - (library[0].hit - 0.1)) < 1e-6 and abs(p.at - 0.1) < 1e-6
    assert sfx.source_time(plan.ranges, 0.1) == ("c1", 6.0) and sfx.source_time([], 1) is None


def test_edits_and_undo(job, library):  # noqa: F811
    edits.add_sound(job, "snap.wav", at=2.0)
    w = next(w for w in job.load("words.json", list[Word])[20:] if not w.cut)
    edits.add_sound(job, "snap", word=w.id, volume_db=-50)
    a, b = job.load("plan.json", EditPlan).sounds
    assert (a.id, b.id, b.t, b.volume_db) == ("e1", "e2", w.start, -24)
    edits.update_sound(job, "e1", at=3.0, volume_db=4)
    s = next(x for x in edits.ui_state(job)["sounds"] if x["id"] == "e1")
    assert abs(s["at"] - 3.0) < 0.02 and s["volume_db"] == 4
    edits.edit_words(job, cut=[w.id + 1])                   # other changes keep them
    assert len(job.load("plan.json", EditPlan).sounds) == 2
    edits.remove_sound(job, "e2")
    edits.undo(job)
    assert len(job.load("plan.json", EditPlan).sounds) == 2
    for bad in (lambda: edits.add_sound(job, "nope.wav", at=1), lambda: edits.remove_sound(job, "e9")):
        with pytest.raises(edits.EditError):
            bad()


def test_old_previews_dont_become_outdated(job):  # noqa: F811
    from editor.pipeline import looks
    clips, words, plan = job.load("clips.json", list[Clip]), job.load("words.json", list[Word]), job.load("plan.json", EditPlan)
    before = looks(job, clips, words, plan)
    plan.sounds = [Sound(id="e1", file="x.wav", clip="c1", t=1)]
    assert looks(job, clips, words, plan) != before
    dumped = json.loads(plan.model_dump_json())
    assert {"sounds", "framing"} <= set(dumped)


def test_ai_places_and_removes(job, library):  # noqa: F811
    words = job.load("words.json", list[Word])
    w = next(w for w in words if not w.cut)
    ops, notes = validate([{"op": "add_sound", "ids": [w.id], "target": "snap.wav", "text": "-6 dB"},
                           {"op": "add_sound", "ids": [w.id], "target": "laugh.mp3", "text": ""}], {x.id for x in words}, {"c1", "c2"})
    assert len(ops) == 1 and notes
    assert apply_ops(job, ops, "AI") == []
    assert job.load("plan.json", EditPlan).sounds[0].volume_db == -6
    assert apply_ops(job, [{"op": "remove_sound", "target": "e1"}], "AI") == []
    assert not job.load("plan.json", EditPlan).sounds


def test_planner_keeps_to_the_wish(job, library):  # noqa: F811
    clips, words, plan = job.load("clips.json", list[Clip]), job.load("words.json", list[Word]), job.load("plan.json", EditPlan)
    kept = [w.id for w in words if not w.cut]
    data = {"segments": [], "overlays": [], "sounds": [{"at_word": i, "sound": "snap.wav"} for i in kept] + [{"at_word": kept[0], "sound": "nope"}]}
    for wish, most in (("none", 0), ("some", 0.1), ("lots", 0.25)):
        planner.validate(data, clips, words, plan, Brief(sounds=wish))
        length = sum(r.duration for r in plan.ranges)
        assert len(plan.sounds) <= most * length + 1 and bool(plan.sounds) == (wish != "none")
    at = [p.at for p in sfx.placed(plan)]
    assert all(b - a >= planner.SOUND_GAP_S - 0.01 for a, b in zip(at, at[1:]))
    assert "snap.wav" in planner._context(clips, words, plan, Brief()) and "snap.wav" not in planner._context(clips, words, plan, Brief(sounds="none"))
    mine = plan.model_copy(deep=True)
    mine.sounds = [Sound(id="e1", file="snap.wav", clip="c1", t=1)]
    planner._keep_mine(plan, mine)
    assert plan.sounds == mine.sounds


@pytest.fixture
def quiet_job(tmp_path, monkeypatch, media):
    """Six seconds with a low hum, so a click stands out."""
    monkeypatch.setenv("EDITOR_JOBS_DIR", str(tmp_path / "jobs"))
    j = Job.create("quiet")
    (j.dir / "media").mkdir(exist_ok=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=360x640:rate=30:duration=6", "-f", "lavfi", "-i",
                    "sine=frequency=150:duration=6,volume=0.5", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", str(j.dir / "media" / "c1.mp4")], check=True)
    clips = [Clip(id="c1", src="a.mp4", role=Role.talk, media="media/c1.mp4", width=360, height=640, duration=6, has_audio=True)]
    words = [Word(id=i, clip="c1", text=f"word{i}", start=i * 0.5, end=i * 0.5 + 0.5) for i in range(12)]
    j.save("clips.json", clips)
    j.save("words.json", words)
    plan_from_words(j, clips, words)
    return j


@pytest.mark.parametrize("song", [False, True])
def test_heard_at_the_right_moment(quiet_job, library, media, song):
    import shutil

    from editor import music
    if song:
        shutil.copy(media["song"], music.music_dir() / "song.mp3")
        music.save_manifest([music.Track(file="song.mp3", mood="chill", duration=30, lufs=-20)])
        edits.set_music(quiet_job, enabled=True)
    edits.add_sound(quiet_job, "snap.wav", at=2.0, volume_db=6)
    edits.add_sound(quiet_job, "snap.wav", at=0.1, volume_db=6)
    edits.add_sound(quiet_job, "snap.wav", at=4.5, volume_db=6)
    out = render_job(quiet_job)
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(out), "-af", "highpass=f=2000,highpass=f=2000", "-ac", "1", "-ar", "16000", "-f", "f32le", "-"], capture_output=True, check=True).stdout
    x = np.abs(np.frombuffer(raw, np.float32))
    for at in (0.1, 2.0, 4.5):
        a = max(0, int((at - 0.3) * 16000))
        assert abs((a + int(np.argmax(x[a:a + 9600]))) / 16000 - at) < 0.04
    assert x[int(3 * 16000):int(4 * 16000)].max() < x.max() * 0.2
    live = timeview.build(quiet_job)["sounds"]
    assert [round(s["at"], 1) for s in live] == [0.1, 2.0, 4.5] and all(0 < s["volume"] <= 1 for s in live)
    xml = build_xml(quiet_job, quiet_job.load("clips.json", list[Clip]), quiet_job.load("words.json", list[Word]), quiet_job.load("plan.json", EditPlan), {}, quiet_job.dir, "t")
    assert xml.count("sound_snap.wav</pathurl>") == 1 and xml.count(">snap</name>") >= 3


def test_api(client, clips, tmp_path):  # noqa: F811
    snap(tmp_path / "my snap.wav")
    r = client.post("/api/sounds/upload", files=[("files", ("my snap.wav", (tmp_path / "my snap.wav").read_bytes(), "audio/wav")), ("files", ("x.exe", b"MZ", "a/b"))]).json()
    assert [e["file"] for e in r["sounds"]] == ["my_snap.wav"] and len(r["notes"]) == 1
    assert client.get("/sounds").status_code == 200 and client.get("/sounds/my_snap.wav").status_code == 200
    assert client.post("/api/sounds/item", params={"file": "my_snap.wav"}, json={"about": "fingers"}).json()["about"] == "fingers"
    assert client.post("/api/sounds/item", params={"file": "no.wav"}, json={}).status_code == 404
    assert len(client.post("/api/sounds/starter").json()["sounds"]) == 7
    jid = upload(client, clips)
    s = client.post(f"/api/jobs/{jid}/sounds", json={"file": "my_snap.wav", "at": 1.5}).json()
    assert abs(s["sounds"][0]["at"] - 1.5) < 0.05 and any(e["file"] == "my_snap.wav" for e in s["effects"])
    s = client.post(f"/api/jobs/{jid}/sounds/e1", json={"volume_db": -6}).json()
    assert s["sounds"][0]["volume_db"] == -6
    assert client.post(f"/api/jobs/{jid}/sounds", json={"file": "zzz", "at": 1}).status_code == 400
    assert client.delete(f"/api/jobs/{jid}/sounds/e1").json()["sounds"] == []
    assert client.delete("/api/sounds/item", params={"file": "my_snap.wav"}).status_code == 200
    assert client.get("/sounds/my_snap.wav").status_code == 404


def test_the_same_sound_isnt_put_there_twice(quiet_job, library):
    edits.add_sound(quiet_job, "snap.wav", at=2.0)
    with pytest.raises(edits.EditError, match="already"):
        edits.add_sound(quiet_job, "snap.wav", at=2.1)
    edits.add_sound(quiet_job, "snap.wav", at=3.0)
    assert len(quiet_job.load("plan.json", EditPlan).sounds) == 2
