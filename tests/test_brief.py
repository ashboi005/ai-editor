import pytest

from editor import ai_edit, brief as briefs, captions, director, edits, history, pipeline, plan as visual, polish
from editor.brief import Brief
from editor.clean import kept_ranges
from editor.job import Job
from editor.models import Asset, Clip, EditPlan, Look, Music, Overlay, Range, Role, Segment, Transcript, Word
from editor.timeline import place_words, total

CLIP = Clip(id="c1", src="a.mp4", role=Role.talk, width=1080, height=1920, duration=100)


def spoken(n=100, step=1.0):
    return [Word(id=i, clip="c1", text=f"word{i}", start=i * step, end=i * step + .9) for i in range(n)]


@pytest.fixture
def job(tmp_path, monkeypatch):
    monkeypatch.setenv("EDITOR_JOBS_DIR", str(tmp_path / "jobs"))
    j = Job.create("b")
    j.save("clips.json", [CLIP])
    return j


def answers(monkeypatch, *replies):
    asked, left = [], list(replies)

    def fake(system, user, schema, name):
        asked.append(user)
        return {"cuts": [], "restore": [], "misheard": [], "topic": "t", "summary": "s", **left.pop(0)}, "fake"
    monkeypatch.setattr(director.llm, "complete_json", fake)
    return asked


def cut(a, b, kind="weak"):
    return {"from_word": a, "to_word": b, "kind": kind, "why": "slow"}


def test_director_corrects_itself_when_the_length_is_off(job, monkeypatch):
    asked = answers(monkeypatch, {"cuts": [cut(80, 99)]}, {"cuts": [cut(0, 19)]})
    ws = spoken()
    out = director.direct(job, [CLIP], ws, Brief(length="target", target_s=60), {})
    assert len(asked) == 2 and "It came out at 80 s" in asked[1]
    assert 55 <= out["seconds"] <= 63 and out["seconds_before"] > 95
    assert ws[0].reason == "director" and ws[0].why == "slow" and not ws[50].cut


def test_keep_everything_only_allows_retakes_and_requests(job, monkeypatch):
    answers(monkeypatch, {"cuts": [cut(0, 9), cut(20, 24, "retake"), cut(30, 34, "asked")]})
    ws = spoken()
    director.direct(job, [CLIP], ws, Brief(), {})
    assert [w.id for w in ws if w.cut] == [*range(20, 25), *range(30, 35)]


def test_runaway_director_is_ignored(job, monkeypatch):
    answers(monkeypatch, {"cuts": [cut(0, 98)]}, {})
    ws = spoken()
    out = director.direct(job, [CLIP], ws, Brief(length="target", target_s=60), {})
    assert not any(w.cut for w in ws) and "nothing was cut" in out["summary"]


def test_misheard_words_and_known_names_reach_the_captions(monkeypatch):
    ws = [Word(id=i, clip="c1", text=t, start=i, end=i + .9) for i, t in enumerate("Hiddock Ojima ka Brecchies game".split())]
    ws[4].cut, ws[4].reason = True, "director"
    monkeypatch.setattr(polish.llm, "complete_json", lambda *a: (
        {"display": [{"id": 1, "text": "Ojima"}], "cut": [], "restore": [4], "keep_together": []}, "fake"))
    polish.polish(ws, misheard={0: "Hideo", 1: "Kojima"}, names={"brecchies": "Brackeys"})
    assert [w.shown for w in ws[:4]] == ["Hideo", "Kojima", "ka", "Brackeys"]
    assert ws[4].cut                                     # the light model can't undo the director


def test_pace_changes_the_pauses():
    ws = spoken(20, step=1.4)                            # 0.5 s pauses
    n = {p: total(kept_ranges(ws, [CLIP], None, p)) for p in ("relaxed", "normal", "snappy")}
    assert n["relaxed"] > n["normal"] > n["snappy"]


@pytest.mark.parametrize("style", ["highlight", "plain", "single", "pop"])
def test_caption_styles(style, tmp_path):
    ws = [Word(id=i, clip="c1", text=t, start=i, end=i + .9) for i, t in enumerate(["naya", "GTA", "6"])]
    placed = place_words(ws, [Range(clip="c1", start=0, end=4)])
    text = captions.write_ass(placed, [[0, 1, 2]], tmp_path / "c.ass", 4, look=Look(style=style, color="#112233"),
                              keep=[[1, 2]]).read_text(encoding="utf-8")
    said = [x for x in text.splitlines() if x.startswith("Dialogue")]
    assert "&H332211&" in text
    assert len(said) == {"highlight": 3, "pop": 3, "plain": 1, "single": 2}[style]
    if style == "single":
        assert said[1].endswith("GTA 6")
    if style == "pop":
        assert said[0].count("alpha&HFF&") == 2 and "alpha" not in said[2]


