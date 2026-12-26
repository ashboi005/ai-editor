import subprocess

import cv2
import numpy as np
import pytest

from editor import ai_edit, cast, edits, history, people, timeline
from editor.job import Job
from editor.models import Clip, EditPlan, Range, Role, Segment, Word

W, H, FPS = 1920, 1080, 30
LEFT, RIGHT = (300, 700, 400, 226), (1200, 700, 400, 226)      # two call tiles, in pixels
GREEN = (89, 163, 36)                                           # BGR of the speaking border


def tile(seed: int) -> np.ndarray:
    small = np.random.default_rng(seed).integers(30, 230, (4, 6, 3), np.uint8)
    return cv2.resize(small, (400, 226), interpolation=cv2.INTER_NEAREST)


def frame(lit: tuple | None) -> np.ndarray:
    f = np.zeros((H, W, 3), np.uint8)
    for (x, y, w, h), seed in ((LEFT, 1), (RIGHT, 2)):
        f[y:y + h, x:x + w] = tile(seed)
        if (x, y, w, h) == lit:
            cv2.rectangle(f, (x, y), (x + w - 1, y + h - 1), GREEN, 6)
    return f


@pytest.fixture(scope="module")
def call(tmp_path_factory):
    """9 s of a call: the left person talks, then the right one (3-6 s), then the left one again."""
    path = tmp_path_factory.mktemp("call") / "call.mp4"
    p = subprocess.Popen(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{W}x{H}", "-r", "5", "-i", "-",
                          "-r", str(FPS), "-c:v", "libx264", "-preset", "ultrafast", "-crf", "12", "-pix_fmt", "yuv420p", str(path)], stdin=subprocess.PIPE)
    for n in range(45):
        p.stdin.write(frame(RIGHT if 15 <= n < 30 else LEFT).tobytes())
    p.stdin.close()
    assert p.wait() == 0
    return path


@pytest.fixture
def job(tmp_path, call):
    j = Job(tmp_path / "job")
    (j.dir / "media").mkdir(parents=True)
    (j.dir / "media" / "c1.mp4").write_bytes(call.read_bytes())
    j.save("clips.json", [Clip(id="c1", src="call.mp4", role=Role.talk, media="media/c1.mp4", width=W, height=H, duration=9, frame="fitblur")])
    j.save("words.json", [Word(id=i + 1, clip="c1", text=f"w{i + 1}", start=i * .5 + .1, end=i * .5 + .45, conf=1) for i in range(18)])
    j.save("plan.json", EditPlan(ranges=[Range(clip="c1", start=0, end=9)]))
    return j


def state(j):
    return j.load("clips.json", list[Clip]), j.load("words.json", list[Word]), j.load("plan.json", EditPlan)


def shots(j):
    clips, words, plan = state(j)
    return people.views(j, clips, plan.segments, timeline.place_words(words, plan.ranges), 9.0, FPS)


def said(j):
    return [w.who for w in j.load("words.json", list[Word])]


def test_border_is_seen_and_nothing_else():
    got = people.borders(frame(RIGHT))
    assert len(got) == 1 and max(abs(a - b) for a, b in zip(got[0], RIGHT)) <= 6
    assert people.borders(frame(None)) == []
    full = frame(None)
    full[100:400, 100:600] = GREEN                    # something green isn't a border
    assert people.borders(full) == []


def test_thin_border_with_holes_is_still_seen():
    f = frame(None)
    x, y, w, h = LEFT
    cv2.rectangle(f, (x, y), (x + w - 1, y + h - 1), GREEN, 2)
    for cx in range(x + 20, x + w - 20, 60):         # what compression does to a thin line
        f[y - 2:y + 3, cx:cx + 3] = f[y + h - 3:y + h + 2, cx:cx + 3] = 0
    f[y + 60:y + 63, x - 2:x + 3] = 0
    got = people.borders(f)
    assert len(got) == 1 and max(abs(a - b) for a, b in zip(got[0], LEFT)) <= 4


def test_crop_isnt_blown_up_too_far():
    clip = Clip(id="c1", src="x", role=Role.talk, width=W, height=H, duration=1)
    (_, _, cw, ch), how = people.View((.03, .03, .46, .45), (.29, .34, .1, .2)).crop(clip, 1080, 1920, 1080)
    assert 1080 / cw <= people.MAX_BLOWUP + .05 and how == "fitblur"
    (_, _, cw, _), how = people.View((.1, .05, .78, .78)).crop(clip, 1080, 1920, 1080)
    assert how == "fill" and 1080 / cw < 2.4          # the big tile still fills the frame


