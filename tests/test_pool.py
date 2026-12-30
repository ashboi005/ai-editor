"""The image box: pictures the creator picked, which the AI may use."""

import io
import json

import pytest
from PIL import Image

from editor import ai_edit, assets, edits, history, llm, pipeline, plan as visual, pool
from editor.brief import Brief
from editor.job import Job
from editor.models import Clip, EditPlan, Overlay, Segment, Word
from tests.test_brief import CLIP, spoken
from tests.test_web import client, clips, upload  # noqa: F401 - fixtures


def png(color="red", size=(800, 600)):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


@pytest.fixture
def job(tmp_path, monkeypatch):
    monkeypatch.setenv("EDITOR_JOBS_DIR", str(tmp_path / "jobs"))
    return Job.create("b")


def ready(job, n=40):
    ws = spoken(n)
    job.save("words.json", ws)
    pool.save_clips(job, [CLIP])
    pipeline.plan_from_words(job, [CLIP], ws, fresh=True)
    return ws


def test_images_can_come_before_and_after_the_clips(job):
    new, notes = pool.add(job, [("ram.png", png()), ("note.txt", b"hello"), ("jio.jpg", png("blue", (4000, 1000)))])
    assert [c.id for c in new] == ["i1", "i2"] and len(notes) == 1 and "note.txt" in notes[0]
    assert new[1].width == 2560 and new[1].media == "media/i2.jpg" and not job.has("clips.json")
    ready(job)
    assert [c.id for c in job.load("clips.json", list[Clip])] == ["c1", "i1", "i2"] and not job.has("pool.json")
    # A stage that loaded the clips earlier saves them again: what came or went meanwhile counts.
    pool.add(job, [("late.png", png())])
    pool.remove(job, "i1")
    pool.save_clips(job, [CLIP, *new])
    assert [c.id for c in pool.of(job)] == ["i2", "i3"]
    assert pool.add(job, [("again.png", png())])[0][0].id == "i4"


def test_undo_keeps_the_box_and_brings_a_removed_image_back(job):
    ready(job)
    pool.add(job, [("a.png", png())])
    edits.edit_words(job, cut=[1])
    clips, words, plan = job.load("clips.json", list[Clip]), job.load("words.json", list[Word]), job.load("plan.json", EditPlan)
    pool.add(job, [("b.png", png())])
    assert pipeline.looks(job, clips, words, plan) == pipeline.looks(job, job.load("clips.json", list[Clip]), words, plan)     # the preview is still right
    edits.undo(job)
    assert [c.id for c in pool.of(job)] == ["i1", "i2"]
    edits.add_overlay(job, 5, 7, "image", media="i1")
    edits.set_layout(job, 20, 24, "cutaway", media="i2")
    assert {i["id"] for i in pool.ui(job)["images"] if i["used"]} == {"i1", "i2"}
    pool.remove(job, "i1")
    p = job.load("plan.json", EditPlan)
    assert not p.overlays and p.segments[0].media == "i2" and [c.id for c in pool.of(job)] == ["i2"]
    edits.undo(job)
    p = job.load("plan.json", EditPlan)
    assert p.overlays[0].at_word == 5 and [c.id for c in pool.of(job)] == ["i1", "i2"] and (job.dir / pool.of(job)[0].media).exists()


def test_the_planner_knows_what_they_show_and_may_leave_them_out(job, monkeypatch):
    asked = []

    def look(system, content, schema, name, **k):
        asked.append(content)
        return {"images": [{"id": "i1", "shows": "chart: RAM prices"}, {"id": "i9", "shows": "?"}]}, "fake"
    monkeypatch.setattr(llm, "gemini_vision", look)
    pool.add(job, [("ram.png", png()), ("other.png", png())])
    pool.describe(job)
    pool.describe(job)
    assert len(asked) == 1 and len(asked[0]) == 2       # nobody could say what i2 is: not asked again
    ws = ready(job)
    clips, plan = job.load("clips.json", list[Clip]), job.load("plan.json", EditPlan)
    text = visual._context(clips, ws, plan, Brief())
    assert "i1: landscape file=ram.png shows: chart: RAM prices" in text and "User media:\n(none)" in text
    assert "chart: RAM prices" in ai_edit._context(job)
    visual.fallback(clips, ws, plan)
    visual.place_unused(clips, ws, plan)
    assert not plan.segments


