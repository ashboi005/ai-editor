"""One framing through a whole clip: where the face ends up, and when it may change."""

import numpy as np
import pytest

from editor import edits, faces, loudness, people, reframe, timeview
from editor.ai_edit import validate
from editor.job import Job
from editor.loudness import Loudness
from editor.models import Clip, EditPlan, Role, Segment, Word
from editor.pipeline import looks, plan_from_words, render_job
from editor.render import talk_area
from editor.timeline import place_words
from tests.conftest import make_clip

# The phone zooms out after 30 s and the chair moves a little at 15 s.
SHOTS = [(0, 15, 0.50, 0.28, 0.30), (15, 30, 0.46, 0.30, 0.29), (30, 60, 0.53, 0.38, 0.15)]


def box(x, y, w, clip):
    h = w * clip.width / clip.height
    return x - w / 2, y - h / 2, x + w / 2, y + h / 2


@pytest.fixture
def job(tmp_path, monkeypatch):
    monkeypatch.setenv("EDITOR_JOBS_DIR", str(tmp_path))
    j = Job.create("t")
    clips = [Clip(id="c1", src="a.mp4", role=Role.talk, media="media/c1.mp4", width=1080, height=1920, duration=60)]
    words = [Word(id=i, clip="c1", text=f"w{i}", start=i, end=i + (0.1 if i in (14, 29, 44) else 1.0)) for i in range(60)]
    j.save("clips.json", clips)
    j.save("words.json", words)
    j.save("faces.json", {"c1": [[t / 2, box(x + 0.01 * (t % 3 - 1), y, w, clips[0])] for a, b, x, y, w in SHOTS for t in range(a * 2, b * 2)]
                          + [[59.9, box(0.1, 0.9, 0.05, clips[0])]]})          # something taken for a face
    monkeypatch.setattr(loudness, "load", lambda job, clips: {"c1": Loudness(np.zeros(10), [(14.1, 15.0), (29.1, 30.0), (44.1, 45.0)])})
    plan_from_words(j, clips, words)
    return j


def clip_of(job):
    return job.load("clips.json", list[Clip])[0]


def pieces(job):
    clips, words, plan = job.load("clips.json", list[Clip]), job.load("words.json", list[Word]), job.load("plan.json", EditPlan)
    return people.pieces(job, clips, plan, place_words(words, plan.ranges), 30), plan


def seen(job, t, kind):
    """Face size and place on screen at second t of the clip."""
    clip, f = clip_of(job), next(s for s in SHOTS if s[0] <= t < s[1])
    b = reframe.shown_at(clip, reframe.work_out(job, clip, kind), t)
    return f[4] / b[2], (f[2] - b[0]) / b[2], (f[3] - b[1]) / b[3]


@pytest.mark.parametrize("kind", ["body", "waist", "head", "even"])
def test_the_face_is_the_same_size_everywhere(job, kind):
    at = [seen(job, t, kind) for t in (5, 20, 40, 55)]
    sizes = [a[0] for a in at]
    assert max(sizes) / min(sizes) < 1.06
    assert max(a[1] for a in at) - min(a[1] for a in at) < 0.05 and max(a[2] for a in at) - min(a[2] for a in at) < 0.05
    if kind in ("waist", "head"):
        assert abs(sizes[0] - min(reframe.PRESETS[kind][0], 0.15 * reframe.MAX_ZOOM)) < 0.03
    if kind == "even":
        assert abs(sizes[0] - 0.30) < 0.03           # the closest take isn't zoomed


def test_it_only_changes_in_pauses_and_not_for_nothing(job):
    f = reframe.work_out(job, clip_of(job), "waist")
    assert [round(s.end, 2) for s in f.steps] == [14.55, 29.55, 60.0]       # 44.55 looks the same before and after
    assert f.steps[0].start == 0 and f.closest == pytest.approx(reframe.MAX_ZOOM, abs=0.05)
    for s in f.steps:
        x, y, w, h = s.box
        assert x >= 0 and y >= 0 and x + w <= 1.0001 and y + h <= 1.0001 and w * 1080 / (h * 1920) == pytest.approx(9 / 16, abs=0.001)