def test_find_links_words_and_crops_to_who_talks(job):
    cast.find(job)
    found = people.load(job)
    assert found.how == "border" and len(found.people) == 2
    who = said(job)
    assert who[:6] == ["p1"] * 6 and who[7:12] == ["p2"] * 5 and who[13:] == ["p1"] * 5
    clips, _, _ = state(job)
    assert clips[0].frame == "speaker"
    s = shots(job)
    assert [x.who for x in s] == ["p1", "p2", "p1"] and s[0].start == 0 and all(a.end == b.start for a, b in zip(s, s[1:]))
    (x, y, w, h), how = s[1].view.crop(clips[0], 1080, 1920, 1080)
    assert RIGHT[0] <= x and x + w <= RIGHT[0] + RIGHT[2] and RIGHT[1] <= y and y + h <= RIGHT[1] + RIGHT[3] and how == "fitblur"
    history.undo(job)
    assert people.load(job) is None and not any(said(job)) and state(job)[0][0].frame == "fitblur"


def test_short_turns_dont_move_the_picture(job):
    cast.find(job)
    cast.assign(job, [3], "p2")                       # half a second of "haan"
    assert said(job)[2] == "p2" and [x.who for x in shots(job)] == ["p1", "p2", "p1"]


def test_words_by_border_keep_the_one_who_was_talking():
    words = [Word(id=i, clip="c1", text="x", start=i * .5, end=i * .5 + .4, conf=1) for i in range(4)]
    box = (0, 0, .2, .2)
    lit = {"c1": [people.Spot(who="p1", start=.2, end=2, box=box), people.Spot(who="p2", start=.9, end=2, box=box)]}
    assert set(people.by_spots(words, lit).values()) == {"p1"}


def test_correct_name_and_merge(job):
    cast.find(job)
    cast.assign(job, [1, 2], "new", "Riya")
    assert said(job)[:3] == ["p3", "p3", "p1"] and people.names(job, people.load(job))["p3"] == "Riya"
    cast.show(job, 1, 2, "p2")
    cast.rename(job, "p1", " riya ")                  # the same name: one person after all
    assert said(job)[:3] == ["p1"] * 3 and [p.id for p in people.load(job).people] == ["p1", "p2"]
    history.undo(job)
    assert said(job)[:3] == ["p3", "p3", "p1"] and len(people.load(job).people) == 3
    with pytest.raises(edits.EditError):
        cast.assign(job, [1], "p9")


def test_show_someone_else_or_everyone(job):
    cast.find(job)
    cast.show(job, 1, 3, "p2")
    assert [x.who for x in shots(job)] == ["p2", "p1", "p2", "p1"]
    cast.show(job, 1, 3, "all")
    assert shots(job)[0].view is None
    cast.show(job, 1, 3, "")
    assert state(job)[2].segments == [] and shots(job)[0].who == "p1"


def test_a_place_marked_by_hand_counts(job, monkeypatch):
    monkeypatch.setattr(people, "find", lambda *a, **k: (people.People(how="voices", people=[people.Person(id="p1")]), {i: "p1" for i in range(1, 19)}))
    cast.find(job)
    assert all(s.view is None for s in shots(job))    # voices don't say where anybody is
    with pytest.raises(edits.EditError):
        cast.show(job, 1, 2, "p1")
    cast.place(job, "p1", "c1", [.5, .1, .3, .5])
    assert shots(job)[0].view.box == pytest.approx((.5, .1, .3, .5), abs=.02)


def test_voices_when_there_is_no_border(job, monkeypatch):
    from editor import transcribe
    clips, words, _ = state(job)
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=d=9", str(job.dir / "media" / "c1.flac")], check=True)
    clips[0].audio = "media/c1.flac"
    monkeypatch.setattr(people, "_by_border", lambda *a: None)
    monkeypatch.setattr(transcribe, "speakers", lambda f: [(0, 3, 4), (3, 9, 0)])
    found, who = people.find(job, clips, words)
    assert found.how == "voices" and who[1] == "p2" and who[12] == "p1"       # p1 = who talks the most
    assert people.find(job, clips, words, voices=False) is None               # never by itself: it costs a request