def test_an_image_removed_while_the_ai_plans_does_not_come_back(job, monkeypatch):
    ready(job)
    pool.add(job, [("a.png", png()), ("b.png", png())])

    def planner(j, c, w, p, **k):
        assert [x.id for x in c] == ["c1", "i1", "i2"]
        p.segments = [Segment(id="s1", from_word=5, to_word=8, layout="cutaway", media="i1"), Segment(id="s2", from_word=15, to_word=18, layout="cutaway", media="i2")]
        pool.remove(job, "i1")
        return p, "fake"
    monkeypatch.setattr(pipeline.visual, "make_plan", planner)
    monkeypatch.setattr(pipeline, "render_job", lambda j, q="preview": j.dir / "x.mp4")
    pipeline._dress(job, [CLIP], False, "preview", 0, {})
    assert [s.media for s in job.load("plan.json", EditPlan).segments] == ["i2"]


def test_the_ai_box_swaps_in_own_images(job):
    ready(job)
    pool.add(job, [("mine.png", png())])
    (job.dir / "assets").mkdir()
    a = assets._add(job, Overlay(id="o1", at_word=5, until_word=7), [(Image.new("RGB", (300, 300)), {"source": "exa"})])[0]
    edits.edit_plan(job, "x", lambda p: p.overlays.append(Overlay(id="o1", at_word=5, until_word=7, query="ps5", candidates=[a.id], asset=a.id)))
    ops, notes = ai_edit.validate([{"op": "swap_image", "ids": [], "target": "o1", "text": "i1"}, {"op": "swap_image", "ids": [], "target": "o1", "text": "i7"}],
                                  set(range(40)), {"c1", "i1"}, still_ids={"i1"}, ov_ids={"o1"})
    assert ops == [{"op": "swap_image", "target": "o1", "text": "i1"}, {"op": "swap_image", "target": "o1"}] and not notes
    ai_edit.apply_ops(job, ops[:1], "AI")
    o = job.load("plan.json", EditPlan).overlays[0]
    assert pool.used(job, job.load("plan.json", EditPlan)) == {"i1"} and o.candidates[1:] == [a.id] and history.entries(job)[-1] == "AI"


def test_box_over_the_web(client, clips):  # noqa: F811
    files = [("files", (clips[0].name, clips[0].read_bytes(), "video/mp4")), ("files", ("first.png", png(), "image/png"))]
    meta = {"name": "x", "use_llm": False, "fixture": str(__import__("tests.conftest", fromlist=["FIXTURE"]).FIXTURE), "items": [{"role": "talk"}, {"role": "pool"}]}
    assert client.post("/api/jobs", files=files[1:], data={"meta": json.dumps({"items": [{"role": "pool"}]})}).status_code == 400
    jid = client.post("/api/jobs", files=files, data={"meta": json.dumps(meta)}).json()["id"]
    s = client.get(f"/api/jobs/{jid}").json()
    assert s["status"]["state"] == "ready" and [i["name"] for i in s["pool"]["images"]] == ["first.png"] and not s["segments"]
    s = client.post(f"/api/jobs/{jid}/pool", files=[("files", ("b.png", png("blue"), "image/png")), ("files", ("c.pdf", b"%PDF", "application/pdf"))]).json()
    assert len(s["pool"]["images"]) == 2 and "c.pdf" in s["notes"][0]
    assert client.get(s["pool"]["images"][1]["url"]).status_code == 200
    word = next(w["id"] for w in s["words"] if not w["cut"])
    s = client.post(f"/api/jobs/{jid}/segments", json={"from_word": word, "to_word": word + 2, "layout": "cutaway", "media": "i2"}).json()
    assert [i["used"] for i in s["pool"]["images"]] == [False, True]
    client.post(f"/api/jobs/{jid}/render", json={"quality": "preview"})
    assert client.get(f"/api/jobs/{jid}").json()["status"]["state"] == "ready"
    s = client.delete(f"/api/jobs/{jid}/pool/i2").json()
    assert len(s["pool"]["images"]) == 1 and not s["segments"]
    assert next(j for j in client.get("/api/jobs").json() if j["id"] == jid)["clips"] == 1
