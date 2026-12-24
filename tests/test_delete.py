"""Deleting a video: everything goes, nothing else does, and it never claims more than it did."""

import sys
import threading

import pytest
from fastapi.testclient import TestClient

from editor import purge
from editor.job import Job
from editor.web.app import create_app
from editor.worker import Worker


@pytest.fixture
def worker():
    return Worker(sync=True)


@pytest.fixture
def client(tmp_path, monkeypatch, worker):
    monkeypatch.setenv("EDITOR_JOBS_DIR", str(tmp_path / "jobs"))
    monkeypatch.setenv("EDITOR_MUSIC_DIR", str(tmp_path / "music"))
    with TestClient(create_app(worker, purge_enabled=False)) as c:
        yield c


def video(name):
    job = Job.create(name)
    for d in ("out", "live", "uploads", "history"):
        (job.dir / d).mkdir()
        (job.dir / d / "x.bin").write_bytes(b"0" * 250_000)
    job.set_status("ready")
    return job


def test_deletes_everything_of_that_video_only(client):
    a, b = video("a"), video("b")
    r = client.delete(f"/api/jobs/{a.id}")
    assert r.status_code == 200 and r.json()["freed_mb"] == 1.0
    assert not a.dir.exists()
    assert len(list(b.dir.rglob("x.bin"))) == 4
    assert [j["id"] for j in client.get("/api/jobs").json()] == [b.id]
    assert client.delete(f"/api/jobs/{a.id}").status_code == 404
    Job(a.dir)                                      # an old reference must not bring the folder back
    assert not a.dir.exists()


def test_not_while_it_is_being_worked_on(client, worker):
    job = video("busy")
    job.set_status("rendering")
    assert client.delete(f"/api/jobs/{job.id}").status_code == 409
    job.set_status("ready")
    codes = []
    worker.submit(job, "x", lambda: codes.append(client.delete(f"/api/jobs/{job.id}").status_code))
    assert codes == [409] and job.dir.exists()
    assert client.delete(f"/api/jobs/{job.id}").status_code == 200


def test_deleting_a_waiting_video_does_not_stop_the_queue(tmp_path, monkeypatch):
    monkeypatch.setenv("EDITOR_JOBS_DIR", str(tmp_path / "jobs"))
    w, hold, ran, done = Worker(), threading.Event(), [], threading.Event()
    first, waiting, last = video("first"), video("waiting"), video("last")
    w.submit(first, "x", lambda: hold.wait(10))
    w.submit(waiting, "x", lambda: ran.append("deleted one"))
    w.submit(last, "x", done.set)
    w.start()
    purge.delete(waiting, w)
    hold.set()
    assert done.wait(10) and not ran and not waiting.dir.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows locks open files")
def test_open_file_is_reported_and_it_can_be_deleted_again(client, monkeypatch):
    monkeypatch.setattr(purge.remove, "__defaults__", (0.3,))
    job = video("playing")
    with open(job.dir / "out" / "x.bin", "rb"):
        r = client.delete(f"/api/jobs/{job.id}")
        assert r.status_code == 409 and "still open" in r.json()["detail"]
        assert client.get("/api/jobs").json()[0]["status"]["state"] == "archived"
        assert client.post(f"/api/jobs/{job.id}/cleanup").status_code == 409
    assert client.delete(f"/api/jobs/{job.id}").status_code == 200 and not job.dir.exists()