def test_looking_again_keeps_names_and_places(job):
    cast.find(job)
    cast.rename(job, "p2", "Riya")
    cast.place(job, "p2", "c1", [.6, .6, .2, .2])
    cast.assign(job, [1], "p2")
    cast.show(job, 15, 16, "p2")
    cast.find(job)
    found = people.load(job)
    pid = next(i for i, n in people.names(job, found).items() if n == "Riya")
    assert pid in found.places and said(job)[8] == pid and said(job)[0] != pid
    assert state(job)[2].segments[0].show == pid


def test_zoom_on_a_drawn_box_and_a_person(job):
    cast.find(job)
    cast.zoom_to(job, 1, 4, box=[.2, .7, .05, .05])
    s = state(job)[2].segments[0]
    assert s.zoom > 1.5 and s.zoom_at == pytest.approx([.225, .725]) and shots(job)[0].view is not None
    cast.zoom_to(job, 1, 4, box=[.8, .1, .1, .1])     # not in this person's tile: the whole picture shows
    assert shots(job)[0].view is None
    cast.zoom_to(job, 1, 4, person="p2")
    assert state(job)[2].segments[0].zoom_at == pytest.approx([(RIGHT[0] + 200) / W, (RIGHT[1] + 113) / H], abs=.02)
    for bad in ([.1, .1, 0, 0], [1, 2], "x"):
        with pytest.raises(edits.EditError):
            cast.zoom_to(job, 1, 4, box=bad)


def test_ai_finds_things_and_knows_people(job, monkeypatch):
    cast.find(job)
    asked = []

    def look(system, content, schema, name, **k):
        asked.append(content[0][0])
        hit = "car" in content[0][0]
        return {"pictures": [{"number": n, "found": hit, "box": [100, 700, 300, 800] if hit else []} for n in (1, 2, 3)]}, "test"
    monkeypatch.setattr(cast.llm, "gemini_vision", look)
    ops, notes = ai_edit.validate([
        {"op": "zoom", "ids": [1, 4], "text": "impact", "target": "find: the red car"},
        {"op": "zoom", "ids": [15, 16], "text": "1.4", "target": "find: a dog"},
        {"op": "zoom", "ids": [8, 9], "text": "", "target": "p2"},
        {"op": "show", "ids": [11, 12], "text": "", "target": "all"},
        {"op": "who", "ids": [5, 6], "text": "", "target": "p2"},
        {"op": "name", "ids": [], "text": "Riya", "target": "p2"},
        {"op": "frame", "ids": [], "text": "speaker", "target": "c1"},
        {"op": "who", "ids": [5], "text": "", "target": "p7"}], set(range(1, 19)), {"c1"}, person_ids={"p1", "p2"})
    assert len(ops) == 7 and len(notes) == 1
    failed = ai_edit.apply_ops(job, ops, "AI")
    assert len(failed) == 1 and "a dog" in failed[0] and len(asked) == 2
    _, words, plan = state(job)
    segs = {s.from_word: s for s in plan.segments}
    assert segs[1].zoom_at == pytest.approx([.75, .2]) and segs[1].zoom_style == "impact"
    assert segs[8].zoom > 1 and segs[11].show == "all" and 15 not in segs
    assert words[4].who == "p2" and people.names(job, people.load(job))["p2"] == "Riya"
    history.undo(job)                                 # one step, however many changes
    assert state(job)[2].segments == [] and said(job)[4] == "p1"


def test_old_previews_stay_valid(job):
    from editor.pipeline import looks
    clips, words, plan = state(job)
    before = looks(job, clips, words, plan)
    for w in words:
        w.who = "p1"
    assert looks(job, clips, words, plan) == before   # knowing who talks changes nothing in the picture
    plan.segments = [Segment(id="s1", from_word=1, to_word=3, zoom=1.2)]
    assert looks(job, clips, words, plan) != before


def test_quota_used_up_goes_to_the_next_model_at_once(monkeypatch):
    import importlib

    import httpx

    from editor import llm
    importlib.reload(llm)                             # the real function; conftest turns it off
    monkeypatch.setenv("GEMINI_API_KEY", "test")
    calls = []

    def post(url, json, **k):
        calls.append(json["model"])
        if json["model"] == "a":
            return httpx.Response(429, text="You exceeded your current quota")
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"ok": 1}'}}]})
    monkeypatch.setattr(llm.httpx, "post", post)
    schema = {"type": "object", "properties": {"ok": {"type": "integer"}}, "required": ["ok"]}
    for _ in range(2):
        assert llm.gemini_vision("s", [("x", None)], schema, "n", models=["a", "b"])[0] == {"ok": 1}
    assert calls == ["a", "b", "b"]                   # and isn't asked again for a while
