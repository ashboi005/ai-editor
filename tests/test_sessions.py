"""Clips mode: topics in a long recording become separate videos."""

import json
from pathlib import Path

import pytest

from editor import ff, sessions, transcribe
from editor.brief import Brief
from editor.job import Job
from editor.models import Clip, Role, Transcript, Word
from editor.sessions import Request, Topic, Want
from tests.conftest import FIXTURE
from tests.test_web import client, upload  # noqa: F401


def talk(n=60, gap_every=6, clip="c1"):
    """One word a second, a pause after every 6th: ten lines of six words."""
    out, t = [], 0.0
    for i in range(n):
        out.append(Word(id=i, clip=clip, text=f"w{i}", start=t, end=t + .9))
        t += 1.0 + (2.0 if i % gap_every == gap_every - 1 else 0)
    return out


@pytest.fixture
def session(tmp_path, monkeypatch, media):
    monkeypatch.setenv("EDITOR_JOBS_DIR", str(tmp_path / "jobs"))
    j = Job.create("call")
    j.save("clips.json", [Clip(id="c1", src=str(media["talk1"]), role=Role.talk, width=360, height=640, duration=12)])
    j.save("transcript.json", Transcript(provider="t", words=talk()))
    return j


def clip(title, *spans, wanted=0):
    return {"title": title, "about": title, "why": "", "wanted": wanted,
            "spans": [{"from_line": a, "to_line": b} for a, b in spans]}


def test_lines_and_spans():
    ls = sessions.lines(talk())
    assert len(ls) == 10 and [w.id for w in ls[1]] == list(range(6, 12))
    # out of range, reversed, repeated and touching spans
    raw = clip("x", (1, 1), (2, 2), (5, 4), (9, 99), (2, 3))["spans"]
    assert sessions._spans(raw, ls) == [(0, 11), (48, 59), (12, 17)]
    assert sessions._spans([{"from_line": None, "to_line": 3}], ls) == []


def test_topics_follow_the_form(session, monkeypatch):
    seen = []
    replies = [{"clips": [clip("Unity", (1, 2), (8, 9), wanted=2), clip("GTA", (4, 5)), clip("Third", (6, 6))],
                "others": [clip("Blender", (7, 7)), clip("Nothing")], "missing": ["No talk about Godot."], "summary": "ok"},
               {"clips": [clip("New", (10, 10))], "others": [], "missing": [], "summary": ""}]
    monkeypatch.setattr(sessions, "_ask", lambda job, text: (seen.append(text), replies.pop(0))[1])
    r = Request(count=2, seconds=60, wants=[Want(topic="gta"), Want(topic="unity", seconds=30)], brief=Brief(prompt="funny bits"))
    now, later = sessions.find_topics(session, r)
    assert "exactly 2" in seen[0] and "2. about: unity; finished length about 30 s" in seen[0] and "funny bits" in seen[0]
    assert "L10 1:12" in seen[0]
    assert [(t.title, t.target) for t in now] == [("Unity", 30), ("GTA", 60)]
    assert now[0].spans == [(0, 11), (42, 53)]
    assert [t.title for t in later] == ["Third", "Blender"]
    s = sessions.load(session)
    assert s.notes == ["No talk about Godot."]
    # Searching again keeps the clips already made and tells the AI about them.
    s.topics[0].job = "somewhere"
    session.save("session.json", s)
    now, _ = sessions.find_topics(session, Request(seconds=None))
    assert "Unity: Unity" in seen[1] and "you decide" in seen[1]
    s = sessions.load(session)
    assert [t.title for t in s.topics] == ["Unity", "New"] and len({t.id for t in s.topics}) == 2
    assert now[0].target is None


def test_pieces_join_and_stay_under_the_limit():
    ws = [Word(id=i, clip="c1", text="x", start=i * 10, end=i * 10 + 1) for i in range(60)]
    by = {w.id: w for w in ws}
    assert len(sessions._pieces([(0, 0), (1, 1)], by)) == 2
    ps = sessions._pieces([(i, i) for i in range(0, 60, 2)], by)
    assert len(ps) <= sessions.MAX_PIECES and sum(len(p[3]) for p in ps) == 30
    back = sessions._pieces([(5, 5), (0, 0)], by)            # an order the user asked for is kept
    assert [p[1] for p in back] == [50, 0]


def test_a_clip_is_cut_from_the_recording(session):
    ws = [Word(id=i, clip="c1", text=f"w{i}", start=i, end=i + .8) for i in range(12)]
    session.save("transcript.json", Transcript(provider="t", words=ws))
    session.save("session.json", sessions.Session(request=Request(brief=Brief(pace="snappy", prompt="punchy")), topics=[
        Topic(id="t1", title="Two parts", about="A.", spans=[(1, 2), (8, 9)], target=30)]))
    child = sessions.make_clip(session, "t1")
    clips, words = child.load("clips.json", list[Clip]), child.load("transcript.json", Transcript).words
    assert [round(c.duration, 1) for c in clips] == [3.0, 3.0] and clips[0].frame == "fill"
    assert all(child.file(c.media).exists() and child.file(c.audio).exists() for c in clips)
    assert [(w.id, w.clip, w.text, round(w.start, 1)) for w in words] == [
        (0, "c1", "w1", .6), (1, "c1", "w2", 1.6), (2, "c2", "w8", .6), (3, "c2", "w9", 1.6)]
    b = child.load("brief.json", Brief)
    assert (b.length, b.target_s, b.pace) == ("target", 30, "snappy") and "Two parts" in b.prompt and b.prompt.endswith("punchy")
    assert sessions.load(session).topics[0].job == child.id and child.status()["parent"] == session.id


