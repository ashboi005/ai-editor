"""Captions-only mode: the video stays as it is, captions in three languages."""

import json
from pathlib import Path

import pytest

from editor import ai_edit, captions, ff, polish, subtitles
from editor.job import Job
from editor.models import Clip, EditPlan, Look, Range, Role, Word
from editor.subtitles import Request
from editor.timeline import place_words
from tests.conftest import ffmpeg
from tests.test_web import client  # noqa: F401


def said(text, script="roman", step=0.5):
    return [Word(id=i, clip="c1", text=t, start=i * step, end=i * step + .4, script=script) for i, t in enumerate(text.split())]


@pytest.fixture
def job(tmp_path, monkeypatch):
    monkeypatch.setenv("EDITOR_JOBS_DIR", str(tmp_path / "jobs"))
    return Job.create("c")


def ai(monkeypatch, *replies):
    """Answers for the AI calls, in order; records what was asked."""
    asked, left = [], list(replies)

    def fake(system, user, schema, name):
        asked.append((name, system, user))
        r = left.pop(0)
        if isinstance(r, Exception):
            raise r
        return ({"display": [], "hide": [], "keep_together": [], **r} if name == "caption_fix" else r), "fake"
    monkeypatch.setattr(subtitles.llm, "available", lambda: ["groq"])
    monkeypatch.setattr(subtitles.llm, "complete_json", fake)
    return asked


@pytest.fixture(scope="module")
def finished(tmp_path_factory):
    """A finished landscape video at 25 fps whose sound starts half a second late."""
    out = tmp_path_factory.mktemp("done") / "my edit.mp4"
    ffmpeg("-f", "lavfi", "-i", "color=c=0x204060:size=640x360:rate=25:duration=8", "-itsoffset", "0.5", "-f", "lavfi", "-i",
           "sine=frequency=440:duration=7", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", str(out))
    return out


def send(client, video, words, **request):
    fx = video.parent / "words.json"
    fx.write_text(json.dumps({"c1": words}), encoding="utf-8")
    r = client.post("/api/captions", files=[("files", (video.name, video.read_bytes(), "video/mp4"))],
                    data={"meta": json.dumps({"name": "cap", "request": request, "fixture": str(fx)})})
    assert r.status_code == 200, r.text
    return client.get(f"/api/jobs/{r.json()['id']}").json()


HINDI = [{"text": t, "start": i * .6, "end": i * .6 + .5} for i, t in enumerate("um यह game बहुत accha है".split())]


def packets(path):
    """The compressed sound itself, to prove it was copied and not encoded again."""
    import subprocess
    return subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:a", "-c", "copy", "-f", "md5", "-"],
                          capture_output=True, text=True, check=True).stdout


def test_video_stays_as_it_is_and_only_gets_captions(client, finished):
    s = send(client, finished, HINDI)
    assert s["status"]["state"] == "ready", s["status"]
    assert s["captions"]["language"] == s["plan"]["language"] == "hinglish"
    assert [(w["display"] or w["text"]) for w in s["words"] if not w["cut"]] == ["yeh", "game", "bahut", "accha", "hai"]
    assert "shown as they were heard" in s["stats"]["note"]           # no AI in this test, and it says so
    d = Path(s["stats"]["job"])
    final = next((d / "out").glob("final*.mp4"))
    info = ff.probe(final)
    v = next(x for x in info["streams"] if x["codec_type"] == "video")
    assert (v["width"], v["height"], v["r_frame_rate"]) == (640, 360, "25/1")
    assert abs(float(info["format"]["duration"]) - float(ff.probe(finished)["format"]["duration"])) < 0.1
    assert packets(final) == packets(finished)
    # transcription hears the half second of silence before the sound starts
    assert float(ff.probe(d / "media" / "c1.flac")["format"]["duration"]) == pytest.approx(7.5, abs=.1)
    assert not (d / "uploads").exists()
    jid, dur = s["id"], s["plan"]["duration"]

    # hiding a word changes captions, never the length
    s = client.post(f"/api/jobs/{jid}/words", json={"cut": [2]}).json()
    assert s["plan"]["duration"] == dur and s["preview"]["stale"]       # rendered once, when asked, for all changes
    s = client.post(f"/api/jobs/{jid}/render", json={"quality": "preview"}).json()
    assert "GAME" not in (d / "captions.ass").read_text(encoding="utf-8")
    s = client.post(f"/api/jobs/{jid}/look", json={"place": "top", "style": "plain"}).json()
    s = client.post(f"/api/jobs/{jid}/render", json={"quality": "preview"}).json()
    assert s["plan"]["look"]["place"] == "top" and f"\\pos(960,{int(1080 * .16)})" in (d / "captions.ass").read_text(encoding="utf-8")
    assert client.post(f"/api/jobs/{jid}/look", json={"place": "left"}).status_code == 400
    for path, body in (("music", {"enabled": True}), ("zoom", {"from_word": 1, "to_word": 2}), ("redo", {}), ("hook", {"text": "x"})):
        assert client.post(f"/api/jobs/{jid}/{path}", json=body).status_code == 400

    # another language from the same transcript, one undo step
    s = client.post(f"/api/jobs/{jid}/captions", json={"language": "hindi", "prompt": "a game"}).json()
    assert s["plan"]["language"] == "hindi" and s["plan"]["look"]["style"] == "plain" and s["captions"]["prompt"] == "a game"
    assert "यह game बहुत accha है" in (d / "captions.srt").read_text(encoding="utf-8").replace("\n", " ")
    assert "Nirmala UI" in (d / "captions.ass").read_text(encoding="utf-8")
    s = client.post(f"/api/jobs/{jid}/undo").json()["state"]
    assert s["plan"]["language"] == "hinglish" and s["words"][1]["text"] == "yeh"
    # English needs the AI: the old captions survive when it can't be reached
    s = client.post(f"/api/jobs/{jid}/captions", json={"language": "english"}).json()
    assert s["status"]["state"] == "ready" and "translate" in s["status"]["failed"] and s["plan"]["language"] == "hinglish"
    assert client.post(f"/api/jobs/{jid}/captions", json={"language": "klingon"}).status_code == 400
    assert client.get("/api/jobs").json()[0]["captions"]


