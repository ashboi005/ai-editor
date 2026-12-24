"""End-to-end API test: real FFmpeg renders on tiny synthetic clips, fixture transcript, no network."""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from editor import llm
from editor.web.app import create_app
from editor.worker import Worker
from tests.conftest import FIXTURE


@pytest.fixture
def clips(media):
    return (media["talk1"], media["talk2"])


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("EDITOR_JOBS_DIR", str(tmp_path / "jobs"))
    monkeypatch.setenv("EDITOR_ALLOW_FIXTURE", "1")
    monkeypatch.setenv("EDITOR_MUSIC_DIR", str(tmp_path / "music"))
    monkeypatch.setattr(llm, "available", lambda: [])
    with TestClient(create_app(Worker(sync=True), purge_enabled=False)) as c:
        yield c


def upload(client, clips):
    files = [("files", (p.name, p.read_bytes(), "video/mp4")) for p in clips]
    meta = {"name": "test short", "use_llm": False, "fixture": str(FIXTURE),
            "items": [{"role": "talk"}, {"role": "talk", "note": "screen part"}]}
    r = client.post("/api/jobs", files=files, data={"meta": json.dumps(meta)})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def test_full_review_flow(client, clips):
    jid = upload(client, clips)
    s = client.get(f"/api/jobs/{jid}").json()
    assert s["status"]["state"] == "ready", s["status"]
    assert [c["frame"] for c in s["clips"]] == ["fill", "fitblur"]
    assert s["clips"][1]["note"] == "screen part"
    v1 = s["plan"]["version"]
    dur1 = s["plan"]["duration"]

    # Preview is served with byte-range support (needed for seeking in the browser).
    r = client.get(s["preview"]["url"], headers={"Range": "bytes=0-99"})
    assert r.status_code == 206 and len(r.content) == 100

    # Uploaded originals are deleted after ingest; proxies remain.
    jobdir = Path(s["stats"]["job"])
    assert not (jobdir / "uploads").exists()
    assert (jobdir / "media" / "c1.mp4").exists()

    # Cut two kept words -> shorter edit, new plan version, but nothing renders until it's asked for.
    kept = [w["id"] for w in s["words"] if not w["cut"]][:2]
    s = client.post(f"/api/jobs/{jid}/words", json={"cut": kept}).json()
    assert s["plan"]["version"] == v1 + 1
    assert s["plan"]["duration"] < dur1
    assert s["preview"]["version"] == v1 and s["preview"]["stale"] is True
    # The page still plays the old preview, so it's told where every word is in that one.
    first = [w for w in s["words"] if not w["cut"]][0]
    assert all(s["words"][i]["pt"] is not None for i in kept) and first["pt"] > first["t"]
    s = client.post(f"/api/jobs/{jid}/words", json={"display": {str(first["id"]): "Fixed"}}).json()
    assert s["preview"]["version"] == v1 and s["preview"]["stale"] is True
    assert "Fixed" in client.get(f"/api/jobs/{jid}/download/srt").text      # the captions file is never old
    for _ in range(2):
        r = client.post(f"/api/jobs/{jid}/undo").json()
    assert r["state"]["plan"]["duration"] == dur1
    assert r["state"]["preview"]["stale"] is False                          # back to what the preview shows

    s = client.post(f"/api/jobs/{jid}/clips/c2", json={"frame": "fill"}).json()
    assert s["clips"][1]["frame"] == "fill"
    assert client.post(f"/api/jobs/{jid}/clips/c2", json={"frame": "nope"}).status_code == 400

    s = client.post(f"/api/jobs/{jid}/hook", json={"text": "RTX 4050 worth it?"}).json()
    assert s["plan"]["hook_text"] == "RTX 4050 worth it?"
    s = client.post(f"/api/jobs/{jid}/render", json={"quality": "preview"}).json()
    assert s["preview"]["version"] == s["plan"]["version"] and "pt" not in s["words"][0]
    assert "Hook," in (jobdir / "captions.ass").read_text(encoding="utf-8")

    # No LLM key -> clear 400, not a crash.
    r = client.post(f"/api/jobs/{jid}/ai", json={"prompt": "remove the price part"})
    assert r.status_code == 400 and "No AI available" in r.json()["detail"]

    s = client.post(f"/api/jobs/{jid}/render", json={"quality": "final"}).json()
    assert "final" in s
    r = client.get(f"/api/jobs/{jid}/download/final")
    assert r.status_code == 200 and r.headers["content-type"] == "video/mp4"
    assert client.get(f"/api/jobs/{jid}/download/srt").status_code == 200

    listing = client.get("/api/jobs").json()
    assert listing[0]["id"] == jid and listing[0]["final"]

    r = client.post(f"/api/jobs/{jid}/cleanup").json()
    assert r["freed_mb"] > 0
    assert not (jobdir / "media").exists()
    assert (jobdir / "words.json").exists()  # history kept
    assert client.get(f"/api/jobs/{jid}").json()["status"]["state"] == "archived"

    assert client.delete(f"/api/jobs/{jid}").status_code == 200
    assert client.get(f"/api/jobs/{jid}").status_code == 404