def test_same_as_a_frame_or_a_drawn_box(job):
    edits.set_framing(job, "frame", clip_id="c1", at=5.0)
    plan = job.load("plan.json", EditPlan)
    b = plan.framing["c1"].steps[-1].box
    assert 0.15 / b[2] == pytest.approx(0.30, abs=0.02)
    edits.set_framing(job, "box", clip_id="c1", at=5.0, box=[0.25, 0.1, 0.5, 0.5])
    b = job.load("plan.json", EditPlan).framing["c1"].steps
    assert 0.30 / b[0].box[2] == pytest.approx(0.15 / b[-1].box[2], abs=0.02) and b[-1].box[2] == pytest.approx(1 / reframe.MAX_ZOOM, abs=0.02)
    with pytest.raises(edits.EditError, match="inside"):
        edits.set_framing(job, "box", clip_id="c1", at=5.0, box=[0.0, 0.7, 0.2, 0.2])
    with pytest.raises(edits.EditError):
        edits.set_framing(job, "upside down")


def test_render_page_and_undo(job):
    clips, words = job.load("clips.json", list[Clip]), job.load("words.json", list[Word])
    before = looks(job, clips, words, job.load("plan.json", EditPlan))
    assert all(p.view is None for p in pieces(job)[0])
    edits.set_framing(job, "waist")
    ps, plan = pieces(job)
    assert all(p.view is not None for p in ps) and looks(job, clips, words, plan) != before
    for p in ps:
        (x, y, w, h), mode = p.view.crop(clips[0], 1080, 1920, 1080)
        assert mode == "fill" and w < 1080
    # It follows cuts, and other edits keep it.
    edits.edit_words(job, cut=list(range(3, 9)))
    assert job.load("plan.json", EditPlan).framing["c1"].kind == "waist" and all(p.view for p in pieces(job)[0])
    views = timeview.build(job)["views"]
    assert views[0]["t"] == 0 and len(views) == 3
    assert edits.ui_state(job)["framing"]["c1"]["soft"] is True
    edits.set_framing(job, "off")
    assert all(p.view is None for p in pieces(job)[0])
    edits.undo(job)
    assert all(p.view for p in pieces(job)[0])


def test_a_zoom_to_a_spot_outside_gets_the_whole_picture(job):
    edits.set_framing(job, "head")
    plan = job.load("plan.json", EditPlan)
    plan.segments = [Segment(id="s1", from_word=2, to_word=4, zoom=1.5, zoom_at=[0.5, 0.97]), Segment(id="s2", from_word=8, to_word=9, zoom=1.5)]
    job.save("plan.json", plan)
    for p in pieces(job)[0]:
        assert (p.view is None) == (p.seg is not None and p.seg.id == "s1")


def test_short_leftovers_next_to_a_cut_dont_jump(job):
    edits.set_framing(job, "waist")
    plan = job.load("plan.json", EditPlan)
    plan.ranges = [plan.ranges[0].model_copy(update={"start": 10.0, "end": 14.9}), plan.ranges[0].model_copy(update={"start": 31.0, "end": 40.0})]
    job.save("plan.json", plan)
    words = job.load("words.json", list[Word])
    for w in words:
        w.cut = not (10 <= w.start < 14.5 or 31 <= w.start < 40)
    job.save("words.json", words)
    got = []
    for p in pieces(job)[0]:
        if not got or got[-1][0] != p.view.box:
            got.append((p.view.box, p.out_start))
    assert [round(t, 1) for _, t in got] == [0.0, 4.9]