def test_a_video_without_sound_says_so(client, media):
    s = send(client, media["broll"], HINDI)
    assert s["status"]["state"] == "error" and "no sound" in s["status"]["message"]


def test_normal_videos_keep_their_caption_place(job):
    job.save("plan.json", EditPlan())
    from editor import edits
    with pytest.raises(edits.EditError):
        edits.set_look(job, place="top")


def test_ai_fixes_words_and_hides_only_noise(job, monkeypatch):
    asked = ai(monkeypatch, {"display": [{"id": 1, "text": "Kojima"}, {"id": 4, "text": "7"}], "hide": [2, 3, 6, 8], "keep_together": [[4, 5]]})
    ws = said("uh Ojima the the six games alag alag bhai")
    together, used, failed = subtitles.fix(job, ws, Request(prompt="about Hideo Kojima"))
    assert "Note from the creator: about Hideo Kojima" in asked[0][2] and "Roman letters" in asked[0][1]
    assert ws[1].shown == "Kojima" and ws[4].shown == "six"       # a number never becomes another one
    assert [w.id for w in ws if w.cut] == [0, 2, 6]                # "the" and "bhai" were really said
    assert together == [[4, 5]] and (used, failed) == ("fake", 0)


def test_hindi_script_fixes_are_compared_by_sound(job, monkeypatch):
    ai(monkeypatch, {"display": [{"id": 0, "text": "graphics"}, {"id": 1, "text": "काफ़ी"}, {"id": 3, "text": "PlayStation"}]})
    ws = said("ग्राफिक्स kaafi अच्छे प्लेस्टेशन पर", "hindi")
    subtitles.fix(job, ws, Request(language="hindi"))
    assert [w.shown for w in ws] == ["graphics", "काफ़ी", "अच्छे", "PlayStation", "पर"]


def test_long_transcripts_go_in_parts_and_one_may_fail(job, monkeypatch):
    calls = []

    def fake(system, user, schema, name, workdir):
        calls.append(user)
        if "w30" in user.split("Transcript:")[1]:
            raise subtitles.llm.LLMUnavailable("busy")
        first = int(user.split("Transcript:\n")[1].split("\t")[0])
        return {"display": [{"id": first, "text": f"W{first}"}, {"id": 39, "text": "wrong part"}], "hide": [], "keep_together": []}, "fake"
    monkeypatch.setattr(subtitles, "_ask", fake)
    monkeypatch.setattr(subtitles.llm, "available", lambda: ["groq"])
    monkeypatch.setitem(subtitles.settings()["captions_only"], "words_per_call", 20)
    ws = said(" ".join(f"w{i}{'.' if i % 10 == 9 else ''}" for i in range(40)))
    _, used, failed = subtitles.fix(job, ws, Request())
    assert len(calls) == 2 and "Said just before" in "".join(calls)
    assert (used, failed) == ("fake", 1) and ws[0].shown == "W0" and ws[39].shown == "w39."