def test_rejects_bad_job_ids(client):
    assert client.get("/api/jobs/..%2F..%2Fetc").status_code in (400, 404)
    assert client.get("/api/jobs/does-not-exist").status_code == 404


def test_pages_served(client):
    assert client.get("/").status_code == 200
    assert client.get("/api/info").json()["llm"] == []


def test_layouts_images_music_api(client, clips, media, monkeypatch, tmp_path):
    from editor import music as music_mod
    with open(clips[0], "rb") as a, open(clips[1], "rb") as b, open(media["still"], "rb") as c:
        r = client.post("/api/jobs", files=[("files", ("take1.mp4", a, "video/mp4")),
                                            ("files", ("take2.mp4", b, "video/mp4")),
                                            ("files", ("shot.png", c, "image/png"))],
                        data={"meta": json.dumps({"use_llm": False, "fixture": str(FIXTURE)})})
    jid = r.json()["id"]
    base = f"/api/jobs/{jid}"
    s = client.get(base).json()
    # Rules-only plan: the screenshot is shown once as a cutaway.
    assert [x["media"] for x in s["segments"]] == ["c3"]

    s = client.post(f"{base}/segments", json={"from_word": 2, "to_word": 4, "layout": "split", "media": "c3"}).json()
    assert any(x["layout"] == "split" for x in s["segments"])
    assert client.post(f"{base}/segments", json={"from_word": 2, "to_word": 4, "layout": "split",
                                                  "media": "c1"}).status_code == 400  # talk clip
    s = client.post(f"{base}/segments", json={"from_word": 2, "to_word": 4, "layout": "face"}).json()
    assert not any(x["layout"] == "split" for x in s["segments"])

    with open(media["logo"], "rb") as f:
        s = client.post(f"{base}/overlays/upload", data={"at_word": 16, "until_word": 17},
                        files={"file": ("logo.png", f, "image/png")}).json()
    ov = s["overlays"][0]
    assert ov["asset"] and ov["candidates"][0]["url"].startswith(f"/jobs/{jid}/assets/")
    assert client.get(ov["candidates"][0]["url"]).status_code == 200
    s = client.post(f"{base}/overlays/{ov['id']}", json={"position": "center"}).json()
    assert s["overlays"][0]["position"] == "center"
    with open(media["still"], "rb") as f:
        s = client.post(f"{base}/overlays/{ov['id']}/upload", files={"file": ("x.png", f, "image/png")}).json()
    assert len(s["overlays"][0]["candidates"]) == 2
    bad = client.post(f"{base}/overlays/upload", data={"at_word": 16, "until_word": 17},
                      files={"file": ("x.png", b"not an image", "image/png")})
    assert bad.status_code == 400

    assert client.post(f"{base}/music", json={"enabled": True}).status_code == 400  # empty library
    import shutil
    shutil.copy(media["song"], music_mod.music_dir() / "song.mp3")
    music_mod.save_manifest([music_mod.Track(file="song.mp3", mood="chill", duration=30, lufs=-20)])
    s = client.post(f"{base}/music", json={"enabled": True}).json()
    assert s["music"]["track"] == "song.mp3" and s["library"][0]["mood"] == "chill"
    s = client.post(f"{base}/music", json={"volume_db": -26}).json()
    assert s["music"]["volume_db"] == -26
    s = client.post(f"{base}/render", json={"quality": "preview"}).json()
    assert s["preview"]["version"] == s["plan"]["version"]
    graph = (Path(s["stats"]["job"]) / "graph_preview.txt").read_text()
    assert "sidechaincompress" in graph and "enable='between" in graph

    s = client.delete(f"{base}/overlays/{ov['id']}").json()
    assert s["overlays"] == []
    s = client.post(f"{base}/undo", json={}).json()["state"]
    assert len(s["overlays"]) == 1


def test_music_library_api(client, media):
    with open(media["song"], "rb") as f:
        r = client.post("/api/music/upload", files=[("files", ("My Song.mp3", f, "audio/mpeg"))])
    assert r.status_code == 200 and r.json()["tracks"] == 1
    lib = client.get("/api/music").json()
    t = lib["tracks"][0]
    assert t["file"] == "My_Song.mp3" and t["duration"] > 29 and "hype" in lib["moods"]
    r = client.post("/api/music/track", params={"file": t["file"]}, json={"mood": "Chill", "energy": "low"})
    assert r.json()["mood"] == "chill"
    assert client.post("/api/music/track", params={"file": "x.mp3"}, json={"mood": "a"}).status_code == 404
    bad = client.post("/api/music/upload", files=[("files", ("x.exe", b"MZ", "application/octet-stream"))])
    assert bad.status_code == 400
    assert client.get("/music/My_Song.mp3").status_code == 200


def test_without_tailscale_the_editor_starts_at_once_on_this_pc(monkeypatch):
    from editor.web import app
    monkeypatch.setattr(app.shutil, "which", lambda name: None)
    monkeypatch.setattr(app.time, "sleep", lambda s: pytest.fail("waited for a Tailscale that isn't installed"))
    assert app.resolve_host("auto") == "127.0.0.1"
    assert app.resolve_host("0.0.0.0") == "0.0.0.0"