def test_plan_follows_the_brief():
    ws = spoken(60)
    p = EditPlan(ranges=[Range(clip="c1", start=0, end=60)])
    data = {"segments": [{"from_word": 3, "to_word": 5, "layout": "face", "media": "", "zoom": 1.2, "zoom_style": "impact"}],
            "overlays": [{"at_word": i, "until_word": i + 1, "kind": "photo", "query": "x"} for i in range(5, 55, 4)],
            "music": {"mood": "", "energy": "low"}, "hooks": ["One", "Two", "Three", "Four"]}

    def run(**k):
        return visual.validate(data, [CLIP], ws, p.model_copy(deep=True), Brief(**k))
    assert run().segments[0].zoom_style == "impact" and run().hook_options == ["One", "Two", "Three"] and run().hook_text == "One"
    assert run(zooms="none").segments == [] and run(images="none").overlays == []
    assert len(run(images="lots").overlays) == 13 > len(run().overlays) == 12


def test_what_the_user_set_while_checking_the_cut_survives():
    mine = EditPlan(segments=[Segment(id="s1", from_word=5, to_word=8, zoom=1.5)], hook_text="Mine",
                    overlays=[Overlay(id="o1", at_word=20, until_word=22, asset="a")], music=Music(track="my.mp3"))
    new = EditPlan(segments=[Segment(id="s1", from_word=7, to_word=9, zoom=1.1), Segment(id="s2", from_word=30, to_word=32, zoom=1.1)],
                   overlays=[Overlay(id="o1", at_word=21, until_word=25), Overlay(id="o2", at_word=40, until_word=42)], hook_text="AI")
    visual._keep_mine(new, mine)
    assert [(s.from_word, s.zoom) for s in new.segments] == [(5, 1.5), (30, 1.1)] and len({s.id for s in new.segments}) == 2
    assert [o.at_word for o in new.overlays] == [20, 40] and new.hook_text == "Mine" and new.music.track == "my.mp3"


def test_check_the_cut_then_finish(job, monkeypatch):
    monkeypatch.setattr(pipeline, "render_job", lambda j, q="preview": j.set_status("ready") or j.dir / "x.mp4")
    monkeypatch.setattr(pipeline.llm, "available", lambda: ["fake"])
    monkeypatch.setattr(pipeline.director, "direct", lambda *a: {"summary": "s", "topic": "", "seconds": 1, "seconds_before": 2})
    monkeypatch.setattr(pipeline.polish, "polish", lambda *a, **k: ([], "fake"))
    planned = []
    monkeypatch.setattr(pipeline.visual, "make_plan", lambda j, c, w, p, **k: (planned.append(1), (p, "fake"))[1])
    job.save("brief.json", Brief(check_cut=True, pace="snappy", look=Look(style="pop")))
    pipeline._edit(job, [CLIP], Transcript(provider="t", words=spoken(20)), True, "preview", 0)
    assert job.status()["awaiting"] == "cut" and not planned
    p = job.load("plan.json", EditPlan)
    assert p.pace == "snappy" and p.look.style == "pop"
    edits.edit_words(job, cut=[3])
    assert job.status()["awaiting"] == "cut"
    pipeline.finish(job)
    assert planned and job.status()["awaiting"] is None and job.status()["state"] == "ready"
    assert job.load("words.json", list[Word])[3].cut and history.entries(job)[-1] == "Images, zooms and music"


def test_edits_made_while_the_ai_plans_stay(job, monkeypatch):
    """Planning and image search take minutes and the page can be used meanwhile."""
    ws = spoken(40)
    job.save("words.json", ws)
    job.save("clips.json", [CLIP])
    job.save("brief.json", Brief())
    first = pipeline.plan_from_words(job, [CLIP], ws, fresh=True)
    rendered = []

    def planner(j, c, w, p, **k):
        p.segments = [Segment(id="s1", from_word=2, to_word=4, zoom=1.2), Segment(id="s2", from_word=30, to_word=32, zoom=1.2)]
        p.overlays = [Overlay(id="o1", at_word=10, until_word=12, asset="a1"), Overlay(id="o2", at_word=20, until_word=22, asset="a2")]
        p.hook_text, p.hook_options, p.music = "AI hook", ["AI hook"], Music(track="ai.mp3")
        during()
        return p, "fake"
    monkeypatch.setattr(pipeline.visual, "make_plan", planner)
    monkeypatch.setattr(pipeline.visual, "resolve_assets", lambda *a: None)
    monkeypatch.setattr(pipeline.music, "mark_used", lambda *a: None)
    monkeypatch.setattr(pipeline, "render_job", lambda j, q="preview": rendered.append(j.load("plan.json", EditPlan)) or j.dir / "x.mp4")

    def during():
        edits.edit_words(job, cut=[0, 1])
        edits.set_look(job, style="pop")
    pipeline._dress(job, [CLIP], False, "preview", 0, {})
    p = rendered[-1]
    assert sum(r.end - r.start for r in p.ranges) < sum(r.end - r.start for r in first.ranges)
    assert not {0, 1} & {i for g in p.captions for i in g} and p.look.style == "pop"
    assert len(p.segments) == 2 and len(p.overlays) == 2 and p.hook_text == "AI hook" and p.music.track == "ai.mp3"
    assert p.version > first.version + 2
    # Undo takes back one change of the user, not what the AI made in the meantime.
    edits.undo(job)
    p = job.load("plan.json", EditPlan)
    assert p.look.style != "pop" and len(p.overlays) == 2 and p.music.track == "ai.mp3"
    edits.undo(job)
    p = job.load("plan.json", EditPlan)
    assert p.ranges == first.ranges and len(p.segments) == 2 and not job.load("words.json", list[Word])[0].cut


