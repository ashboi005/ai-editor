"""Several videos at once, every named topic gets made, and nothing is lost by a restart."""

import json
import threading
import time

import pytest
from fastapi.testclient import TestClient

from editor import ff, llm, pipeline, sessions
from editor.job import Job
from editor.models import Transcript
from editor.sessions import Request, Want
from editor.web import app as web
from editor.worker import Worker
from tests.test_sessions import clip, session  # noqa: F401
from tests.test_web import client  # noqa: F401


@pytest.fixture
def jobs(tmp_path, monkeypatch):
    monkeypatch.setenv("EDITOR_JOBS_DIR", str(tmp_path / "jobs"))
    return [Job.create(n) for n in "abcde"]


def wait_for(check, s=10):
    end = time.monotonic() + s
    while not check():
        assert time.monotonic() < end, "timed out"
        time.sleep(.01)


# ---- the queue ------------------------------------------------------------------------------
def test_videos_overlap_but_one_videos_tasks_do_not(jobs):
    w, a, log, go = Worker(parallel=3), jobs[0], [], threading.Event()
    for j in jobs:
        w.submit(j, "edit", lambda j=j: (log.append(j.id), go.wait(10)))
    w.submit(a, "again", lambda: log.append("a again"))
    w.start()
    wait_for(lambda: len(log) == 3)
    time.sleep(.1)
    assert sorted(log) == [j.id for j in jobs[:3]]          # three at once, and not a's second task
    go.set()
    wait_for(lambda: len(log) == 6)


def test_a_render_you_ask_for_does_not_wait_behind_edits(jobs):
    w, hold, done = Worker(parallel=1), threading.Event(), threading.Event()
    w.submit(jobs[0], "edit", lambda: hold.wait(10))
    w.submit(jobs[1], "edit", lambda: hold.wait(10))
    w.submit(jobs[2], "render", done.set, quick=True)
    w.start()
    assert done.wait(5) and not hold.is_set()
    hold.set()


def test_a_failing_video_does_not_stop_the_others(jobs):
    w, done = Worker(parallel=1), threading.Event()
    w.submit(jobs[0], "edit", lambda: 1 / 0)
    w.submit(jobs[1], "edit", done.set)
    w.start()
    assert done.wait(5) and jobs[0].status()["state"] == "error"


