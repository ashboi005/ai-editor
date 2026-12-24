import json
import shutil
import subprocess

import pytest

from editor import music as music_mod
from editor.job import Job
from editor.models import Asset, EditPlan, Music, Overlay, Range, Role, Segment, Word
from editor.pipeline import process, render_job
from editor.timeline import pieces, place_words
from tests.conftest import FIXTURE


def mk_words(n, clip="c1", step=0.5):
    return [Word(id=i, clip=clip, text=f"w{i}", start=i * step + 0.05, end=i * step + 0.4) for i in range(n)]


def test_pieces_split_at_ranges_and_segments():
    words = mk_words(10)
    ranges = [Range(clip="c1", start=0.0, end=2.5), Range(clip="c1", start=3.0, end=5.0)]
    placed = place_words(words, ranges)
    segs = [Segment(id="s1", from_word=2, to_word=3, layout="cutaway", media="c9")]
    ps = pieces(ranges, segs, placed, 30)
    # Contiguous, frame-aligned, covering the whole timeline.
    assert ps[0].out_start == 0
    for a, b in zip(ps, ps[1:]):
        assert abs(a.out_end - b.out_start) < 1e-9
    assert abs(ps[-1].out_end - 4.5) < 1e-9
    assert [p.seg.id if p.seg else None for p in ps] == [None, "s1", None, None]
    # Second range starts a new piece at output 2.5 with source 3.0.
    p = next(p for p in ps if abs(p.out_start - 2.5) < 1e-9)
    assert abs(p.src_start - 3.0) < 1e-9


def test_overlapping_segments_are_trimmed():
    words = mk_words(10)
    ranges = [Range(clip="c1", start=0.0, end=5.0)]
    placed = place_words(words, ranges)
    segs = [Segment(id="a", from_word=1, to_word=5, layout="cutaway", media="x"),
            Segment(id="b", from_word=4, to_word=7, layout="split", media="x")]
    ps = pieces(ranges, segs, placed, 30)
    ids = [p.seg.id if p.seg else None for p in ps]
    assert ids == [None, "a", "b", None]


def test_cut_segment_words_are_ignored():
    words = mk_words(6)
    for w in words[2:4]:
        w.cut = True
    ranges = [Range(clip="c1", start=0.0, end=0.9), Range(clip="c1", start=2.0, end=3.0)]
    placed = place_words(words, ranges)
    ps = pieces(ranges, [Segment(id="s", from_word=2, to_word=3, layout="cutaway", media="x")], placed, 30)
    assert all(p.seg is None for p in ps)


def probe(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,duration,width,height",
                          "-of", "json", str(path)], capture_output=True, text=True, check=True)
    return {s["codec_type"]: s for s in json.loads(out.stdout)["streams"]}


@pytest.fixture
def job_with_media(tmp_path, monkeypatch, media):
    monkeypatch.setenv("EDITOR_JOBS_DIR", str(tmp_path / "jobs"))
    monkeypatch.setenv("EDITOR_MUSIC_DIR", str(tmp_path / "music"))
    job = Job.create("layouts")
    process(job, [media["talk1"], media["talk2"], media["broll"], media["still"]],
            fixture=FIXTURE, use_llm=False, roles={media["broll"].name: Role.broll})
    return job


def test_render_every_layout_with_card_and_music(job_with_media, media, tmp_path):
    job = job_with_media
    clips = {c["id"]: c for c in json.loads(job.file("clips.json").read_text())}
    assert clips["c3"]["role"] == "broll" and clips["c4"]["role"] == "still"

    # Asset + music library
    (job.dir / "assets").mkdir()
    shutil.copy(media["logo"], job.dir / "assets" / "a1.png")
    job.save("assets.json", [Asset(id="a1", overlay="o1", source="upload", path="assets/a1.png",
                                   width=400, height=400, kind="logo")])
    shutil.copy(media["song"], music_mod.music_dir() / "song.mp3")
    music_mod.save_manifest([music_mod.Track(file="song.mp3", mood="chill", lufs=-20.0, duration=30)])

    plan = job.load("plan.json", EditPlan)
    plan.segments = [
        Segment(id="s1", from_word=3, to_word=5, layout="cutaway", media="c4"),
        Segment(id="s2", from_word=10, to_word=13, layout="split", media="c3", media_start=1.0),
        Segment(id="s3", from_word=16, to_word=17, layout="face", zoom=1.15),
        Segment(id="s4", from_word=23, to_word=26, layout="bubble", media="c3"),
    ]
    plan.overlays = [Overlay(id="o1", at_word=18, until_word=19, kind="logo", asset="a1",
                             candidates=["a1"], position="center")]
    plan.music = Music(track="song.mp3", mood="chill")
    plan.hook_text = "Layouts test"
    job.save("plan.json", plan)

    out = render_job(job, "preview")
    info = probe(out)
    total = sum(r.duration for r in plan.ranges)
    assert abs(float(info["video"]["duration"]) - total) < 0.05
    assert abs(float(info["audio"]["duration"]) - total) < 0.08
    assert (info["video"]["width"], info["video"]["height"]) == (540, 960)
    graph = (job.dir / "graph_preview.txt").read_text()
    for needle in ("vstack", "alphamerge", "sidechaincompress", "enable='between", "ass=captions.ass"):
        assert needle in graph
    assert any((job.dir / "cards").glob("card_o1_a1.png"))


