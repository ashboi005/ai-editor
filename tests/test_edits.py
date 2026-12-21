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
        {"op": "cut", "ids": [1, 2, 999], "text": "", "clip": ""},
        {"op": "caption", "ids": [3, 4], "text": "x", "clip": ""},   # caption needs exactly one id
        {"op": "frame", "ids": [], "text": "fitblur", "clip": "c9"},  # unknown clip
        {"op": "frame", "ids": [], "text": "fitblur", "clip": "c1"},
        {"op": "unsupported", "ids": [], "text": "Music comes in M4.", "clip": ""},
    ]
    good, notes = validate(ops, word_ids={1, 2, 3, 4}, clip_ids={"c1"})
    assert good == [{"op": "cut", "ids": [1, 2]}, {"op": "frame", "clip": "c1", "text": "fitblur"}]
    assert "Music comes in M4." in notes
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
