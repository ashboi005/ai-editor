"""The videos page: names, filters, search, one page at a time, pictures, and the page addresses."""

import json
import os
import re
import time
from pathlib import Path

import pytest

from editor import ff, library
from editor.job import Job, jobs_root
from tests.test_web import client, clips, upload  # noqa: F401 - fixtures


@pytest.fixture
def jobs(tmp_path, monkeypatch):
    monkeypatch.setenv("EDITOR_JOBS_DIR", str(tmp_path / "jobs"))

    def make(folder, **status):
        d = jobs_root() / folder
        d.mkdir(parents=True)
        (d / "status.json").write_text(json.dumps({"state": "ready", "stage": "", "message": "", **status}), encoding="utf-8")
        return d
    return make


@pytest.mark.parametrize("folder,name", [
    ("20261230-015849-Riya-plays-chess", "Riya plays chess"),
    ("20261230-015849-Kabir-s-old-channel", "Kabir's old channel"),
    ("20261229-001000-2026-12-29-00-01-49", "Recording from 29 December"),
    ("20261231-021323-1000378071", "Video from 31 December"),
    ("20261231-021323", "Video from 31 December"),
    ("my-folder", "my folder"),
])
def test_names_are_readable(jobs, folder, name):
    jobs(folder)
    assert library.title(folder, {}) == name


def test_a_phone_file_number_is_replaced_by_the_hook(jobs):
    d = jobs("20261231-021323-1000378071")
    (d / "plan.json").write_text(json.dumps({"hook_text": "Yeh phone sasta hai"}), encoding="utf-8")
    assert library.title(d.name, {}) == "Yeh phone sasta hai"


def test_renaming_and_going_back_to_the_first_name(jobs):
    jobs("20261230-010101-first-name")
    job = Job.open("20261230-010101-first-name")
    library.rename(job, "  Mera naya naam " + "x" * 200)
    assert job.status()["title"].startswith("Mera naya naam") and len(job.status()["title"]) == 80
    job.set_status("processing", "render", "Rendering")         # a status change keeps the name
    assert job.status()["title"].startswith("Mera naya naam")
    library.rename(job, "  ")
    assert library.title(job.id, job.status()) == "first name"


def test_pages_hold_every_video_once_and_newest_first(jobs):
    for i in range(1, 30):
        jobs(f"202612{i:02d}-120000-video-{i}")
    pages = [library.page(n, 12) for n in (1, 2, 3)]
    ids = [it["id"] for p in pages for it in p["items"]]
    assert [len(p["items"]) for p in pages] == [12, 12, 5]
    assert len(set(ids)) == 29 and ids == sorted(ids, reverse=True)
    assert pages[0]["pages"] == 3 and pages[0]["total"] == 29
    assert library.page(99, 12)["page"] == 3 and library.page(0, 12)["page"] == 1        # past the end: the last page
    empty = library.page(1, 12, q="nothing like this")
    assert empty["items"] == [] and empty["pages"] == 1


def test_filters_search_and_counts(jobs):
    rec = jobs("20261201-120000-long-call")
    (rec / "session.json").write_text(json.dumps({"topics": [{}, {}]}), encoding="utf-8")
    jobs("20261202-120000-chess", parent=rec.name, state="rendering")
    done = jobs("20261203-120000-phone-review", final_file="final.mp4")
    (done / "out").mkdir()
    (done / "out" / "final.mp4").write_bytes(b"x" * 2_000_000)
    jobs("20261204-120000-lost-final", final_file="gone.mp4")
    cap = jobs("20261205-120000-captions", state="archived")
    (cap / "captions_only.json").write_text("{}", encoding="utf-8")

    def names(**k):
        return [it["title"] for it in library.page(**k)["items"]]
    p = library.page()
    assert p["counts"] == {"all": 5, "working": 1, "unfinished": 2, "final": 1, "recordings": 1}
    assert names(show="final") == ["phone review"] and names(show="recordings") == ["long call"]
    assert names(show="working") == ["chess"] and names(show="unfinished") == ["lost final", "chess"]
    assert names(q="PHONE") == ["phone review"]
    assert names(q="long call") == ["chess", "long call"]               # its clips are found with it
    by = {it["title"]: it for it in p["items"]}
    assert by["chess"]["parent"] == "long call" and by["chess"]["kind"] == "clip"
    assert by["long call"]["topics"] == 2 and by["captions"]["kind"] == "captions"
    assert by["phone review"]["mb"] == 2.0