def together(monkeypatch, free_mb, settle=0.0, n=4, **kw):
    """How many of n renders ran at the same moment, and what the waiting ones said."""
    monkeypatch.setattr(ff, "SETTLE_S", settle)
    monkeypatch.setattr(ff, "free_memory_mb", lambda: free_mb)
    inside, most, said = [], [], []

    def heavy(i):
        with ff.heavy(lambda: said.append("wait"), lambda: said.append("go"), **kw):
            inside.append(i)
            most.append(len(inside))
            time.sleep(.1)
            inside.remove(i)
    ts = [threading.Thread(target=heavy, args=(i,)) for i in range(n)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert said.count("wait") == said.count("go") and not ff._running
    return max(most), said.count("wait")


def test_two_renders_at_once_and_the_others_say_they_wait(monkeypatch):
    assert together(monkeypatch, 8000) == (2, 2)


def test_one_render_at_a_time_when_memory_is_short(monkeypatch):
    assert together(monkeypatch, 2000) == (1, 3)
    assert together(monkeypatch, 2000, light=True)[0] == 2      # a conversion needs less
    assert together(monkeypatch, 8000, settle=5)[0] == 1        # the first is still taking its memory
    assert together(monkeypatch, 8000, settle=5, light=True)[0] == 2


def test_free_memory_is_measured():
    assert ff.free_memory_mb() > 50


def test_same_name_at_the_same_moment(tmp_path, monkeypatch):
    monkeypatch.setenv("EDITOR_JOBS_DIR", str(tmp_path / "jobs"))
    out = []
    ts = [threading.Thread(target=lambda: out.append(Job.create("x").id)) for _ in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert len(set(out)) == 8


# ---- topics ---------------------------------------------------------------------------------
def names(ts):
    return [t.title for t in ts]


def test_every_named_topic_is_made_at_its_length(session, monkeypatch):  # noqa: F811
    seen = []
    # The AI is lazy: five clips, and the other named ones among "others", with one of its own.
    reply = {"clips": [clip(f"C{i}", (i, i), wanted=i) for i in range(1, 6)],
             "others": [clip("Own idea", (1, 2)), *[clip(f"C{i}", (i, i), wanted=i) for i in range(6, 11)]],
             "missing": [], "summary": ""}
    monkeypatch.setattr(sessions, "_ask", lambda job, text: (seen.append(text), reply)[1])
    r = Request(count=0, wants=[Want(topic=f"topic {i}", seconds=20 + i) for i in range(1, 11)])
    now, later = sessions.find_topics(session, r)
    assert "exactly 10" in seen[0]
    assert names(now) == [f"C{i}" for i in range(1, 11)] and [t.target for t in now] == list(range(21, 31))
    assert names(later) == ["Own idea"]
    assert sessions.waiting(session) == [t.id for t in now]


def test_ai_fills_up_only_what_is_left(session, monkeypatch):  # noqa: F811
    reply = {"clips": [*[clip(f"Own{i}", (i, i)) for i in range(1, 7)], clip("Named", (8, 8), wanted=1)],
             "others": [], "missing": [], "summary": ""}
    monkeypatch.setattr(sessions, "_ask", lambda job, text: reply)
    now, later = sessions.find_topics(session, Request(wants=[Want(topic="named")]))
    assert names(now) == ["Own1", "Own2", "Own3", "Own4", "Named"] and names(later) == ["Own5", "Own6"]


def test_a_named_topic_that_never_came_back_is_mentioned(session, monkeypatch):  # noqa: F811
    monkeypatch.setattr(sessions, "_ask", lambda job, text: {"clips": [clip("A", (1, 1), wanted=1)], "others": [], "missing": [], "summary": ""})
    sessions.find_topics(session, Request(wants=[Want(topic="a"), Want(topic="godot")]))
    assert "godot" in sessions.load(session).notes[0]


# ---- through the app --------------------------------------------------------------------------
def with_topics(session, monkeypatch, n=4):  # noqa: F811
    monkeypatch.setattr(llm, "available", lambda: [])
    monkeypatch.setattr(sessions, "_ask", lambda job, text: {
        "clips": [clip(f"T{i}", (i, i)) for i in range(1, n + 1)], "others": [], "missing": [], "summary": ""})
    sessions.find_topics(session, Request(count=n))
    s = sessions.load(session)
    for t in s.topics:
        t.asked = False
    session.save("session.json", s)
    session.set_status("ready")
    return [t.id for t in s.topics]


def fake_cut(monkeypatch, hold=None):
    def cut(s, tid):
        if hold:
            hold.wait(10)
        child = Job.create(tid)
        child.save("clips.json", [])
        child.save("transcript.json", Transcript(provider="t", words=[]))
        child.set_status("new", parent=s.id)
        with s.lock:
            x = sessions.load(s)
            t = next(t for t in x.topics if t.id == tid)
            t.job, t.asked = child.id, False
            s.save("session.json", x)
        return child
    monkeypatch.setattr(sessions, "make_clip", cut)


def test_several_clips_can_wait_in_line(session, monkeypatch):  # noqa: F811
    ids, hold, edited = with_topics(session, monkeypatch), threading.Event(), []
    fake_cut(monkeypatch, hold)
    monkeypatch.setattr(web, "process_ready", lambda j: (edited.append(j.id), j.set_status("ready", preview_file="x")))
    with TestClient(web.create_app(Worker(parallel=2), purge_enabled=False)) as c:
        for tid in [*ids[:3], ids[0]]:                       # pressing one twice makes one clip
            r = c.post(f"/api/sessions/{session.id}/make/{tid}", json={})
            assert r.status_code == 200, r.text
        t = r.json()["session"]["topics"]
        assert [x["waiting"] for x in t] == [True, True, True, False]
        assert c.post(f"/api/sessions/{session.id}/find", json={}).status_code == 409
        hold.set()
        wait_for(lambda: len(edited) == 3 and session.status()["state"] == "ready")
        assert not sessions.waiting(session)


def test_a_restart_continues_waiting_clips(session, monkeypatch):  # noqa: F811
    ids, edited = with_topics(session, monkeypatch), []
    fake_cut(monkeypatch)
    monkeypatch.setattr(web, "process_ready", lambda j: (edited.append(j.id), j.set_status("ready", preview_file="x")))
    session.set_status("queued", "make-t2")
    sessions.ask(session, ids[1])                            # was waiting to be cut out

    def child(name, state, files=True, **extra):
        j = Job.create(name)
        if files:
            j.save("clips.json", [])
            j.save("transcript.json", Transcript(provider="t", words=[]))
        j.set_status(state, parent=session.id, **extra)
        return j
    waiting, editing = child("waiting", "queued"), child("editing", "processing")
    done = child("reviewed", "processing", preview_file="p.mp4")
    half = child("half", "processing", files=False)
    single = Job.create("single")
    single.set_status("processing")
    with TestClient(web.create_app(Worker(sync=True), purge_enabled=False)) as c:
        cut = sessions.load(session).topics[1].job
        assert sorted(edited) == sorted([waiting.id, editing.id, cut]) and session.status()["state"] == "ready"
        assert not half.dir.exists() and done.id not in edited
        assert single.status()["state"] == "error"
        assert c.get("/api/jobs").status_code == 200


def test_waiting_render_shows_why(client, monkeypatch):  # noqa: F811
    job, said = Job.create("x"), []
    job.set_status("processing", "render", "Rendering preview")
    real = job.set_status
    monkeypatch.setattr(job, "set_status", lambda *a, **k: (said.append(a[2] if len(a) > 2 else k.get("message")), real(*a, **k)))
    monkeypatch.setattr(pipeline, "total", lambda r: 1.0)
    monkeypatch.setattr(pipeline, "place_words", lambda *a: [])
    monkeypatch.setattr(pipeline, "burn", lambda *a: None)
    monkeypatch.setattr(pipeline, "render", lambda *a, **k: job.dir / "x.mp4")
    for f in ("canvas", "write_ass", "write_srt"):
        monkeypatch.setattr(pipeline.cap, f, lambda *a, **k: None)
    job.save("clips.json", [])
    job.save("words.json", [])
    (job.dir / "plan.json").write_text(json.dumps({"ranges": [{"clip": "c1", "start": 0, "end": 1}]}))
    t = threading.Thread(target=pipeline.render_job, args=(job,))
    monkeypatch.setattr(ff, "free_memory_mb", lambda: 0)
    with ff.heavy():
        t.start()
        wait_for(lambda: said)
    t.join(10)
    assert said == ["Waiting for another video to finish rendering", "Rendering preview", "preview rendered"]


def test_status_written_and_read_from_many_threads(jobs):
    job, errors = jobs[0], []
    job.set_status("ready", keep="me")

    def hammer(i):
        try:
            for n in range(60):
                job.set_status("processing", f"s{i}", str(n), **{f"k{i}": n})
                assert job.status().get("keep") == "me"
        except Exception as e:  # noqa: BLE001
            errors.append(repr(e))
    ts = [threading.Thread(target=hammer, args=(i,)) for i in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert not errors, errors[:3]
    assert all(job.status()[f"k{i}"] == 59 for i in range(6))       # nobody's fields got lost


def test_restart_with_the_real_worker(session, monkeypatch):  # noqa: F811
    ids, edited = with_topics(session, monkeypatch), []
    fake_cut(monkeypatch)
    monkeypatch.setattr(web, "process_ready", lambda j: (edited.append(j.id), j.set_status("ready", preview_file="x")))
    for tid in ids:
        sessions.ask(session, tid)
    session.set_status("queued", "make-t1")
    for n in range(4):
        j = Job.create(f"c{n}")
        j.save("clips.json", [])
        j.save("transcript.json", Transcript(provider="t", words=[]))
        j.set_status("queued", parent=session.id)
    broken = Job.create("broken")
    broken.set_status("queued")
    (broken.dir / "session.json").write_text("{")                  # one bad folder must not stop the app
    with TestClient(web.create_app(Worker(parallel=3), purge_enabled=False)):
        wait_for(lambda: len(edited) == 8 and session.status()["state"] == "ready")


def test_ai_sessions_are_limited_and_a_person_goes_first(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from editor import agy
    running, most, hold = [], [], threading.Semaphore(0)
    order = []

    def run(args, cwd, **k):
        running.append(cwd)
        order.append(cwd.name)
        most.append(len(running))
        hold.acquire(timeout=10)
        running.remove(cwd)
        return SimpleNamespace(returncode=0, stdout='{"a": 1}', stderr="")
    monkeypatch.setattr(agy, "exe", lambda: "agy")
    monkeypatch.setattr(agy, "subprocess", SimpleNamespace(run=run, DEVNULL=None, TimeoutExpired=TimeoutError))
    agy._slots.cache_clear()

    def ask(name, **k):
        return agy.ask("p", "i", "c", {"required": ["a"]}, tmp_path / name, model="", timeout=5, **k)
    ts = [threading.Thread(target=ask, args=(f"v{i}",)) for i in range(8)]
    [t.start() for t in ts]
    wait_for(lambda: len(running) == 5)
    ts.append(threading.Thread(target=ask, args=("me",), kwargs={"urgent": True}))      # the AI box, all taken
    ts[-1].start()
    wait_for(lambda: agy._slots().urgent)
    hold.release()
    wait_for(lambda: len(order) == 6)
    assert order[5] == "me"
    hold.release(20)
    [t.join(10) for t in ts]
    assert max(most) == 5 and len(order) == 9 and not running
