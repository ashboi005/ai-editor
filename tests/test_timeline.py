"""Timeline mode: cuts by hand to the frame, and what the page is told to draw."""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from editor import cuts, edits, llm, timeview
from editor.ai_edit import apply_ops
from editor.models import EditPlan, Range, Trim, Word
from editor.web.app import create_app
from editor.worker import Worker
from tests.conftest import FIXTURE
from tests.test_edits import job, words_of  # noqa: F401 - fixture

FPS = 30


def plan_of(job) -> EditPlan:  # noqa: F811
    return job.load("plan.json", EditPlan)


def frames(plan, clip="c1"):
    return cuts.of_clip(plan.ranges, clip, FPS)


def test_spans():
    assert cuts.union([(0, 10), (20, 30)], [(10, 12), (29, 40)]) == [(0, 12), (20, 40)]
    assert cuts.subtract([(0, 10), (20, 30)], [(5, 25)]) == [(0, 5), (25, 30)]
    auto, wanted = [(0, 100), (150, 200)], [(0, 120), (160, 200)]
    trims = cuts.difference("c1", auto, wanted, FPS)
    assert [(round(t.start * FPS), round(t.end * FPS), t.keep) for t in trims] == [(100, 120, True), (150, 160, False)]


def test_a_dragged_edge_lands_on_the_frame_and_nothing_else_moves(job):  # noqa: F811
    before = frames(plan_of(job))
    i = next(n for n in range(len(before) - 1) if before[n + 1][0] - before[n][1] > 20)
    (s, e), nxt = before[i], before[i + 1]
    edits.set_span(job, "c1", e / FPS, (e + 13) / FPS, True)
    assert frames(plan_of(job)) == [*before[:i], (s, e + 13), nxt, *before[i + 2:]]
    edits.set_span(job, "c1", (e + 5) / FPS, (e + 13) / FPS, False)
    assert frames(plan_of(job)) == [*before[:i], (s, e + 5), nxt, *before[i + 2:]]
    assert edits.undo(job) and edits.undo(job)
    assert frames(plan_of(job)) == before


def test_words_follow_the_cut(job):  # noqa: F811
    before = frames(plan_of(job))
    gone = [w for w in words_of(job) if w.cut and w.clip == "c1"]
    w = gone[0]
    a = max((e for s, e in before if e <= w.start * FPS + 5), default=0)
    b = min((s for s, e in before if s >= w.end * FPS - 5), default=int(w.end * FPS) + 5)
    edits.set_span(job, "c1", a / FPS, b / FPS, True)            # uncut
    assert not words_of(job)[w.id].cut
    assert any(w.id in g for g in plan_of(job).captions)
    assert any(s <= a and e >= b for s, e in frames(plan_of(job)))
    kept = next(x for x in words_of(job) if not x.cut and x.clip == "c1" and x.id > w.id)
    edits.set_span(job, "c1", kept.start, kept.end, False)
    after = words_of(job)[kept.id]
    assert after.cut and after.reason == "manual"
    assert not any(kept.id in g for g in plan_of(job).captions)


def test_hand_cuts_survive_other_edits_until_the_words_are_decided_again(job):  # noqa: F811
    before = frames(plan_of(job))
    s, e = before[1]      # a long cut follows
    edits.set_span(job, "c1", e / FPS, (e + 6) / FPS, True)
    far = next(w for w in reversed(words_of(job)) if not w.cut)
    edits.edit_words(job, cut=[far.id])
    edits.set_look(job, size="l")
    assert frames(plan_of(job))[1] == (s, e + 6)
    # Trimmed into the last word, then the AI box brings that word back: whole again.
    last = [w for w in words_of(job) if not w.cut and w.clip == "c1" and w.end * FPS <= e + 6][-1]
    edits.set_span(job, "c1", last.start, (e + 6) / FPS, False)
    assert words_of(job)[last.id].cut
    apply_ops(job, [{"op": "restore", "ids": [last.id]}], "AI")
    assert not words_of(job)[last.id].cut
    assert any(a <= last.start * FPS + 1 and b >= last.end * FPS - 1 for a, b in frames(plan_of(job)))
    # A pause brought back goes again with the words around it.
    apply_ops(job, [{"op": "cut", "ids": [w.id for w in words_of(job) if w.clip == "c1" and w.start * FPS < e]}], "AI")
    assert all(a >= e - 1 for a, b in frames(plan_of(job)))