def test_last_touched_comes_first_on_the_home_page(jobs):
    jobs("20261201-120000-old", updated="2026-12-31T10:00:00")
    jobs("20261205-120000-new", updated="2026-12-05T10:00:00")
    assert [it["title"] for it in library.page(sort="touched")["items"]] == ["old", "new"]


def test_a_broken_status_file_does_not_hide_the_list(jobs):
    jobs("20261201-120000-fine")
    d = jobs("20261202-120000-half-written")
    (d / "status.json").write_text('{"state": "rea', encoding="utf-8")
    assert library.page()["total"] == 2


def test_every_page_has_its_own_address(client):
    home = client.get("/").text
    for path in ("/new", "/videos", "/music"):
        r = client.get(path)
        assert r.status_code == 200 and r.text == home, path
    for name in ("app.css", "common.js", "app.js", "new.js", "job.js", "session.js", "timeline.js", "icons.svg"):
        r = client.get(f"/static/{name}")
        assert r.status_code == 200 and r.headers["cache-control"] == "no-cache", name     # no old script with a new page
    assert "?v=" in home


def test_every_icon_used_exists():
    static = Path(library.__file__).parent / "web" / "static"
    have = set(re.findall(r'<symbol id="([\w-]+)"', (static / "icons.svg").read_text(encoding="utf-8")))
    used = set()
    for f in [*static.glob("*.html"), *static.glob("*.js")]:
        text = f.read_text(encoding="utf-8")
        used |= set(re.findall(r"icons\.svg#([\w-]+)", text)) | set(re.findall(r'\bicon\("([\w-]+)"', text))
    assert used and used <= have, used - have


def test_name_picture_and_paging_of_a_real_video(client, clips):
    jid = upload(client, clips)
    it = client.get("/api/videos").json()["items"][0]
    assert it["id"] == jid and it["title"] == "test short" and it["duration"] > 0 and it["thumb"]
    pic = client.get(it["thumb"])
    assert pic.status_code == 200 and pic.headers["content-type"] == "image/jpeg" and pic.content[:2] == b"\xff\xd8"

    assert client.post(f"/api/jobs/{jid}/title", json={"title": "Riya ka phone"}).json() == {"title": "Riya ka phone"}
    assert client.get(f"/api/jobs/{jid}").json()["title"] == "Riya ka phone"
    assert client.get("/api/videos", params={"q": "riya"}).json()["total"] == 1

    # The picture stays when the big files are gone.
    job = Job.open(jid)
    for f in [*(job.dir / "out").glob("*"), *(job.dir / "media").glob("*")]:
        if f.is_file():
            f.unlink()
    assert client.get(f"/api/jobs/{jid}/thumb").content == pic.content
    os.remove(job.dir / "thumb.jpg")
    assert client.get(f"/api/jobs/{jid}/thumb").status_code == 404
    assert client.get("/api/videos").json()["items"][0]["thumb"] is None


def test_a_song_can_be_deleted(client, tmp_path):
    song = tmp_path / "music" / "song.mp3"
    song.parent.mkdir(exist_ok=True)
    ff.run(["-f", "lavfi", "-i", "sine=frequency=220:duration=3", str(song)])
    os.utime(song, (time.time() - 60,) * 2)         # a file that was just written may still be copying
    assert [t["file"] for t in client.get("/api/music").json()["tracks"]] == ["song.mp3"]
    assert client.delete("/api/music/track", params={"file": "../secret.txt"}).status_code == 404
    assert song.exists()
    assert client.delete("/api/music/track", params={"file": "song.mp3"}).json()["tracks"] == []
    assert not song.exists()