def test_card_is_there_exactly_while_it_should_be(job_with_media, monkeypatch):
    """Only its fading frames are sent to FFmpeg, so check the frames around and between the fades."""
    import numpy as np
    from PIL import Image

    from editor import render as r
    job = job_with_media
    Image.new("RGB", (900, 900), "red").save(job.dir / "red.png")
    clips = job.load("clips.json", list[r.Clip])
    words, plan = job.load("words.json", list[Word]), job.load("plan.json", EditPlan)
    plan.overlays = [Overlay(id="o1", at_word=0, until_word=1, asset="a1", query="x")]
    a = {"a1": Asset(id="a1", overlay="o1", source="user", path="red.png")}
    for start, end in ((0.5, 2.5), (1.0, 1.3)):         # a normal one, and one shorter than its fades
        monkeypatch.setattr(r, "shown_cards", lambda *_: [r.Shown(plan.overlays[0], job.dir / "red.png", start, end, 200, 0.3)])
        out = r.render(job, clips, plan, words, captions_file=None, out_name="card.mp4", assets=a)
        raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(out), "-t", "3.5", "-vf", "crop=60:60:240:300,scale=1:1",
                              "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True, check=True).stdout
        px = np.frombuffer(raw, np.uint8).reshape(-1, 3).astype(int)
        red = (px[:, 0] - px[:, 1:].max(axis=1)) > 200
        shown = [i / 30 for i in np.flatnonzero(red)]
        assert not [t for t in shown if not start < t < end]
        assert red[round((start + r.FADE_IN) * 30) + 1:round((end - r.FADE_IN) * 30) - 1].all()
        assert shown


def test_missing_media_falls_back_to_face(job_with_media):
    job = job_with_media
    plan = job.load("plan.json", EditPlan)
    plan.segments = [Segment(id="s1", from_word=3, to_word=5, layout="cutaway", media="c99")]
    job.save("plan.json", plan)
    out = render_job(job, "preview")
    assert out.exists()


def test_review_auto_applies_safe_fixes_and_suggests_the_rest(job_with_media, monkeypatch):
    from editor import review
    job = job_with_media
    render_job(job, "preview")
    seen = {}

    def fake_gemini(context, frames):
        seen["frames"] = len(frames)
        seen["context"] = context
        return {"summary": "ok", "score": 6, "issues": [
            {"severity": "medium", "t": 1.0, "problem": "misheard", "ops": [
                {"operation": "caption", "word_ids": [3], "value": "AAJ"}]},       # aliases
            {"severity": "high", "t": 4.0, "problem": "retake left", "ops": [
                {"op": "cut", "ids": [10, 11], "text": "", "target": ""}]},          # not auto
            {"severity": "low", "t": 2.0, "problem": "bad id", "ops": [
                {"op": "caption", "ids": [9999], "text": "x", "target": ""}]},
        ]}, "gemini:test"
    monkeypatch.setattr(review, "available", lambda: ["gemini"])
    monkeypatch.setattr(review, "run_gemini", fake_gemini)
    rv = review.review(job)
    assert seen["frames"] >= 3 and "Transcript (id" in seen["context"]
    assert [i["applied"] for i in rv["issues"]] == [True, False, False]
    words = {w.id: w for w in job.load("words.json", list[Word])}
    assert words[3].display == "AAJ" and not words[10].cut
    assert rv["issues"][2]["ops"] == [] and rv["issues"][2]["notes"]

    review.apply_one(job, 1)
    words = {w.id: w for w in job.load("words.json", list[Word])}
    assert words[10].cut and words[11].cut
    assert job.load("review.json", dict)["issues"][1]["applied"]


