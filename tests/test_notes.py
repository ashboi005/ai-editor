import subprocess

import pytest

from editor import ai_edit, edits, history, review, transcribe
from editor.job import Job
from editor.models import Clip, EditPlan, Range, Role, Word


@pytest.fixture
def job(tmp_path):
    j = Job(tmp_path / "job")
    j.dir.mkdir(parents=True)
    j.save("clips.json", [Clip(id="c1", src="a.mp4", role=Role.talk, media="a.mp4", width=1920, height=1080, duration=12)])
    said = [("log", 0, .4), ("banate", .4, .8), ("hain", .8, 1.1), ("dekho", 1.1, 3.1), ("bad", 3.1, 3.4), ("game", 3.4, 3.8), ("time", 3.8, 4.1),
            ("effect", 4.1, 4.5), ("hai", 6.0, 6.3)]
    j.save("words.json", [Word(id=i + 1, clip="c1", text=t, start=a, end=b, conf=1) for i, (t, a, b) in enumerate(said)])
    j.save("plan.json", EditPlan(ranges=[Range(clip="c1", start=0, end=6.5)]))
    return j


def words(j):
    return {w.id: w for w in j.load("words.json", list[Word])}


def length(j):
    return sum(r.end - r.start for r in j.load("plan.json", EditPlan).ranges)


HEARD = {"deepgram": [{"text": "dekho", "start": 2.5, "end": 2.95, "conf": 1}, {"text": "bad", "start": 3.1, "end": 3.4, "conf": 1}]}


def test_pause_hidden_in_a_word_goes_but_the_word_stays(job):
    edits.set_pace(job, "relaxed")
    before = length(job)
    edits.tighten(job, 4, 5, HEARD)
    w = words(job)[4]
    assert not w.cut and w.start == 2.5 and before - length(job) == pytest.approx(1.4 - 2 * edits.PAUSE_LEFT, abs=.1)
    history.undo(job)
    assert words(job)[4].start == 1.1 and length(job) == pytest.approx(before)      # one step back
    with pytest.raises(edits.EditError):       # nobody can say where the word is: nothing gets cut
        edits.tighten(job, 4, 5, {})
    assert length(job) == pytest.approx(before) and not words(job)[4].cut


def test_no_pause_no_change(job):
    with pytest.raises(edits.EditError):
        edits.tighten(job, 1, 2)


def test_hear_again_gives_clip_times_in_roman(job, monkeypatch):
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=d=6", str(job.dir / "a.flac")], check=True)
    clip = job.load("clips.json", list[Clip])[0]
    clip.audio = "a.flac"

    def broken(f, k):
        raise transcribe.TranscribeError("no key")
    monkeypatch.setattr(transcribe, "PROVIDERS", {"a": lambda f, k: [{"text": "\u0926\u0947\u0916\u094b", "start": .5, "end": .9, "conf": 1}], "b": broken})
    got = transcribe.hear_again(job, clip, 2, 5)
    assert list(got) == ["a"] and got["a"][0]["start"] == 2.5 and got["a"][0]["text"].isascii()


def note(t, problem, kind="other", ops=()):
    return {"severity": "low", "kind": kind, "t": t, "problem": problem, "ops": list(ops), "notes": [], "applied": False}


@pytest.fixture
def notes(job, monkeypatch):
    edits.set_pace(job, "relaxed")
    job.save("review.json", {"issues": [note(4, "misheard time", "caption"), note(2, "long pause"), note(5, "camera shakes"),
                                        note(0, "too loud", ops=[{"op": "music_volume", "ids": [], "text": "-24", "target": ""}])]})
    monkeypatch.setattr(transcribe, "hear_again", lambda j, c, a, b: HEARD)
    asked = []

    def ask(j, request, *a):
        asked.append(request)
        return {"fixes": [
            {"note": 0, "ops": [{"op": "caption", "ids": [7], "text": "dev mein", "target": ""}], "why": "Heard as dev mein."},
            {"note": 1, "ops": [{"op": "pause", "ids": [4, 5], "text": "", "target": ""}], "why": "Shorter now."},
            {"note": 2, "ops": [{"op": "cut", "ids": [9], "text": "", "target": ""}] if len(asked) > 1 else [], "why": "Only you can record that again."},
            {"note": 3, "ops": [{"op": "cut", "ids": [1, 2, 3], "text": "", "target": ""}], "why": "wasn't asked"}]}, "test"
    monkeypatch.setattr(ai_edit, "_ask", ask)
    return asked


def test_open_notes_get_fixed_or_explained(job, notes):
    got = review.fix_notes(job)
    assert got == {"applied": [0, 1], "left": [2]} and "Note 3" not in notes[0] and "Heard again (deepgram)" in notes[0]
    it = job.load("review.json", dict)["issues"]
    assert [x["applied"] for x in it] == [True, True, False, False] and it[2]["notes"] == ["Only you can record that again."] and it[2]["tried"]
    assert words(job)[7].display == "dev mein" and not any(w.cut for w in words(job).values())
    history.undo(job)                          # the pause and the caption are separate steps
    assert words(job)[7].display == "dev mein" and words(job)[4].start == 1.1
    with pytest.raises(edits.EditError):
        review.fix_notes(job)                  # everything was tried
    assert review.fix_notes(job, [2])["applied"] == [2]


def test_by_itself_it_never_cuts_words(job, notes):
    notes.append("so the second answer comes")
    review.fix_notes(job, auto=True)
    it = job.load("review.json", dict)["issues"][2]
    assert not it["applied"] and it["ops"][0]["op"] == "cut" and not words(job)[9].cut     # offered as a button instead