def test_leftovers_without_a_word_are_not_kept():
    words = [Word(id=0, clip="c", text="a", start=0, end=1), Word(id=1, clip="c", text="b", start=3, end=4)]
    # The words now end the piece 4 frames after the part that was cut by hand.
    out = cuts.apply([Range(clip="c", start=0, end=1.2)], [Trim(clip="c", start=0.9, end=1.07, keep=False)], words, FPS)
    assert cuts.of_clip(out, "c", FPS) == [(0, 27)]
    assert cuts.apply([Range(clip="c", start=0, end=1.23)], [], words, FPS)[0].end == 1.23


def test_mistakes_are_refused_and_leave_no_undo_step(job):  # noqa: F811
    (s, e), *_ = frames(plan_of(job))
    for args in (("c1", s / FPS, e / FPS, True), ("c1", 1e4, 1e4 + 1, True), ("nope", 0, 1, True)):
        with pytest.raises(edits.EditError):
            edits.set_span(job, *args)
    for clip in ("c1", "c2"):
        try:
            edits.set_span(job, clip, 0, 1e4, False)
        except edits.EditError as err:
            assert "whole video" in str(err) and clip == "c2"
    assert plan_of(job).ranges


def test_split_delete_one_side_and_join(job):  # noqa: F811
    s, e = max(frames(plan_of(job)), key=lambda x: x[1] - x[0])
    mid = (s + e) // 2
    edits.set_split(job, "c1", mid / FPS)
    assert (s, e) in frames(plan_of(job))              # only a mark: the video is the same
    with pytest.raises(edits.EditError):
        edits.set_split(job, "c1", mid / FPS)
    edits.set_span(job, "c1", mid / FPS, e / FPS, False)
    assert (s, mid) in frames(plan_of(job))
    edits.set_span(job, "c1", mid / FPS, e / FPS, True)
    assert (s, e) in frames(plan_of(job)) and not plan_of(job).splits
    edits.set_split(job, "c1", mid / FPS)
    edits.set_split(job, "c1", mid / FPS, on=False)
    assert not plan_of(job).splits


def test_moving_a_zoom_keeps_its_settings(job):  # noqa: F811
    kept = [w.id for w in words_of(job) if not w.cut]
    edits.set_zoom(job, kept[0], kept[3], 1.3, "impact")
    edits.set_zoom(job, kept[6], kept[12], 1.5, "smooth")
    a, b = plan_of(job).segments
    edits.place_segment(job, a.id, kept[8], kept[9])   # into the middle of the other one
    segs = plan_of(job).segments
    assert len({s.id for s in segs}) == 3
    moved = next(s for s in segs if s.id == a.id)
    assert (moved.from_word, moved.to_word, moved.zoom, moved.zoom_style) == (kept[8], kept[9], 1.3, "impact")
    assert [s.zoom for s in segs] == [1.5, 1.3, 1.5]


# ---- through the web app -------------------------------------------------------------------
@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("EDITOR_JOBS_DIR", str(tmp_path / "jobs"))
    monkeypatch.setenv("EDITOR_ALLOW_FIXTURE", "1")
    monkeypatch.setattr(llm, "available", lambda: [])
    with TestClient(create_app(Worker(sync=True), purge_enabled=False)) as c:
        yield c


