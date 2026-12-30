"""The image box: pictures the creator picked, which the AI may use."""

import io
import json
import time

import pytest
from PIL import Image

from editor import ai_edit, assets, cast, edits, ff, history, llm, pipeline, plan as visual, pool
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


# ---- b-roll and things to read ---------------------------------------------------------
def video(tmp_path, seconds=4, size="640x360"):
    """Every second has its own grey, so a frame says where in the video it is."""
    f = tmp_path / f"roll{seconds}.mp4"
    ff.run(["-f", "lavfi", "-i", f"color=black:s={size}:r=30:d={seconds},geq=lum='40+40*floor(T)':cb=128:cr=128",
            "-f", "lavfi", "-i", f"sine=d={seconds}", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", str(f)])
    return f


def add_roll(job, f, name="game: play.mp4"):
    with open(f, "rb") as fh:
        assert pool.add_video(job, name, fh) is None


def test_broll_is_converted_described_and_silent(job, tmp_path, monkeypatch):
    asked = []

    def look(system, content, schema, name, **k):
        asked.append(content)
        return {"images": [{"id": "v1", "shows": "gameplay: 0-2 menu; 2-4 fight", "box": []}]}, "fake"
    monkeypatch.setattr(llm, "gemini_vision", look)
    f = video(tmp_path)
    add_roll(job, f)
    assert "broken.mp4" in pool.add_video(job, "broken.mp4", io.BytesIO(b"nope"))
    assert pool.ui(job)["converting"] == ["game_ play.mp4"] and not pool.of(job)
    pool.describe(job)
    v = pool.of(job)[0]
    assert (v.id, v.role.value, v.has_audio, v.about) == ("v1", "broll", False, "gameplay: 0-2 menu; 2-4 fight") and 3.8 < v.duration < 4.3
    assert "video of 4.0 s" in asked[0][0][0] and len(asked[0]) == 2 and not any((job.dir / "box").iterdir())
    assert not any(s["codec_type"] == "audio" for s in ff.probe(job.dir / v.media)["streams"]) and (job.dir / "media/v1.jpg").exists()
    ws = ready(job)
    text = visual._context(job.load("clips.json", list[Clip]), ws, job.load("plan.json", EditPlan), Brief())
    assert "The creator's own b-roll:\nv1: landscape 4.0s file=game_ play.mp4 shows: gameplay" in text
    assert "own b-roll" in ai_edit._context(job)


def test_broll_goes_from_and_to_the_words_asked_for(job, tmp_path):
    ready(job)
    add_roll(job, video(tmp_path))
    pool.describe(job)
    ops, notes = ai_edit.validate([{"op": "layout", "ids": [4, 30], "target": "v1", "text": "cutaway 2.5"}, {"op": "layout", "ids": [32, 34], "target": "v1", "text": "split 1 s"},
                                   {"op": "layout", "ids": [1], "target": "v1", "text": "sideways"}], set(range(40)), {"c1", "v1"}, media_ids={"v1"})
    assert [(o["text"], o["start"]) for o in ops] == [("cutaway", 2.5), ("split", 1.0)] and len(notes) == 1
    said = ai_edit.apply_ops(job, ops, "AI")
    a, b = job.load("plan.json", EditPlan).segments
    assert (a.from_word, a.to_word, a.media_start) == (4, 30, 0.0) and "repeats" in said[0] and len(said) == 1     # longer than the video: from its start, again and again
    assert (b.from_word, b.to_word, b.media_start) == (32, 34, 1.0)
    edits.set_layout(job, 32, 34, "cutaway", media="v1", media_start=3.9)
    s = job.load("plan.json", EditPlan).segments[-1]
    assert 0 < s.media_start < 3.6      # moved back, so that it covers the words


def test_the_planner_starts_broll_at_the_right_moment(job, tmp_path):
    ws = ready(job)
    add_roll(job, video(tmp_path))
    pool.describe(job)
    clips, p = job.load("clips.json", list[Clip]), job.load("plan.json", EditPlan)
    visual.validate({"segments": [{"from_word": 5, "to_word": 7, "layout": "cutaway", "media": "v1", "start": 0.7, "zoom": 1.0}]}, clips, ws, p)
    assert p.segments[0].media_start == 0.7


def reading(job, name, size, key):
    pool.add(job, [(name, png(size=size))])

    def tell(clips):
        for c in clips:
            if c.src == name:
                c.about, c.key = "article headline: prices", key
        return clips
    pool._change(job, tell)


def test_things_to_read_are_shown_large(job):
    ws = ready(job)
    reading(job, "tall.png", (900, 1800), [0.1, 0.1, 0.8, 0.1])
    reading(job, "wide.png", (1600, 800), [0.1, 0.1, 0.4, 0.2])
    clips, p = job.load("clips.json", list[Clip]), job.load("plan.json", EditPlan)
    visual.validate({"segments": [{"from_word": 5, "to_word": 9, "layout": "split", "media": "i1", "zoom": 1.0}, {"from_word": 12, "to_word": 16, "layout": "split", "media": "i2", "zoom": 1.0}],
                     "overlays": [{"at_word": 25, "until_word": 28, "kind": "image", "media": "i2", "query": ""}]}, clips, ws, p)
    assert [(s.layout, s.media) for s in p.segments] == [("cutaway", "i1"), ("split", "i2"), ("cutaway", "i2")] and not p.overlays
    assert p.segments[1].zoom > 1.5 and p.segments[1].zoom_at == [0.3, 0.2]
    edits.set_layout(job, 5, 9, "cutaway", media="i2")
    assert job.load("plan.json", EditPlan).segments[0].zoom == 1.0      # by hand: as chosen
    ai_edit.apply_ops(job, [{"op": "layout", "ids": [5, 9], "text": "cutaway", "target": "i2"}], "AI")
    assert job.load("plan.json", EditPlan).segments[0].zoom > 1.5


def test_zooming_never_cuts_off_text(job):
    ready(job)
    reading(job, "tall.png", (900, 1600), None)
    edits.set_layout(job, 5, 9, "cutaway", media="i1")
    with pytest.raises(cast.Fits):
        cast.zoom_to(job, 5, 9, box=[0.03, 0.1, 0.94, 0.1])     # a headline as wide as the page
    assert ai_edit._apply_one(job, {"op": "zoom", "ids": [5, 9], "target": "find: it", "text": "auto smooth", "box": [0.03, 0.1, 0.94, 0.1]}) is None
    assert job.load("plan.json", EditPlan).segments[0].zoom == 1.0
    cast.zoom_to(job, 5, 9, box=[0.1, 0.1, 0.4, 0.05])
    assert job.load("plan.json", EditPlan).segments[0].zoom == 2.3


def test_a_small_card_can_be_made_large(job):
    ready(job)
    (job.dir / "assets").mkdir()
    a = assets._add(job, Overlay(id="o1", at_word=5, until_word=5), [(Image.new("RGB", (900, 700)), {"source": "exa", "title": "News: 5/6?"})])[0]
    edits.edit_plan(job, "x", lambda p: p.overlays.append(Overlay(id="o1", at_word=5, until_word=5, query="news", candidates=[a.id], asset=a.id)))
    n = len(history.entries(job))
    ai_edit.apply_ops(job, ai_edit.validate([{"op": "enlarge_image", "ids": [], "target": "o1", "text": ""}], set(range(40)), {"c1"}, ov_ids={"o1"})[0], "AI")
    p = job.load("plan.json", EditPlan)
    assert not p.overlays and (p.segments[0].layout, p.segments[0].media, p.segments[0].from_word) == ("cutaway", "i1", 5) and p.segments[0].to_word > 5
    assert pool.of(job)[0].src == "News  5 6" and len(history.entries(job)) == n + 1
    edits.undo(job)
    assert job.load("plan.json", EditPlan).overlays


def test_a_failed_look_is_tried_again(job, monkeypatch):
    calls = []

    def look(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise llm.LLMUnavailable("busy")
        return {"images": [{"id": "i1", "shows": "chart: x", "box": [100, 100, 300, 900]}]}, "fake"
    monkeypatch.setattr(llm, "gemini_vision", look)
    pool.add(job, [("a.png", png())])
    pool.describe(job)
    pool.describe(job)
    c = pool.of(job)[0]
    assert len(calls) == 2 and c.reads and len(c.key) == 4 and all(0 <= v <= 1 for v in c.key)


def test_broll_over_the_web_repeats_instead_of_freezing(client, clips, tmp_path):  # noqa: F811
    meta = {"name": "x", "use_llm": False, "fixture": str(__import__("tests.conftest", fromlist=["FIXTURE"]).FIXTURE)}
    jid = client.post("/api/jobs", files=[("files", (clips[0].name, clips[0].read_bytes(), "video/mp4"))], data={"meta": json.dumps(meta)}).json()["id"]
    f = video(tmp_path, 2)
    client.post(f"/api/jobs/{jid}/pool", files=[("files", ("roll.mp4", f.read_bytes(), "video/mp4"))])
    for _ in range(100):
        s = client.get(f"/api/jobs/{jid}").json()
        if s["pool"]["images"] and not s["pool"]["looking"]:
            break
        time.sleep(0.1)
    assert s["pool"]["images"][0]["video"] and client.get(s["pool"]["images"][0]["thumb"]).status_code == 200
    kept = [w["id"] for w in s["words"] if not w["cut"]]
    s = client.post(f"/api/jobs/{jid}/segments", json={"from_word": kept[0], "to_word": kept[-1], "layout": "cutaway", "media": "v1", "media_start": 1}).json()
    client.post(f"/api/jobs/{jid}/render", json={"quality": "preview"})
    s = client.get(f"/api/jobs/{jid}").json()
    out = tmp_path / "out.mp4"
    out.write_bytes(client.get(s["preview"]["url"]).content)

    def grey(t):
        im = Image.open(io.BytesIO(ff.run_bytes(["-ss", str(t), "-i", str(out), "-frames:v", "1", "-f", "image2pipe", "-c:v", "png", "-"]))).convert("L")
        return im.getpixel((im.width // 2, im.height // 2))
    first, second = grey(0.5), grey(1.5)
    assert abs(first - second) > 20 and abs(grey(2.5) - first) < 8 and abs(grey(3.5) - second) < 8
    assert client.post(f"/api/jobs/{jid}/export").status_code == 200