def test_what_the_user_adds_while_the_ai_plans_wins():
    old = Overlay(id="o1", at_word=1, until_word=2, query="x")
    gone = Segment(id="s1", from_word=50, to_word=52, zoom=1.3)
    start = EditPlan(overlays=[old], segments=[gone], hook_text="Old")
    ai = EditPlan(hook_text="Old", music=Music(track="ai.mp3"), segments=[Segment(id="s101", from_word=30, to_word=31), gone],
                  overlays=[old.model_copy(update={"id": "o4", "asset": "found"}), Overlay(id="o5", at_word=10, until_word=12), Overlay(id="o2", at_word=20, until_word=22)])
    now = EditPlan(version=3, overlays=[old, Overlay(id="o2", at_word=11, until_word=13, asset="mine")], hook_text=None, music=Music(track="my.mp3"))
    out = visual.keep_meanwhile(ai, start, now)
    assert [(o.at_word, o.asset) for o in out.overlays] == [(1, "found"), (11, "mine"), (20, None)]
    assert len({o.id for o in out.overlays}) == 3 and out.overlays[1].id == "o2"
    assert [s.from_word for s in out.segments] == [30]      # the removed zoom doesn't come back
    assert out.hook_text is None and out.music.track == "my.mp3" and out.version == 3
    assert ai.overlays[2].id == "o2" and visual.keep_meanwhile(ai, start, start).overlays == ai.overlays


def test_ask_ai_changes_captions_and_pace(job):
    ws = spoken(20, step=1.4)
    job.save("words.json", ws)
    job.save("plan.json", EditPlan(ranges=[Range(clip="c1", start=0, end=28)]))
    good, notes = ai_edit.validate([{"op": "caption_style", "text": "single #ff0000 L"}, {"op": "pace", "text": "Snappy"},
                                    {"op": "caption_style", "text": "fancy"}], set(range(20)), {"c1"})
    assert len(good) == 2 and len(notes) == 1
    ai_edit.apply_ops(job, good, "AI")
    p = job.load("plan.json", EditPlan)
    assert p.look == Look(style="single", color="#FF0000", size="l") and p.pace == "snappy" and len(p.ranges) > 5
    assert history.entries(job) == ["AI"]
    edits.undo(job)
    edits.set_look(job, style="plain")
    assert job.load("plan.json", EditPlan).look.color == "#FFFFFF"


def test_suggestions_from_past_videos(tmp_path, monkeypatch):
    monkeypatch.setenv("EDITOR_JOBS_DIR", str(tmp_path / "jobs"))
    assert briefs.suggestions() == []
    for i in range(3):
        j = Job.create(f"v{i}")
        j.save("brief.json", Brief())
        j.save("words.json", [Word(id=0, clip="c1", text="Ojima", start=0, end=1, display="Kojima" if i else None)])
        j.save("plan.json", EditPlan(ranges=[Range(clip="c1", start=0, end=1)], look=Look(style="pop"), overlays=[Overlay(id="o1", at_word=0, until_word=0)],
                                     segments=[Segment(id="s1", from_word=0, to_word=0, zoom=1.2)], music=Music(track="a.mp3", volume_db=-12 + i)))
    by = {s["id"].split(":")[0]: s for s in briefs.suggestions()}
    assert set(by) == {"name", "look", "music_db"} and by["music_db"]["set"] == {"music_db": -11}
    for s in by.values():
        briefs.answer(s["id"], accept=s is not by["look"])
    p = briefs.prefs()
    assert p.names == {"ojima": "Kojima"} and p.brief.music_db == -11 and p.brief.look.style == "highlight"
    assert briefs.suggestions() == []