def test_timeline_through_the_app(client, media):
    items = [("talk1", "talk"), ("talk2", "talk"), ("broll", "broll")]
    r = client.post("/api/jobs", files=[("files", (media[k].name, media[k].read_bytes(), "video/mp4")) for k, _ in items],
                    data={"meta": json.dumps({"use_llm": False, "fixture": str(FIXTURE), "items": [{"role": x} for _, x in items]})})
    url = f"/api/jobs/{r.json()['id']}"
    plain = client.get(url).json()
    assert "timeline" not in plain and plain["status"]["state"] == "ready", plain["status"]
    old = plain["preview"]["version"]
    kept = [w["id"] for w in plain["words"] if not w["cut"]]

    # On the timeline a change comes back at once and renders nothing.
    s = client.post(url + "/segments?live=1", json={"from_word": kept[0], "to_word": kept[4], "layout": "split", "media": "c3"}).json()
    t = s["timeline"]
    assert t["version"] == s["plan"]["version"] > s["preview"]["version"] == old
    assert t["segs"][0]["layout"] == "split" and t["segs"][0]["media"] == "c3" and t["segs"][0]["t"] == 0
    assert abs(sum(b["e"] - b["s"] for b in t["blocks"]) - t["length"]) < 0.05
    assert t["caps"]["lines"] and all(x["te"] > x["t"] for x in t["caps"]["lines"])

    s = client.post(url + "/zoom?live=1", json={"from_word": kept[6], "to_word": kept[9], "zoom": 1.3, "style": "smooth"}).json()
    assert [x["zoom"]["z"] for x in s["timeline"]["segs"] if x["zoom"]] == [1.3]
    s = client.post(url + "/overlays/upload?live=1", data={"at_word": kept[6], "until_word": kept[7]},
                    files={"file": ("logo.png", media["logo"].read_bytes(), "image/png")}).json()
    card = s["timeline"]["cards"][0]
    assert client.get(card["url"]).status_code == 200 and 0 <= card["y"] < 1

    # Stretched by hand it stays up as long as asked, past the usual 5 seconds.
    s = client.post(f"{url}/overlays/{card['id']}/place?live=1", json={"from_word": kept[2], "to_word": kept[-1]}).json()
    longer = s["timeline"]["cards"][0]
    assert longer["te"] - longer["t"] > 5

    b = s["timeline"]["blocks"][0]
    s = client.post(url + "/split?live=1", json={"clip": b["clip"], "t": b["s"] + (b["e"] - b["s"]) / 2}).json()
    assert len(s["timeline"]["blocks"]) == len(t["blocks"]) + 1 and len(s["timeline"]["runs"]) == len(t["runs"])
    s = client.post(url + "/span?live=1", json={"clip": b["clip"], "start": b["s"], "end": b["s"] + 0.2, "keep": False}).json()
    assert round((s["timeline"]["blocks"][0]["s"] - b["s"]) * FPS) == 6
    assert client.post(url + "/span?live=1", json={"clip": "c9", "start": 0, "end": 1, "keep": True}).status_code == 400
    assert s["preview"]["version"] == old

    # The files the page plays, made on demand.
    m = client.get(url + "/live/c1").json()
    assert client.get(m["video"]).status_code == client.get(m["strip"]).status_code == 200
    assert m["wave"] and max(m["wave"]) <= 100
    assert "wave" not in client.get(url + "/live/c3").json()
    assert client.get(url + "/live/c9").status_code == 404

    # Asking for a render still renders, and it matches the timeline's length.
    s = client.post(url + "/render?live=1", json={"quality": "preview"}).json()
    assert s["preview"]["version"] == s["plan"]["version"]
    from editor import ff
    from editor.job import Job
    out = Job.open(r.json()["id"]).dir / "out" / Path(s["preview"]["url"].split("?")[0]).name
    assert abs(float(ff.probe(out)["format"]["duration"]) - s["timeline"]["length"]) < 0.1


def test_wave_is_flat_for_silence():
    import numpy as np
    assert timeview._wave(np.zeros(0)) == []
    assert max(timeview._wave(np.full(500, -60.0))) == 0
