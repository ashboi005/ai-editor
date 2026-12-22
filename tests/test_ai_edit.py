from editor import ai_edit, edits, llm
from editor.job import Job
from editor.models import Clip, EditPlan, Overlay, Range, Role, Word

import pytest


@pytest.fixture
def job(tmp_path, monkeypatch):
    monkeypatch.setenv("EDITOR_JOBS_DIR", str(tmp_path / "jobs"))
    monkeypatch.setattr(llm, "available", lambda: ["stub"])
    j = Job.create("takes")
    text = "intro here now | this is take one | this is take two | bye guys".split(" | ")
    words, t, i = [], 0.0, 1
    for n, line in enumerate(text):
        for w in line.split():
            cut = n == 1
            words.append(Word(id=i, clip="c1", text=w, start=t, end=t + 0.3, cut=cut, reason="retake" if cut else None))
            t, i = t + 0.35, i + 1
        t += 1.0
    j.save("words.json", words)
    j.save("clips.json", [Clip(id="c1", src="a.mp4", role=Role.talk, width=1080, height=1920, duration=t)])
    j.save("plan.json", EditPlan(ranges=[Range(clip="c1", start=0, end=t)],
                                 overlays=[Overlay(id="o1", at_word=8, until_word=9, kind="logo", query="x")]))
    return j


def answer(monkeypatch, *ops, reply="ok"):
    sent = []
    monkeypatch.setattr(llm, "complete_json", lambda s, u, *a: (sent.append(u), ({"ops": list(ops), "reply": reply}, "stub"))[1])
    return sent


def cut_ids(j):
    return [w.id for w in j.load("words.json", list[Word]) if w.cut]


def test_swap_takes_is_one_undo_step_and_reports_words(job, monkeypatch):
    sent = answer(monkeypatch, {"op": "restore", "ids": [4, 5, 6, 7]}, {"op": "cut", "ids": [8, 9, 10, 11]},
                  {"op": "move_image", "target": "o1", "ids": [6, 7]})
    r = ai_edit.ai_edit(job, "keep take one", selected=[8, 9], playhead=0.2)
    assert cut_ids(job) == [8, 9, 10, 11] and r["changed"]
    assert "Brought back: “this is take one”" in r["notes"][0] and "Cut: “this is take two”" in r["notes"][0]
    ov = job.load("plan.json", EditPlan).overlays[0]
    assert (ov.at_word, ov.until_word) == (6, 7)
    assert "words 4-7 [c1] CUT (retake): this is take one" in sent[0]
    assert 'Selected words: ids 8-9: "this is"' in sent[0] and "Playhead: 0.2s" in sent[0]
    edits.undo(job)
    assert cut_ids(job) == [4, 5, 6, 7]


def test_followups_see_earlier_messages_and_questions_change_nothing(job, monkeypatch):
    answer(monkeypatch, reply="Which line do you mean?")
    r = ai_edit.ai_edit(job, "keep the other one")
    assert not r["changed"] and r["reply"] == "Which line do you mean?" and r["notes"] == []
    sent = answer(monkeypatch, {"op": "cut", "ids": [1]})
    ai_edit.ai_edit(job, "the intro")
    assert "keep the other one" in sent[0] and "Which line do you mean?" in sent[0]
    assert len(ai_edit.chat(job)) == 2


def test_song_can_be_picked_by_name(job, monkeypatch, tmp_path):
    from editor import music
    monkeypatch.setenv("EDITOR_MUSIC_DIR", str(tmp_path / "m"))
    for f in ("Desert Chant - Hans Zimmer.mp3", "party.mp3"):
        (music.music_dir() / f).write_bytes(b"x")
    music.save_manifest([music.Track(file="party.mp3", mood="hype", duration=60),
                         music.Track(file="Desert Chant - Hans Zimmer.mp3", duration=60)])
    sent = answer(monkeypatch, {"op": "music", "text": "desert chant"})
    r = ai_edit.ai_edit(job, "add the music I put in the folder")
    assert "- Desert Chant - Hans Zimmer.mp3 (mood unsorted" in sent[0]
    m = job.load("plan.json", EditPlan).music
    assert r["changed"] and m.enabled and m.track == "Desert Chant - Hans Zimmer.mp3"
    answer(monkeypatch, {"op": "music", "text": "hype"})
    ai_edit.ai_edit(job, "something hype")
    assert job.load("plan.json", EditPlan).music.track == "party.mp3"
