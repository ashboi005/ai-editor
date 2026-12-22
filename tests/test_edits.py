import pytest

from editor import edits, history
from editor.ai_edit import apply_ops, validate
from editor.clean import clean
from editor.job import Job
from editor.models import Clip, EditPlan, Role, Word
from editor.pipeline import plan_from_words
from tests.test_clean import CLIPS, load_words


@pytest.fixture
def job(tmp_path, monkeypatch):
    monkeypatch.setenv("EDITOR_JOBS_DIR", str(tmp_path))
    j = Job.create("t")
    words = clean(load_words())
    j.save("clips.json", CLIPS)
    j.save("words.json", words)
    plan_from_words(j, CLIPS, words)
    return j


def words_of(job):
    return job.load("words.json", list[Word])


def test_edit_words_cut_restore_display(job):
    before = job.load("plan.json", EditPlan)
    edits.edit_words(job, cut=[0, 1], display={13: "bahut"})
    w = words_of(job)
    assert w[0].cut and w[0].reason == "manual"
    assert w[13].shown == "bahut"
    after = job.load("plan.json", EditPlan)
    assert after.version == before.version + 1
    assert sum(r.duration for r in after.ranges) < sum(r.duration for r in before.ranges)

    edits.edit_words(job, restore=[2])  # the "um" filler
    assert not words_of(job)[2].cut


def test_undo_restores_previous_state(job):
    edits.edit_words(job, cut=[5], label="cut baat")
    edits.set_frame(job, "c2", "fill")
    assert history.entries(job) == ["cut baat", "Frame c2 -> fill"]
    assert edits.undo(job) == "Frame c2 -> fill"
    assert job.load("clips.json", list[Clip])[1].frame == CLIPS[1].frame
    assert edits.undo(job) == "cut baat"
    assert not words_of(job)[5].cut
    assert edits.undo(job) is None


def test_plan_version_never_goes_backwards(job):
    v0 = job.load("plan.json", EditPlan).version
    edits.edit_words(job, cut=[5])
    edits.undo(job)
    v_after_undo = job.load("plan.json", EditPlan).version
    assert v_after_undo == v0 + 2
    edits.edit_words(job, cut=[6])
    assert job.load("plan.json", EditPlan).version == v_after_undo + 1


def test_set_frame_rejects_unknown(job):
    with pytest.raises(edits.EditError):
        edits.set_frame(job, "c1", "zoom")


def test_validate_drops_bad_ops():
    ops = [
        {"op": "cut", "ids": [1, 2, 999], "text": "", "target": ""},
        {"op": "caption", "ids": [3, 4], "text": "x", "target": ""},   # caption needs exactly one id
        {"op": "frame", "ids": [], "text": "fitblur", "target": "c9"},  # unknown clip
        {"op": "frame", "ids": [], "text": "fitblur", "target": "c1"},
        {"op": "unsupported", "ids": [], "text": "Sound effects are not supported.", "target": ""},
    ]
    good, notes = validate(ops, word_ids={1, 2, 3, 4}, clip_ids={"c1"})
    assert good == [{"op": "cut", "ids": [1, 2]}, {"op": "frame", "target": "c1", "text": "fitblur"}]
    assert "Sound effects are not supported." in notes
    assert len(notes) == 3


def test_apply_ops_is_one_undo_step(job):
    apply_ops(job, [{"op": "cut", "ids": [16, 17]}, {"op": "caption", "ids": [13], "text": "bahut"},
                    {"op": "hook", "text": "RTX 4050 worth it?"}], "AI: test")
    assert job.load("plan.json", EditPlan).hook_text == "RTX 4050 worth it?"
    assert words_of(job)[16].cut
    assert history.entries(job) == ["AI: test"]
    edits.undo(job)
    w = words_of(job)
    assert not w[16].cut and w[13].display is None
    assert job.load("plan.json", EditPlan).hook_text is None


def test_ui_state_has_output_times(job):
    s = edits.ui_state(job)
    kept = [w for w in s["words"] if not w["cut"]]
    assert all(w["t"] is not None for w in kept)
    assert all(w["t"] is None for w in s["words"] if w["cut"])
    assert [c["id"] for c in s["clips"]] == ["c1", "c2"]
    assert s["plan"]["duration"] > 0


def test_ai_visual_ops_one_undo_step_and_failures_reported(job, monkeypatch):
    clips = CLIPS + [Clip(id="c3", src="shot.png", role=Role.still, width=1280, height=720, media="x.png")]
    job.save("clips.json", clips)
    monkeypatch.setattr(edits.assets, "fetch", lambda *a, **k: [])  # web search finds nothing
    kept = [w.id for w in words_of(job) if not w.cut and w.id > 7]
    gone = next(w.id for w in words_of(job) if w.cut)
    ops = [{"op": "layout", "ids": [3, 5], "text": "cutaway", "target": "c3"},
           {"op": "zoom", "ids": kept[:2], "text": "1.15"},
           {"op": "zoom", "ids": [gone], "text": "1.2 impact"},
           {"op": "add_image", "ids": [10, 11], "text": "PlayStation", "target": "logo"},
           {"op": "hook", "text": "Hi"}]
    good, notes = validate(ops, {w.id for w in words_of(job)}, {"c1", "c2", "c3"},
                           media_ids={"c3"}, still_ids={"c3"})
    assert len(good) == 5 and not notes
    v0 = job.load("plan.json", EditPlan).version
    notes = apply_ops(job, good, "AI: visuals")
    assert any("No usable images" in n for n in notes) and any("aren't in the video" in n for n in notes)
    plan = job.load("plan.json", EditPlan)
    assert [(s.layout, s.zoom) for s in plan.segments] == [("cutaway", 1.0), ("face", 1.15)]
    assert plan.hook_text == "Hi" and plan.version > v0
    assert history.entries(job) == ["AI: visuals"]
    edits.undo(job)
    plan = job.load("plan.json", EditPlan)
    assert plan.segments == [] and plan.hook_text is None


def test_set_layout_trims_overlapping(job):
    clips = CLIPS + [Clip(id="c3", src="rec.mp4", role=Role.broll, width=1920, height=1080, media="x.mp4")]
    job.save("clips.json", clips)
    edits.set_layout(job, 2, 10, "cutaway", media="c3")
    edits.set_layout(job, 5, 6, "split", media="c3")
    segs = job.load("plan.json", EditPlan).segments
    assert [(s.from_word, s.to_word, s.layout) for s in segs] == [
        (2, 4, "cutaway"), (5, 6, "split"), (7, 10, "cutaway")]
    assert len({s.id for s in segs}) == 3


def test_new_card_replaces_overlapping_one(job, tmp_path):
    from PIL import Image
    import io
    buf = io.BytesIO(); Image.new("RGB", (800, 600), "red").save(buf, "PNG")
    edits.add_overlay_upload(job, 10, 12, buf.getvalue(), "a.png")
    edits.add_overlay_upload(job, 20, 21, buf.getvalue(), "b.png")
    edits.add_overlay_upload(job, 11, 13, buf.getvalue(), "c.png")
    ovs = job.load("plan.json", EditPlan).overlays
    assert [(o.at_word, o.until_word) for o in ovs] == [(11, 13), (20, 21)]
