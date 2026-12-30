"""Caption fonts: the default looks as it always did, and every choice reaches the video."""

import pytest
from fastapi.testclient import TestClient

from editor import ai_edit, captions, edits, fonts, pipeline
from editor.config import settings
from editor.job import Job
from editor.models import Clip, EditPlan, Look, Range, Role, Word
from editor.timeline import place_words
from editor.web.app import create_app
from editor.worker import Worker


@pytest.fixture
def job(tmp_path, monkeypatch):
    monkeypatch.setenv("EDITOR_JOBS_DIR", str(tmp_path))
    j = Job.create("fonts")
    words = [Word(id=i, clip="c1", text=t, start=i * .5, end=i * .5 + .4) for i, t in enumerate(["naya", "phone", "hai"])]
    j.save("words.json", words)
    j.save("clips.json", [Clip(id="c1", src="a.mp4", role=Role.talk, duration=2, width=1080, height=1920)])
    j.save("plan.json", EditPlan(ranges=[Range(clip="c1", start=0, end=1.5)], captions=[[0, 1, 2]]))
    j.set_status("ready")
    return j


def ass(job, tmp_path, look):
    words = job.load("words.json", list[Word])
    placed = place_words(words, job.load("plan.json", EditPlan).ranges)
    return captions.write_ass(placed, [[0, 1, 2]], tmp_path / "c.ass", 1.5, look=look, hook="Suno").read_text(encoding="utf-8")


def test_default_is_the_old_look(job, tmp_path):
    c = settings().captions
    on = captions.canvas(look=Look())
    assert (on.font_name, on.font_file, on.font_scale, on.bold) == (c.font_name, c.font_file, 1.0, False)
    text = ass(job, tmp_path, Look())
    assert f"Style: Cap,{c.font_name},{c.font_size}," in text and f",1,{c.outline},{c.shadow},5," in text and "PHONE" in text
    hindi = captions.canvas(language="hindi", look=Look())
    assert (hindi.font_name, hindi.font_index, hindi.bold, hindi.font_scale) == (c.hindi_font_name, 1, True, c.hindi_font_scale)
    # Looks saved before there were fonts to choose from load as the default.
    assert Look.model_validate({"style": "pop", "color": "#FFFFFF", "size": "l"}).font == "arial"


def test_choices_reach_the_captions(job, tmp_path):
    text = ass(job, tmp_path, Look(font="arial", weight=700, outline="none", caps=False, size="xl"))
    cap = next(x for x in text.splitlines() if x.startswith("Style: Cap,")).split(",")
    assert cap[1] == "Arial" and cap[7] == "-1" and cap[16] == "0" and int(cap[2]) > 72
    assert "phone" in text and "PHONE" not in text and "Suno" in text


def test_nearest_thickness_and_missing_fonts():
    assert fonts.face(Look(font="arial", weight=500)).weight == 400
    assert fonts.face(Look(font="gone")).font == "arial"
    assert fonts.face(Look(font="impact"), hindi=True).font == "nirmala"      # no Hindi letters in Impact
    assert fonts.face(Look(font="nirmala")).font == "arial"                   # only offered for Hindi
    # Same size = capitals equally tall, whatever the font.
    f = fonts.face(Look(font="impact"))
    assert fonts.scale(f) * fonts._letter(f.file, 0, "H") == pytest.approx(fonts._letter(settings().captions.font_file, 0, "H"))


def test_set_look_and_outdated_preview(job):
    def seen():
        return pipeline.looks(job, job.load("clips.json", list[Clip]), job.load("words.json", list[Word]), job.load("plan.json", EditPlan))
    old = seen()
    edits.set_look(job, font="impact", outline="thick", caps=False)
    look = job.load("plan.json", EditPlan).look
    assert (look.font, look.outline, look.caps, look.weight) == ("impact", "thick", False, 900) and seen() != old
    edits.set_look(job, font="arial", outline="normal", caps=True)
    assert seen() == old
    for bad in ({"font": "nope"}, {"weight": 5000}, {"outline": "huge"}, {"size": "xxl"}):
        with pytest.raises(edits.EditError):
            edits.set_look(job, **bad)


def test_default_look_keeps_older_previews_current(job):
    """The fingerprint of an edit made before fonts could be chosen stays the same."""
    plan = job.load("plan.json", EditPlan)
    seen = []
    real = pipeline.hashlib.sha1
    pipeline.hashlib.sha1 = lambda b: (seen.append(b), real(b))[1]
    try:
        pipeline.looks(job, job.load("clips.json", list[Clip]), job.load("words.json", list[Word]), plan)
    finally:
        pipeline.hashlib.sha1 = real
    assert b'"look":{"style":"highlight","color":"#FFE100","size":"m","place":""}' in seen[-1]


def test_ai_box_understands_fonts():
    assert ai_edit._look("plain font=impact weight=700 outline=thick caps=off xl") == {
        "style": "plain", "font": "impact", "weight": 700, "outline": "thick", "caps": False, "size": "xl"}
    assert ai_edit._look("font=nope outline=9") == {}
    assert "impact (Impact: 900)" in ai_edit._font_list() and "kalam" in ai_edit._font_list(True) and "impact" not in ai_edit._font_list(True)
    assert "{fonts}" in ai_edit.SYSTEM and "{fonts}" in ai_edit.CAPTION_SYSTEM


def test_page_gets_the_fonts(job):
    with TestClient(create_app(Worker(sync=True), purge_enabled=False)) as c:
        got = c.get("/api/fonts").json()
        assert got["fonts"][0]["id"] == "arial" and got["fonts"][0]["default"]
        assert c.get("/fonts/arial/900").status_code == 200 and c.get("/fonts/arial/123").status_code == 404
        assert c.get("/fonts/..%2Fx/400").status_code == 404
        assert c.post(f"/api/jobs/{job.dir.name}/look", json={"font": "impact"}).json()["plan"]["look"]["font"] == "impact"
