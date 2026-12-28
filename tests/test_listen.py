"""Captions that don't match what is said: hearing the line again."""

import subprocess

import pytest

from editor import agy, ai_edit, edits, history, llm, transcribe
from editor.job import Job
from editor.models import Clip, EditPlan, Range, Role, Word

GUESSED = [("yeh", 1), ("baat", 1), ("na", .5), ("hai", .5), ("abhi", .9), ("tarah", .8), ("se", 1), ("tumko", .4), ("yeh", .9), ("sab.", .8)]
RIGHT = "yeh baat laaya bhi kahan se tu yeh soch".split()


@pytest.fixture
def job(tmp_path):
    j = Job(tmp_path / "job")
    j.dir.mkdir(parents=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=300:d=8", str(j.dir / "a.flac")], check=True)
    j.save("clips.json", [Clip(id="c1", src="a.mp4", role=Role.talk, media="a.mp4", audio="a.flac", width=1920, height=1080, duration=8)])
    j.save("words.json", [Word(id=1, clip="c1", text="aapke", start=0, end=.5, conf=1)]
           + [Word(id=i + 2, clip="c1", text=t, start=1 + i * .3, end=1.25 + i * .3, conf=c, cut=True, reason="director") for i, (t, c) in enumerate(GUESSED)])
    j.save("plan.json", EditPlan(ranges=[Range(clip="c1", start=0, end=.6)]))
    return j


def shown(j):
    return [w.shown for w in j.load("words.json", list[Word]) if w.id > 1]


def hears(monkeypatch, one, two):
    def answer(words):
        def fn(*a, **k):
            if words is None:
                raise llm.LLMUnavailable("busy")
            return {"words": [{"text": t, "sure": s} for t, s in words]}, "x"
        return fn
    monkeypatch.setattr(agy, "ask", answer(one))
    monkeypatch.setattr(llm, "gemini_vision", answer(two))


def test_restored_guesses_are_heard_again(job, monkeypatch):
    seen = {}

    def ask(prompt, system, context, schema, d, **k):
        seen["context"], seen["sound"] = context, (d / "line.wav").read_bytes()[:4]
        return {"words": [{"text": t, "sure": 90} for t in RIGHT]}, "x"
    hears(monkeypatch, None, [(t, 90) for t in RIGHT])
    monkeypatch.setattr(agy, "ask", ask)
    assert not ai_edit.apply_ops(job, [{"op": "restore", "ids": list(range(2, 12))}], "AI: add it back")
    assert " ".join(shown(job)).split() == RIGHT and shown(job)[1] == "baat"
    assert "aapke" in seen["context"] and seen["sound"] == b"RIFF"
    history.undo(job)                                    # bringing it back and its captions are one step
    assert all(w.cut and w.display is None for w in job.load("words.json", list[Word]) if w.id > 1)


def test_clear_lines_and_typed_captions_are_left_alone(job, monkeypatch):
    monkeypatch.setattr(edits, "listen", lambda *a: pytest.fail("nothing to listen to"))
    ai_edit.apply_ops(job, [{"op": "restore", "ids": list(range(2, 12))}, {"op": "caption", "ids": [4], "text": "laaya"}], "AI")
    assert shown(job)[2] == "laaya"
    words = job.load("words.json", list[Word])
    for w in words:
        w.conf, w.cut, w.display = .95, w.id > 1, None
    job.save("words.json", words)
    ai_edit.apply_ops(job, [{"op": "restore", "ids": list(range(2, 12))}], "AI")


def test_what_nobody_can_tell_gets_no_caption(job, monkeypatch):
    hears(monkeypatch, [(t, 90) for t in RIGHT], [(t, 90) for t in ["ye", "baat", "laya", "bhi", "kahan", "se", "pehle", "bol"]])
    notes = edits.recaption(job, edits.listen(job, list(range(2, 12))))
    assert " ".join(shown(job)).split() == RIGHT[:6]     # spelled differently is still the same word
    assert "too unclear" in notes[0] and "pehle bol" in notes[0]


def test_one_listener_is_enough_and_none_changes_nothing(job, monkeypatch):
    hears(monkeypatch, [(t, 40 if t == "tu" else 95) for t in RIGHT], None)
    edits.recaption(job, edits.listen(job, list(range(2, 12))))
    assert "tu" not in shown(job) and "soch" in shown(job)
    before = shown(job)
    hears(monkeypatch, None, None)
    with pytest.raises(edits.EditError, match="right now"):
        edits.listen(job, [2, 3])
    ai_edit.apply_ops(job, [{"op": "restore", "ids": [2, 3, 4, 5]}], "AI")       # still brings it back
    assert shown(job) == before and not job.load("words.json", list[Word])[1].cut


def test_pairs_line_up():
    like = lambda x, y: 100.0 * (x == y)      # noqa: E731
    assert transcribe.pairs(list("abcd"), list("axcd"), like) == [(0, 0), (1, None), (None, 1), (2, 2), (3, 3)]
    assert transcribe.pairs([], ["a"], like) == [(None, 0)]


def test_the_page_can_ask(job, monkeypatch):
    from fastapi.testclient import TestClient

    from editor.web.app import create_app
    from editor.worker import Worker
    monkeypatch.setenv("EDITOR_JOBS_DIR", str(job.dir.parent))
    job.set_status("ready")
    hears(monkeypatch, [(t, 90) for t in RIGHT], None)
    with TestClient(create_app(Worker(sync=True), purge_enabled=False)) as c:
        r = c.post(f"/api/jobs/{job.id}/listen", json={"ids": list(range(2, 12))})
        assert r.status_code == 200 and r.json()["notes"] == [] and " ".join(shown(job)).split() == RIGHT
        assert c.post(f"/api/jobs/{job.id}/listen", json={"ids": [99]}).status_code == 400


def test_ai_op_covers_the_whole_line():
    assert ai_edit.validate([{"op": "listen", "ids": [5, 3], "text": "", "target": ""}], {3, 4, 5}, {"c1"})[0] == [{"op": "listen", "ids": [3, 5]}]
