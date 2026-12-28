"""Camera cuts: away from whoever talks to someone reacting, or to the whole call."""

import subprocess
from collections import Counter

import cv2
import numpy as np
import pytest

from editor import ai_edit, camera, cast, edits, history, people, pipeline, timeline
from editor.job import Job
from editor.models import Clip, EditPlan, Range, Role, Word
from tests.test_people import FPS, GREEN, H, LEFT, RIGHT, W, tile

LENGTH = 24


@pytest.fixture(scope="module")
def call(tmp_path_factory):
    """24 s of a call: the left person talks all the time, the right one shakes about from 10 to 12 s."""
    path = tmp_path_factory.mktemp("call") / "call.mp4"
    p = subprocess.Popen(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{W}x{H}", "-r", "5", "-i", "-",
                          "-r", str(FPS), "-c:v", "libx264", "-preset", "ultrafast", "-crf", "16", "-pix_fmt", "yuv420p", str(path)], stdin=subprocess.PIPE)
    for n in range(LENGTH * 5):
        f = np.zeros((H, W, 3), np.uint8)
        for (x, y, w, h), seed in ((LEFT, 1), (RIGHT, 2)):
            pic = tile(seed)
            if seed == 2 and 50 <= n < 60:
                pic = np.roll(pic, 14 if n % 2 else -14, axis=1)
            f[y:y + h, x:x + w] = pic
        x, y, w, h = LEFT if n >= 5 else RIGHT
        cv2.rectangle(f, (x, y), (x + w - 1, y + h - 1), GREEN, 6)
        p.stdin.write(f.tobytes())
    p.stdin.close()
    assert p.wait() == 0
    return path


@pytest.fixture
def job(tmp_path, call):
    j = Job(tmp_path / "job")
    (j.dir / "media").mkdir(parents=True)
    (j.dir / "media" / "c1.mp4").write_bytes(call.read_bytes())
    j.save("clips.json", [Clip(id="c1", src="call.mp4", role=Role.talk, media="media/c1.mp4", width=W, height=H, duration=LENGTH, frame="fitblur")])
    j.save("words.json", [Word(id=i + 1, clip="c1", text=f"w{i + 1}", start=i * .5 + .1, end=i * .5 + .45, conf=1) for i in range(LENGTH * 2)])
    j.save("plan.json", EditPlan(ranges=[Range(clip="c1", start=0, end=LENGTH)]))
    cast.find(j)
    return j


def plan(j) -> EditPlan:
    return j.load("plan.json", EditPlan)


def shots(j):
    clips, words = edits._load(j)
    return [(s.start / FPS, s.end / FPS, s.who) for s in
            people.views(j, clips, plan(j).segments, timeline.place_words(words, plan(j).ranges), LENGTH, FPS)]


def other(j) -> str:
    """Whoever isn't doing the talking."""
    return Counter(w.who for w in edits._load(j)[1]).most_common()[-1][0]


def test_cuts_to_the_reaction_and_back(job):
    assert len(shots(job)) <= 2                          # one long shot of whoever talks
    camera.remix(job, "some")
    reaction = [(a, b) for a, b, who in shots(job) if who == other(job) and a > 3]
    assert any(9.4 <= a and b <= 13 and 1.2 <= b - a <= 2.6 for a, b in reaction)
    assert all(b - a <= camera.AMOUNTS["some"][1] + 0.5 for a, b, who in shots(job))       # never forever on one person
    assert all(b - a >= camera.ALONE_S - 0.05 for a, b, _ in shots(job))
    assert all(s.auto for s in plan(job).segments)


def test_more_fewer_none_and_undo(job):
    looks = lambda: pipeline.looks(job, *edits._load(job), plan(job))      # noqa: E731
    before = looks()
    camera.remix(job, "some")
    some = len(plan(job).segments)
    camera.remix(job, "lots")
    assert len(plan(job).segments) > some
    camera.remix(job, "none")
    assert not plan(job).segments
    for _ in range(3):
        history.undo(job)
    assert looks() == before


def test_what_was_set_by_hand_stays(job):
    me = other(job)
    cast.show(job, 25, 28, "all")                        # 12-14 s
    edits.set_zoom(job, 21, 24, 1.5, at="0.2,0.7")       # right where the reaction is
    camera.remix(job, "lots")
    kept = [s for s in plan(job).segments if not s.auto]
    assert any(s.show == "all" and (s.from_word, s.to_word) == (25, 28) for s in kept)
    assert any(s.zoom == 1.5 and (s.from_word, s.to_word) == (21, 24) for s in kept)
    first = next(s for s in plan(job).segments if s.auto)
    cast.show(job, first.from_word, first.to_word, me)   # an automatic cut changed by hand is the user's now
    camera.remix(job, "none")
    assert [s for s in plan(job).segments if s.from_word == first.from_word and s.show == me]


def test_no_half_zooms_are_left(job):
    edits.set_zoom(job, 18, 26, 1.3)
    camera.remix(job, "some")
    zooms = [s for s in plan(job).segments if s.zoom > 1]
    assert len(zooms) <= 1 and all(s.to_word > s.from_word for s in zooms)


def test_nothing_to_cut_to_is_said(job):
    edits.set_frame(job, "c1", "fitblur")
    with pytest.raises(edits.EditError, match="everyone the whole time"):
        camera.remix(job, "some")
    (job.dir / "people.json").unlink()
    with pytest.raises(edits.EditError, match="Find people"):
        camera.remix(job, "some")


def test_crop_moves_along_only_where_something_was_cut():
    a, near, far = (people.View((0, 0, .5, .5), (x, .2, .1, .1)) for x in (.2, .21, .3))
    assert people._moved(a, far) and not people._moved(a, near) and not people._moved(a, None)


def test_ai_can_change_the_camera(job, monkeypatch):
    ops, notes = ai_edit.validate([{"op": "camera", "ids": [], "text": "Lots", "target": ""}, {"op": "camera", "ids": [], "text": "wild", "target": ""}],
                                  {1}, {"c1"}, person_ids={"p1"})
    assert ops == [{"op": "camera", "text": "lots"}]
    ai_edit._apply_one(job, ops[0])
    assert any(s.auto for s in plan(job).segments)