def test_a_moment_from_far_away_doesnt_hold_the_rest_back(job):
    rows = [[t / 2, box(0.5, 0.3, 0.1 if 90 <= t < 94 else 0.3, clip_of(job))] for t in range(120)]
    job.save("faces.json", {"c1": rows})
    f = reframe.work_out(job, clip_of(job), "waist")
    assert 0.3 / f.steps[0].box[2] == pytest.approx(0.42, abs=0.01)


def test_a_knock_while_talking(job):
    """The camera zooms out in the middle of a sentence: the framing changes right there."""
    job.save("faces.json", {"c1": [[t / 2, box(0.5, 0.3, 0.3 if t < 41 else 0.15, clip_of(job))] for t in range(120) if t % 7]})
    f = reframe.work_out(job, clip_of(job), "waist")
    ends = [s.end for s in f.steps]
    assert len(ends) == 2 and abs(ends[0] - 20.5) <= 0.5
    assert 0.3 / f.steps[0].box[2] == pytest.approx(0.15 / f.steps[1].box[2], abs=0.01)


def test_no_face(job, monkeypatch):
    monkeypatch.setattr(faces, "track", lambda job, clip: [])
    with pytest.raises(edits.EditError, match="face"):
        edits.set_framing(job, "waist", clip_id="c1")
    with pytest.raises(edits.EditError, match="face"):
        edits.set_framing(job, "waist")


def test_ai_can_ask_for_it():
    ops, notes = validate([{"op": "reframe", "ids": [], "target": "", "text": "Waist"}, {"op": "reframe", "ids": [], "target": "c9", "text": "waist"},
                           {"op": "reframe", "ids": [], "target": "c1", "text": "frame"}], {1}, {"c1"})
    assert ops == [{"op": "reframe", "target": "", "text": "waist"}] and len(notes) == 2


def test_landscape_recordings_fill_the_frame(job):
    clip = Clip(id="c1", src="a.mp4", role=Role.talk, media="media/c1.mp4", width=1920, height=1080, duration=60)
    f = reframe.work_out(job, clip, "even")
    for s in f.steps:
        assert s.box[2] * 1920 / (s.box[3] * 1080) == pytest.approx(9 / 16, abs=0.01)


def test_renders(job):
    (job.dir / "media").mkdir(exist_ok=True)
    make_clip(job.dir / "media" / "c1.mp4", "1080x1920", 4, 440)
    words = job.load("words.json", list[Word])[:3]
    clips = job.load("clips.json", list[Clip])
    job.save("words.json", words)
    plan_from_words(job, clips, words)
    edits.set_framing(job, "waist")
    assert render_job(job).stat().st_size > 10_000
    assert "crop=" in (job.dir / "graph_preview.txt").read_text(encoding="utf-8")


@pytest.mark.parametrize("layout", ["bubble", "split"])
@pytest.mark.parametrize("framing", [False, True])
def test_small_pictures_show_the_face_not_the_chest(job, layout, framing):
    clips = job.load("clips.json", list[Clip])
    clips.append(Clip(id="i1", src="a.png", role=Role.still, media="media/i1.png", width=1000, height=800, duration=5))
    job.save("clips.json", clips)
    edits.set_layout(job, 35, 40, layout, "i1")
    if framing:
        edits.set_framing(job, "waist")
    ps = [p for p in pieces(job)[0] if p.seg and p.seg.media == "i1"]
    assert ps
    clip, (x, y, w) = clip_of(job), (0.53 * 1080, 0.38 * 1920, 0.15 * 1080)
    for p in ps:
        (cx, cy, cw, ch), mode = p.view.crop(clip, *talk_area(layout, 1080, 1920), 1080)
        assert mode == "fill" and abs(cw / ch - (1 if layout == "bubble" else 1.25)) < 0.02
        assert cx < x - w / 2 and x + w / 2 < cx + cw and cy < y - 0.65 * w and y + 0.65 * w < cy + ch
        assert 0.3 < (y - cy) / ch < 0.55
    everywhere_else = [p for p in pieces(job)[0] if not p.seg]
    assert all((p.view is not None) == framing for p in everywhere_else)