def test_failed_cut_leaves_nothing_behind(session, monkeypatch):
    session.save("session.json", sessions.Session(request=Request(), topics=[Topic(id="t1", title="T", spans=[(0, 5)])]))
    Path(session.load("clips.json", list[Clip])[0].src)
    monkeypatch.setattr(ff, "run", lambda a: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        sessions.make_clip(session, "t1")
    assert [j.id for j in Job.all()] == [session.id] and sessions.load(session).topics[0].job is None


def test_long_recordings_are_transcribed_in_parts(tmp_path, monkeypatch, media):
    monkeypatch.setenv("EDITOR_JOBS_DIR", str(tmp_path / "jobs"))
    monkeypatch.setattr(transcribe, "CHUNK_S", 4.0)
    j = Job.create("long")
    ff.run(["-i", str(media["talk1"]), "-map", "0:a:0", "-ac", "1", "-ar", "16000", str(j.media_dir / "c1.flac")])
    monkeypatch.setattr(transcribe, "_chunks", lambda a, d: [(0, 4), (4, 8), (8, 12)])
    fails = [1]

    def fake(audio, terms):
        if audio.name == "c1_001.flac" and fails and fails.pop():
            raise transcribe.TranscribeError("hiccup")
        return [{"text": audio.stem, "start": 1.0, "end": 3.9}]
    monkeypatch.setattr(transcribe, "PROVIDERS", {"deepgram": fake, "groq": fake})
    c = Clip(id="c1", src="x", role=Role.talk, width=1, height=1, duration=12, audio="media/c1.flac")
    out = transcribe.transcribe_long(j, [c])
    assert [(w.id, w.clip, w.text, w.start) for w in out.words] == [
        (0, "c1", "c1_000", 1), (1, "c1", "c1_001", 5), (2, "c1", "c1_002", 9)]
    assert [p.name for p in j.media_dir.iterdir()] == ["c1.flac"] and j.has("transcript.json")


def test_chunk_marks_land_in_silence(monkeypatch, tmp_path):
    db = [-80] * 20_000 + [-20] * 180_000
    for a in (61_000, 121_500):
        db[a:a + 100] = [-80] * 100
    monkeypatch.setattr(transcribe.loudness, "measure", lambda p: db)
    marks = [a for a, _ in transcribe._chunks(tmp_path / "x", 2000.0)]
    assert len(marks) == 3 and 610 <= marks[1] <= 611 and 1215 <= marks[2] <= 1216


def test_session_in_the_browser_api(client, media, monkeypatch):  # noqa: F811
    monkeypatch.setattr(sessions, "_ask", lambda job, text: {
        "clips": [clip("First topic", (1, 99))], "others": [clip("Second topic", (1, 2))], "missing": [], "summary": "Found two."})
    files = [("files", ("call.mp4", media["talk1"].read_bytes(), "video/mp4"))]
    words = {"c1": json.loads(FIXTURE.read_text(encoding="utf-8"))["c1"]}
    fx = media["dir"] / "one.json"
    fx.write_text(json.dumps(words), encoding="utf-8")
    meta = {"name": "Discord", "fixture": str(fx), "request": {"count": 1, "seconds": 30, "wants": [{"topic": "first"}], "brief": {"images": "none"}}}
    r = client.post("/api/sessions", files=files, data={"meta": json.dumps(meta)})
    assert r.status_code == 200, r.text
    jid = r.json()["id"]
    s = client.get(f"/api/jobs/{jid}").json()
    assert s["status"]["state"] == "ready", s["status"]
    first, second = s["session"]["topics"]
    assert first["child"]["status"]["state"] == "ready", first["child"]
    assert second["child"] is None and second["times"]
    child = client.get(f"/api/jobs/{first['child']['id']}").json()
    assert child["preview"] and child["brief"]["images"] == "none" and child["status"]["parent"] == jid
    assert "session.js" in client.get(f"/job/{jid}").text and "job.js" in client.get(f"/job/{child['stats']['job'].split(chr(92))[-1]}").text
    assert {j.get("session") for j in client.get("/api/jobs").json()} == {2, None}

    s = client.post(f"/api/sessions/{jid}/make/{second['id']}", json={}).json()
    assert client.get(f"/api/jobs/{jid}").json()["session"]["topics"][1]["child"]["status"]["state"] == "ready"
    assert client.post(f"/api/sessions/{jid}/make/t99", json={}).status_code == 404
    assert client.post(f"/api/sessions/{first['child']['id']}/find", json={}).status_code == 400

    # Deleting the recording keeps the clips and stops further ones.
    client.post(f"/api/jobs/{jid}/cleanup", json={})
    assert not client.get(f"/api/jobs/{jid}").json()["session"]["has_recording"]
    assert client.post(f"/api/sessions/{jid}/find", json={}).status_code == 400
    assert client.get(child["preview"]["url"]).status_code == 200


def test_bad_form_is_refused(client, media):  # noqa: F811
    files = [("files", ("call.mp4", b"x", "video/mp4"))]
    r = client.post("/api/sessions", files=files, data={"meta": json.dumps({"request": {"count": 99}})})
    assert r.status_code == 400