def test_review_extracts_json_from_cli_wrappers():
    from editor.review import _extract_json
    inner = '{"summary": "s", "score": 7, "issues": []}'
    assert _extract_json(json.dumps({"response": "Here you go:\n```json\n" + inner + "\n```"}))["score"] == 7
    assert _extract_json("noise " + inner + " trailing")["summary"] == "s"


def test_export_bundle_for_davinci(job_with_media, media):
    import xml.etree.ElementTree as ET
    import zipfile
    from editor.export import export_bundle
    job = job_with_media
    (job.dir / "assets").mkdir(exist_ok=True)
    shutil.copy(media["logo"], job.dir / "assets" / "a1.png")
    job.save("assets.json", [Asset(id="a1", overlay="o1", source="upload", path="assets/a1.png",
                                   width=400, height=400, kind="logo")])
    plan = job.load("plan.json", EditPlan)
    plan.overlays = [Overlay(id="o1", at_word=18, until_word=19, kind="logo", asset="a1", candidates=["a1"])]
    job.save("plan.json", plan)
    render_job(job, "preview")
    z = export_bundle(job)
    names = zipfile.ZipFile(z).namelist()
    assert {"timeline.xml", "captions.srt", "README.txt", "reference.mp4", "media/card_o1.png"} <= set(names)
    assert any(n.startswith("media/c1") for n in names)
    root = ET.fromstring(zipfile.ZipFile(z).read("timeline.xml"))
    tracks = root.findall("./sequence/media/video/track")
    assert len(tracks) == 3                       # talk, b-roll, cards
    v1 = tracks[0].findall("clipitem")
    assert len(v1) >= len(plan.ranges)
    frames = int(root.find("./sequence/duration").text)
    assert int(v1[-1].find("end").text) == frames
    assert not (job.dir / "out" / "export").exists()   # staging cleaned up


def test_purge_old_jobs(job_with_media, monkeypatch):
    import os
    import time
    from editor import purge
    job = job_with_media
    assert purge.purge_old(days=7) == []
    old = time.time() - 8 * 86400
    for f in job.dir.glob("*.json"):
        os.utime(f, (old, old))
    freed = purge.purge_old(days=7)
    assert freed and freed[0][0] == job.id and freed[0][1] > 0
    assert job.status()["state"] == "archived" and not (job.dir / "media").exists()
    assert job.has("words.json")                     # history kept
    assert purge.purge_old(days=0) == []


def test_review_cuts_leftover_retakes_but_not_content(job_with_media, monkeypatch):
    from editor import review
    job = job_with_media
    render_job(job, "preview")
    kept = [w.id for w in job.load("words.json", list[Word]) if not w.cut]
    a, b, scattered = kept[2:4], kept[6:8], [kept[9], kept[12]]
    cut = lambda ids: [{"op": "cut", "ids": ids, "text": "", "target": ""}]  # noqa: E731
    monkeypatch.setattr(review, "available", lambda: ["gemini"])
    monkeypatch.setattr(review, "run_gemini", lambda c, f: ({"summary": "", "score": 5, "issues": [
        {"severity": "high", "kind": "retake", "t": 1, "problem": "old take", "ops": cut(a)},
        {"severity": "low", "kind": "other", "t": 1, "problem": "boring part", "ops": cut(b)},
        {"severity": "low", "kind": "retake", "t": 1, "problem": "scattered", "ops": cut(scattered)}]}, "gemini:t"))
    rv = review.review(job)
    assert [i["applied"] for i in rv["issues"]] == [True, False, False]


def test_redo_rebuilds_and_undo_restores(job_with_media):
    from editor import edits
    from editor.pipeline import redo
    job = job_with_media
    job.save("transcript.json", {"provider": "fixture", "words": [
        {**w.model_dump(), "cut": False, "reason": None, "display": None} for w in job.load("words.json", list[Word])]})
    edits.set_hook(job, "my own hook")
    before = job.load("plan.json", EditPlan)
    redo(job, use_llm=False)
    after = job.load("plan.json", EditPlan)
    assert after.version > before.version and after.hook_text is None
    assert job.status()["state"] == "ready" and job.status()["preview_version"] == after.version
    edits.undo(job)
    assert job.load("plan.json", EditPlan).hook_text == "my own hook"