def test_english_translates_hindi_lines_and_leaves_english_ones(job, monkeypatch):
    asked = ai(monkeypatch, {"lines": [{"line": 2, "english": "This game is really good—GTA 6 can wait."}]},
               {"lines": [{"line": 3, "english": "So let's go."}, {"line": 1, "english": "never used"}]})
    ws = said("Welcome back everyone. yeh game bahut accha hai. toh chalo karte hai.")
    out, together, used = subtitles.translate(job, ws, [[0, 1]], Request(language="english"))
    assert "Return every one of these lines" in asked[1][2] and "Welcome" not in asked[1][2]
    text = [w.text for w in out]
    assert " ".join(text) == "Welcome back everyone. This game is really good, GTA 6 can wait. So let's go."
    assert [w.id for w in out] == list(range(len(out)))
    assert out[1].start == ws[1].start                             # untouched line keeps its timing
    line = out[3:12]
    assert line[0].start == ws[3].start and line[-1].end == pytest.approx(ws[7].end, abs=.01)
    assert all(a.end <= b.start + .001 for a, b in zip(out, out[1:]))
    assert [0, 1] in together and [text.index("GTA"), text.index("6")] in together


def test_all_english_needs_no_translation(job, monkeypatch):
    asked = ai(monkeypatch)
    ws = said("This is the main thing to do.")
    assert subtitles.translate(job, ws, [], Request(language="english"))[0] is ws and not asked


def test_canvas_follows_the_video(tmp_path):
    clip = lambda w, h: Clip(id="c1", src="a", role=Role.talk, width=w, height=h)  # noqa: E731
    wide, tall, square = (captions.canvas(clip(*s), "hinglish") for s in ((3840, 2160), (720, 1280), (800, 800)))
    assert (wide.w, wide.h, tall.w, tall.h, square.w, square.h) == (1920, 1080, 1080, 1920, 1080, 1080)
    assert wide.y(Look()) == int(1080 * .84) and tall.y(Look()) == int(1920 * .70) and tall.y(Look(place="middle")) == 960
    placed = place_words(said("one two three four five six", step=.41), [Range(clip="c1", start=0, end=9)])
    assert len(captions.group(placed, [], wide)) == 1 and len(captions.group(placed, [], tall)) == 2
    ws = said("यह बहुत अच्छा।", "hindi")
    text = captions.write_ass(place_words(ws, [Range(clip="c1", start=0, end=9)]), [[0, 1, 2]], tmp_path / "a.ass", 3,
                              on=captions.canvas(clip(720, 1280), "hindi")).read_text(encoding="utf-8")
    assert "यह" in text and "अच्छा" in text and "।" not in text and "Nirmala UI" in text


def test_ai_box_only_touches_captions(job, monkeypatch):
    ws = said("यह Ojima game", "hindi")
    job.save("clips.json", [Clip(id="c1", src="a.mp4", role=Role.talk, width=1920, height=1080, duration=5)])
    job.save("words.json", ws)
    job.save("plan.json", EditPlan(language="hindi", ranges=[Range(clip="c1", start=0, end=5)]))
    seen = {}

    def fake(system, user, schema, name):
        seen.update(system=system, user=user)
        op = lambda k, ids=(), text="", target="": {"op": k, "ids": list(ids), "text": text, "target": target}  # noqa: E731
        return {"reply": "ok", "ops": [op("caption", [1], "कोजिमा"), op("cut", [2]), op("caption_style", (), "plain top"),
                                       op("zoom", [0, 2], "1.3 smooth"), op("music", (), "off")]}, "fake"
    monkeypatch.setattr(ai_edit.llm, "available", lambda: ["groq"])
    monkeypatch.setattr(ai_edit.llm, "complete_json", fake)
    r = ai_edit.ai_edit(job, "fix it")
    assert "Only its captions can change" in seen["system"] and "Devanagari" in seen["system"] and "यह" in seen["user"]
    plan, now = job.load("plan.json", EditPlan), job.load("words.json", list[Word])
    assert now[1].shown == "कोजिमा" and now[2].cut and plan.captions == [[0, 1]]
    assert (plan.look.style, plan.look.place) == ("plain", "top") and not plan.segments and plan.ranges[0].end == 5
    assert any("only gets captions" in n for n in r["notes"]) and any(n.startswith("Hidden") for n in r["notes"])


def test_roman_captions_never_show_hindi_script():
    assert polish.aligned_displays(said("kaafi accha"), [{"id": 0, "text": "काफी"}]) == {0: "काफी"}
    assert Word(id=0, clip="c", text="x", display="काफी", start=0, end=1).shown == "kaafi"
